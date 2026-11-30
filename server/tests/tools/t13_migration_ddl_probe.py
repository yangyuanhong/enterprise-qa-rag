"""T13 isolated DDL probe: t_user.token_version up/down + init.sql fresh init.

Only ``db_enterprise_qa_t13_migration`` (and ``db_enterprise_qa_t13_init``) are
created and dropped in the same run. The real ``db_enterprise_qa``, Chroma and
uploads are never touched. Credentials come from Config and are never printed.

需要本机 MySQL；离线 unittest（SQLite）之外用于验证迁移 SQL 对旧库结构安全。

Usage (from repository root):
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t13_migration_ddl_probe.py --reset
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
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "t13"
DEFAULT_REPORT = RUNTIME_DIR / "t13_migration_ddl_report.json"
TEMP_DB = "db_enterprise_qa_t13_migration"
TEMP_INIT_DB = "db_enterprise_qa_t13_init"
UP_SQL = SERVER_DIR / "sql" / "migrations" / "20261129_t13_security_hardening_up.sql"
DOWN_SQL = SERVER_DIR / "sql" / "migrations" / "20261129_t13_security_hardening_down.sql"
INIT_SQL = SERVER_DIR / "sql" / "init.sql"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T13 isolated migration DDL probe")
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


def column_info(config, database: str, table: str, column: str):
    conn = connect(config, database)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_NAME, COLUMN_TYPE, COLUMN_DEFAULT "
                "FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (database, table, column))
            return cur.fetchone()
    finally:
        conn.close()


def main() -> int:
    args = parse_args()
    if not TEMP_DB.startswith("db_enterprise_qa_t13_migration"):
        raise SystemExit(f"refusing unsafe temp database: {TEMP_DB}")
    report_path = resolve_report(args.report)
    os.environ["DB_NAME"] = TEMP_DB
    sys.path.insert(0, str(SERVER_DIR))
    from config import Config

    if Config.DB_NAME != TEMP_DB:
        raise SystemExit(f"DB_NAME guard failed: {Config.DB_NAME!r}")

    result: dict = {"task": "T13-migration-ddl", "database": TEMP_DB,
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
            # 迁移前旧结构：t_user 无 token_version 列。
            cur.execute(
                "CREATE TABLE t_user (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
                "username VARCHAR(50) NOT NULL UNIQUE, password VARCHAR(255) NOT NULL, "
                "nickname VARCHAR(50) NOT NULL DEFAULT '', "
                "role VARCHAR(20) NOT NULL DEFAULT 'user', "
                "status TINYINT NOT NULL DEFAULT 1) ENGINE=InnoDB")
            cur.execute(
                "INSERT INTO t_user (username, password) VALUES "
                "('legacy_admin', 'e10adc3949ba59abbe56e057f20f883e')")

            for statement in statements(UP_SQL):
                cur.execute(statement)

            up_col = column_info(Config, TEMP_DB, "t_user", "token_version")
            result["checks"].append({
                "name": "up_token_version_added",
                "pass": up_col is not None and up_col[0] == "token_version"
                and up_col[1].startswith("int") and str(up_col[2]) == "0",
                "actual": up_col,
            })
            cur.execute("SELECT token_version FROM t_user WHERE username='legacy_admin'")
            value = cur.fetchone()[0]
            result["checks"].append({
                "name": "up_existing_row_defaults_to_zero",
                "pass": value == 0,
                "actual": value,
            })

            for statement in statements(DOWN_SQL):
                cur.execute(statement)
            down_col = column_info(Config, TEMP_DB, "t_user", "token_version")
            result["checks"].append({
                "name": "down_token_version_removed",
                "pass": down_col is None,
                "actual": down_col,
            })

        # 全新初始化：对第二个临时库跑 init.sql（只改写库名），验证新库自带 token_version。
        init_conn = connect(Config)
        try:
            clean = re.sub(r"--.*$", "", INIT_SQL.read_text(encoding="utf-8"), flags=re.M)
            clean = clean.replace("db_enterprise_qa", TEMP_INIT_DB)
            with init_conn.cursor() as cur:
                for statement in [item.strip() for item in clean.split(";")
                                  if item.strip()]:
                    cur.execute(statement)
            init_col = column_info(Config, TEMP_INIT_DB, "t_user", "token_version")
            result["checks"].append({
                "name": "fresh_init_has_token_version",
                "pass": init_col is not None and init_col[0] == "token_version",
                "actual": init_col,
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
    print(f"T13 migration DDL: {'PASS' if result['pass'] else 'FAIL'}; report={report_path}")
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
