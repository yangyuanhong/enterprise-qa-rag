"""T21 迁移 DDL 探针：在一次性 MySQL 实例上验证 up/down。

安全边界：
* 使用独立临时 datadir（``tests/.runtime/t21-mysql/data``）与空闲端口，``--no-defaults``，
  不读取、不启动、不连接现有 MySQL 服务/数据目录，也不使用任何真实凭据；
* 只创建随机命名的临时 schema，验证后删除；不触碰真实库；
* 结束后关闭临时 mysqld；默认删除临时 datadir（报告与日志保留）。

它会做：
1. 初始化临时 datadir（若不存在）；
2. 启动临时 mysqld（127.0.0.1 + 空闲端口，root 空密码，仅本机）；
3. 建临时库 + T07c 基线 ``t_chat_message``（含 status/error_msg、无语音列）；
4. 执行 ``20261208_t21_voice_audio_up.sql``，断言三列存在且类型/默认值正确；
5. 执行 ``..._down.sql``，断言三列已删除且 status/error_msg 未受影响；
6. 删除临时库，关闭 mysqld。

用法（server 目录）：
    .\\.venv\\Scripts\\python.exe tests\\tools\\t21_migration_ddl_probe.py
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "t21-mysql"
REPORT_PATH = SERVER_DIR / "tests" / ".runtime" / "t21_migration_report.json"
UP_SQL = (SERVER_DIR / "sql" / "migrations"
          / "20261208_t21_voice_audio_up.sql")
DOWN_SQL = (SERVER_DIR / "sql" / "migrations"
            / "20261208_t21_voice_audio_down.sql")
DEFAULT_MYSQLD = r"D:\Develop\mysql\mysql-26.7.0-winx64\bin\mysqld.exe"
DEFAULT_BASEDIR = r"D:\Develop\mysql\mysql-26.7.0-winx64"
VOICE_COLUMNS = ("audio_path", "audio_mime", "audio_duration_ms")

BASELINE_DDL = """
CREATE TABLE t_chat_message (
    id          INT          NOT NULL AUTO_INCREMENT,
    session_id  INT          NOT NULL,
    role        VARCHAR(20)  NOT NULL,
    content     TEXT         NOT NULL,
    sources     JSON         NULL,
    status      VARCHAR(16)  NOT NULL DEFAULT 'completed',
    error_msg   VARCHAR(500) NOT NULL DEFAULT '',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4
"""


def log(message: str) -> None:
    print(f"[t21-mysql] {message}", flush=True)


def sql_body(path: Path) -> str:
    """去掉纯注释行，返回可执行 SQL（保留 COMMENT '...' 字符串）。"""
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("--"):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def free_port(start: int = 3391) -> int:
    for port in range(start, start + 100):
        if port in (3306, 33060):
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise SystemExit("没有可用的临时 MySQL 端口")


def wait_mysql(port: int, timeout: float = 90):
    import pymysql
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            conn = pymysql.connect(host="127.0.0.1", port=port, user="root",
                                   password="", connect_timeout=3,
                                   charset="utf8mb4")
            return conn
        except Exception as exc:  # noqa: BLE001 启动窗口内允许失败
            last = exc
            time.sleep(0.5)
    raise RuntimeError(f"临时 MySQL 启动超时：{last}")


def column_info(cursor, db: str) -> dict:
    cursor.execute(
        "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, ORDINAL_POSITION "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME='t_chat_message'",
        (db,))
    return {row[0]: {
        "type": row[1], "nullable": row[2], "default": row[3], "position": row[4],
    } for row in cursor.fetchall()}


def run_probe(port: int) -> dict:
    import pymysql

    conn = wait_mysql(port)
    db_name = f"t21_migration_{int(time.time())}_{os.getpid()}"
    result: dict = {"schema": db_name, "up": {}, "down": {}}
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{db_name}` DEFAULT CHARACTER SET utf8mb4")
            cur.execute(f"USE `{db_name}`")
            cur.execute(BASELINE_DDL)
            baseline = column_info(cur, db_name)
            if any(name in baseline for name in VOICE_COLUMNS):
                raise AssertionError("基线表不应包含语音列")

            cur.execute(sql_body(UP_SQL))
            after_up = column_info(cur, db_name)
            missing = [name for name in VOICE_COLUMNS if name not in after_up]
            if missing:
                raise AssertionError(f"up 迁移后缺少列：{missing}")
            result["up"] = {
                "columns": after_up,
                "audio_path": after_up["audio_path"],
                "audio_mime": after_up["audio_mime"],
                "audio_duration_ms": after_up["audio_duration_ms"],
            }
            if "varchar(500)" not in after_up["audio_path"]["type"].lower():
                raise AssertionError(f"audio_path 类型不符：{after_up['audio_path']}")
            if after_up["audio_path"]["nullable"] != "YES":
                raise AssertionError("audio_path 应为可空")
            if "varchar(64)" not in after_up["audio_mime"]["type"].lower():
                raise AssertionError(f"audio_mime 类型不符：{after_up['audio_mime']}")
            if after_up["audio_mime"]["nullable"] != "NO" or after_up["audio_mime"]["default"] != "":
                raise AssertionError("audio_mime 应为 NOT NULL DEFAULT ''")
            if "int" not in after_up["audio_duration_ms"]["type"].lower():
                raise AssertionError(
                    f"audio_duration_ms 类型不符：{after_up['audio_duration_ms']}")
            if (after_up["audio_duration_ms"]["nullable"] != "NO"
                    or str(after_up["audio_duration_ms"]["default"]) != "0"):
                raise AssertionError("audio_duration_ms 应为 NOT NULL DEFAULT 0")
            # 追加在 error_msg 之后，旧数据与旧代码顺序不受影响。
            if after_up["audio_path"]["position"] != after_up["error_msg"]["position"] + 1:
                raise AssertionError("audio_path 应紧邻 error_msg 之后")

            cur.execute(sql_body(DOWN_SQL))
            after_down = column_info(cur, db_name)
            still = [name for name in VOICE_COLUMNS if name in after_down]
            if still:
                raise AssertionError(f"down 迁移后仍残留列：{still}")
            for keep in ("status", "error_msg", "content", "sources"):
                if keep not in after_down:
                    raise AssertionError(f"down 迁移误删了基线列：{keep}")
            result["down"] = {"columns": after_down}
    finally:
        try:
            with conn.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
        finally:
            conn.close()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="T21 迁移 DDL 探针（一次性 MySQL）")
    parser.add_argument("--mysqld", default=DEFAULT_MYSQLD)
    parser.add_argument("--basedir", default=DEFAULT_BASEDIR)
    parser.add_argument("--keep-data", action="store_true",
                        help="保留临时 datadir 便于排查（默认删除）")
    args = parser.parse_args()

    if not Path(args.mysqld).is_file():
        log(f"找不到 mysqld：{args.mysqld}")
        return 2
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    data_dir = RUNTIME_DIR / "data"
    log_dir = RUNTIME_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "phase": "T21-migration-ddl-probe",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(
            timespec="seconds"),
        "isolation": {
            "datadir": str(data_dir.relative_to(SERVER_DIR)).replace("\\", "/"),
            "existing_service_touched": False,
            "existing_datadir_touched": False,
            "credentials_used": False,
            "schema": None,
        },
        "mysql": None,
        "passed": False,
    }

    proc: subprocess.Popen | None = None
    port = 0
    try:
        if not (data_dir / "mysql").is_dir():
            log("初始化一次性 MySQL datadir")
            init = subprocess.run(
                [args.mysqld, "--no-defaults", "--initialize-insecure",
                 f"--basedir={args.basedir}", f"--datadir={data_dir}",
                 f"--log-error={log_dir / 'init.err'}"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=180)
            if init.returncode != 0:
                raise RuntimeError(f"初始化失败：{init.stderr or init.stdout}")

        port = free_port()
        log(f"启动一次性 MySQL：127.0.0.1:{port}")
        proc = subprocess.Popen(
            [args.mysqld, "--no-defaults", f"--basedir={args.basedir}",
             f"--datadir={data_dir}", f"--port={port}",
             "--bind-address=127.0.0.1",
             f"--log-error={log_dir / 'server.err'}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        version = wait_mysql(port)
        with version.cursor() as cur:
            cur.execute("SELECT VERSION()")
            report["mysql"] = {"version": cur.fetchone()[0], "port": port}
        version.close()

        probe = run_probe(port)
        report["isolation"]["schema"] = probe["schema"]
        report["up"] = probe["up"]
        report["down"] = probe["down"]
        report["passed"] = True
        log("up/down 迁移验证通过")
    except Exception as exc:  # noqa: BLE001 记录真实失败
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
        log(f"探针失败：{report['error']}")
    finally:
        if proc is not None and proc.poll() is None:
            mysqladmin = Path(args.basedir) / "bin" / "mysqladmin.exe"
            stopped = False
            if mysqladmin.is_file() and port:
                shutdown = subprocess.run(
                    [str(mysqladmin), "--no-defaults", "-h127.0.0.1", f"-P{port}",
                     "-uroot", "shutdown"],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=60)
                stopped = shutdown.returncode == 0
            if not stopped:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
        if not args.keep_data and data_dir.exists():
            for _ in range(6):
                try:
                    shutil.rmtree(data_dir, onerror=_rmtree_retry)
                    break
                except Exception:  # noqa: BLE001 Windows 句柄释放需要重试
                    time.sleep(1)

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    log(f"报告：{REPORT_PATH}")
    log(f"结果：{'通过' if report['passed'] else '未通过'}")
    return 0 if report["passed"] else 1


def _rmtree_retry(func, path, exc_info):  # noqa: ARG001
    time.sleep(0.5)
    if os.path.exists(path):
        os.chmod(path, 0o666)
    func(path)


if __name__ == "__main__":
    raise SystemExit(main())
