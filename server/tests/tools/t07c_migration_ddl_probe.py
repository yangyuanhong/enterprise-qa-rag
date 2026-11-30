"""T07c isolated DDL probe: apply the chat message status up/down SQL to a temp DB.

Only ``db_enterprise_qa_t07c_migration`` (and ``db_enterprise_qa_t07c_init``) are
created and dropped in the same run. The real ``db_enterprise_qa``, Chroma and
uploads are never touched. Credentials come from Config and are never printed.

Usage (from repository root):
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t07c_migration_ddl_probe.py --reset
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "t07c"
DEFAULT_REPORT = RUNTIME_DIR / "migration_ddl_report.json"
TEMP_DB = "db_enterprise_qa_t07c_migration"
TEMP_INIT_DB = "db_enterprise_qa_t07c_init"
UP_SQL = SERVER_DIR / "sql" / "migrations" / "20261202_t07c_chat_message_status_up.sql"
DOWN_SQL = SERVER_DIR / "sql" / "migrations" / "20261202_t07c_chat_message_status_down.sql"
INIT_SQL = SERVER_DIR / "sql" / "init.sql"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T07c isolated migration DDL probe")
    parser.add_argument("--reset", action="store_true", required=True,
                        help="create/drop the dedicated temporary database")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    return parser.parse_args()


def statements(path: Path) -> list[str]:
    raw = path.read_text(encoding="utf-8")
    clean = re.sub(r"--.*$", "", raw, flags=re.M)
    return [item.strip() for item in clean.split(";") if item.strip()]


def connect(config, database: str | None = None):
    import pymysql

    kwargs = {
        "host": config.DB_HOST, "port": config.DB_PORT, "user": config.DB_USER,
        "password": config.DB_PASSWORD, "charset": "utf8mb4",
        "connect_timeout": 5, "autocommit": True,
    }
    if database:
        kwargs["database"] = database
    return pymysql.connect(**kwargs)


def resolve_report(raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.is_relative_to(RUNTIME_DIR.resolve()):
        raise SystemExit(f"refusing report outside {RUNTIME_DIR}: {path}")
    return path


def main() -> int:
    args = parse_args()
    if TEMP_DB == "db_enterprise_qa" or not TEMP_DB.startswith(
            "db_enterprise_qa_t07c_migration"):
        raise SystemExit(f"refusing unsafe temp database: {TEMP_DB}")
    report_path = resolve_report(args.report)
    os.environ["DB_NAME"] = TEMP_DB
    sys.path.insert(0, str(SERVER_DIR))
    from config import Config

    if Config.DB_NAME != TEMP_DB:
        raise SystemExit(f"DB_NAME guard failed: {Config.DB_NAME!r}")

    result: dict = {"task": "T07c-migration-ddl", "database": TEMP_DB,
                    "generated_at": datetime.now().isoformat(timespec="seconds"),
                    "checks": [], "error": ""}
    conn = None
    try:
        conn = connect(Config)
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{TEMP_DB}`")
            cur.execute(f"CREATE DATABASE `{TEMP_DB}` "
                        "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        conn.close()
        conn = connect(Config, TEMP_DB)
        with conn.cursor() as cur:
            # 迁移前的旧结构：没有 status / error_msg 两列。
            cur.execute(
                "CREATE TABLE t_chat_session (id INT NOT NULL AUTO_INCREMENT "
                "PRIMARY KEY, user_id INT NULL, title VARCHAR(100) NOT NULL, "
                "created_at DATETIME NULL, updated_at DATETIME NULL) ENGINE=InnoDB")
            cur.execute(
                "CREATE TABLE t_chat_message (id INT NOT NULL AUTO_INCREMENT "
                "PRIMARY KEY, session_id INT NOT NULL, role VARCHAR(20) NOT NULL, "
                "content TEXT NOT NULL, sources JSON NULL, "
                "created_at DATETIME NULL, KEY idx_session_id (session_id), "
                "CONSTRAINT fk_msg_session FOREIGN KEY (session_id) "
                "REFERENCES t_chat_session (id) ON DELETE CASCADE) ENGINE=InnoDB")
            cur.execute(
                "INSERT INTO t_chat_session (id, user_id, title) VALUES (1, 1, '旧会话')")
            cur.execute(
                "INSERT INTO t_chat_message (session_id, role, content, sources) "
                "VALUES (1, 'assistant', '旧历史回答', '[]')")

            for statement in statements(UP_SQL):
                cur.execute(statement)

            cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='t_chat_message' "
                "ORDER BY ORDINAL_POSITION", (TEMP_DB,))
            columns = [row[0] for row in cur.fetchall()]
            required = ["id", "session_id", "role", "content", "sources",
                        "status", "error_msg", "created_at"]
            result["checks"].append({
                "name": "up_columns", "pass": columns == required, "actual": columns,
            })
            cur.execute(
                "SELECT status, error_msg FROM t_chat_message WHERE id=1")
            backfill = cur.fetchone()
            result["checks"].append({
                "name": "up_legacy_row_backfilled_completed",
                "pass": backfill == ("completed", ""), "actual": backfill,
            })

            for statement in statements(DOWN_SQL):
                cur.execute(statement)
            cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='t_chat_message' "
                "ORDER BY ORDINAL_POSITION", (TEMP_DB,))
            down_columns = [row[0] for row in cur.fetchall()]
            result["checks"].append({
                "name": "down_status_columns_removed",
                "pass": "status" not in down_columns and "error_msg" not in down_columns,
                "actual": down_columns,
            })

        # 全新初始化：对第二个临时库跑 init.sql（只改写库名），验证新库自带状态列。
        init_conn = connect(Config)
        try:
            clean = re.sub(r"--.*$", "", INIT_SQL.read_text(encoding="utf-8"), flags=re.M)
            clean = clean.replace("db_enterprise_qa", TEMP_INIT_DB)
            with init_conn.cursor() as cur:
                for statement in [item.strip() for item in clean.split(";")
                                  if item.strip()]:
                    cur.execute(statement)
                cur.execute(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='t_chat_message' "
                    "AND COLUMN_NAME IN ('status','error_msg')", (TEMP_INIT_DB,))
                init_columns = sorted(row[0] for row in cur.fetchall())
                cur.execute(f"SELECT COUNT(*) FROM `{TEMP_INIT_DB}`.t_chat_message")
                init_total = int(cur.fetchone()[0])
                cur.execute(
                    f"SELECT COUNT(*) FROM `{TEMP_INIT_DB}`.t_chat_message "
                    "WHERE status='completed' AND error_msg=''")
                init_completed = int(cur.fetchone()[0])
            result["checks"].append({
                "name": "fresh_init_status_columns",
                "pass": init_columns == ["error_msg", "status"],
                "actual": init_columns,
            })
            result["checks"].append({
                "name": "fresh_init_seed_messages_backfilled",
                "pass": init_total > 0 and init_completed == init_total,
                "actual": (init_total, init_completed),
            })
        finally:
            with init_conn.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS `{TEMP_INIT_DB}`")
            init_conn.close()
    except Exception as exc:  # noqa: BLE001 report failure and always clean up
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            cleanup = connect(Config)
            with cleanup.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS `{TEMP_DB}`")
                cur.execute(f"DROP DATABASE IF EXISTS `{TEMP_INIT_DB}`")
            cleanup.close()
        except Exception as exc:  # noqa: BLE001
            result["error"] = (result["error"] + f"; cleanup failed: {exc}").strip("; ")

    result["pass"] = not result["error"] and all(
        check["pass"] for check in result["checks"])
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    for check in result["checks"]:
        print(f"[{'PASS' if check['pass'] else 'FAIL'}] {check['name']}: {check['actual']}")
    if result["error"]:
        print(f"[FAIL] error: {result['error']}")
    print(f"T07c migration DDL: {'PASS' if result['pass'] else 'FAIL'}; report={report_path}")
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
