"""T08 isolated DDL probe: password-hash column width up/down + init.sql fresh init.

Only ``db_enterprise_qa_t08_migration`` (and ``db_enterprise_qa_t08_init``) are
created and dropped in the same run. The real ``db_enterprise_qa``, Chroma and
uploads are never touched. Credentials come from Config and are never printed.

Usage (from repository root):
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t08_migration_ddl_probe.py --reset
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
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "t08"
DEFAULT_REPORT = RUNTIME_DIR / "t08_migration_ddl_report.json"
TEMP_DB = "db_enterprise_qa_t08_migration"
TEMP_INIT_DB = "db_enterprise_qa_t08_init"
UP_SQL = SERVER_DIR / "sql" / "migrations" / "20261203_t08_password_hash_up.sql"
DOWN_SQL = SERVER_DIR / "sql" / "migrations" / "20261203_t08_password_hash_down.sql"
INIT_SQL = SERVER_DIR / "sql" / "init.sql"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T08 isolated migration DDL probe")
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


def column_type(config, database: str, table: str, column: str):
    conn = connect(config, database)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_TYPE, CHARACTER_MAXIMUM_LENGTH "
                "FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (database, table, column))
            return cur.fetchone()
    finally:
        conn.close()


def main() -> int:
    args = parse_args()
    if not TEMP_DB.startswith("db_enterprise_qa_t08_migration"):
        raise SystemExit(f"refusing unsafe temp database: {TEMP_DB}")
    report_path = resolve_report(args.report)
    os.environ["DB_NAME"] = TEMP_DB
    sys.path.insert(0, str(SERVER_DIR))
    from config import Config

    if Config.DB_NAME != TEMP_DB:
        raise SystemExit(f"DB_NAME guard failed: {Config.DB_NAME!r}")

    result: dict = {"task": "T08-migration-ddl", "database": TEMP_DB,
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
            # 迁移前旧结构：CHAR(32) 存旧 MD5。
            cur.execute(
                "CREATE TABLE t_user (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
                "username VARCHAR(50) NOT NULL UNIQUE, password CHAR(32) NOT NULL, "
                "nickname VARCHAR(50) NOT NULL DEFAULT '', "
                "role VARCHAR(20) NOT NULL DEFAULT 'user', "
                "status TINYINT NOT NULL DEFAULT 1) ENGINE=InnoDB")
            cur.execute(
                "INSERT INTO t_user (username, password) VALUES "
                "('legacy_admin', 'e10adc3949ba59abbe56e057f20f883e')")

            for statement in statements(UP_SQL):
                cur.execute(statement)

            up_type = column_type(Config, TEMP_DB, "t_user", "password")
            result["checks"].append({
                "name": "up_password_widened_to_varchar255",
                "pass": up_type is not None
                and up_type[0].startswith("varchar")
                and int(up_type[1]) == 255,
                "actual": up_type,
            })
            cur.execute("SELECT password FROM t_user WHERE username='legacy_admin'")
            value = cur.fetchone()[0]
            result["checks"].append({
                "name": "up_preserves_legacy_md5_value",
                "pass": value == "e10adc3949ba59abbe56e057f20f883e",
                "actual": value,
            })

            for statement in statements(DOWN_SQL):
                cur.execute(statement)
            down_type = column_type(Config, TEMP_DB, "t_user", "password")
            result["checks"].append({
                "name": "down_password_back_to_char32",
                "pass": down_type is not None
                and down_type[0].startswith("char(32)")
                and int(down_type[1]) == 32,
                "actual": down_type,
            })

        # 全新初始化：对第二个临时库跑 init.sql（只改写库名），验证新库密码列已加宽。
        init_conn = connect(Config)
        try:
            clean = re.sub(r"--.*$", "", INIT_SQL.read_text(encoding="utf-8"), flags=re.M)
            clean = clean.replace("db_enterprise_qa", TEMP_INIT_DB)
            with init_conn.cursor() as cur:
                for statement in [item.strip() for item in clean.split(";")
                                  if item.strip()]:
                    cur.execute(statement)
            init_type = column_type(Config, TEMP_INIT_DB, "t_user", "password")
            result["checks"].append({
                "name": "fresh_init_password_column_varchar255",
                "pass": init_type is not None
                and init_type[0].startswith("varchar")
                and int(init_type[1]) == 255,
                "actual": init_type,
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
    print(f"T08 migration DDL: {'PASS' if result['pass'] else 'FAIL'}; report={report_path}")
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
