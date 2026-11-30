"""T04b isolated DDL probe: apply up/down migration SQL to a temporary MySQL DB.

This validates only the SQL shape (columns, table, indexes, down migration).
It does NOT migrate a real database or touch Chroma. The dedicated temporary
database ``db_enterprise_qa_t04b_migration`` is created and dropped in the same
run. Credentials come from Config and are never printed.

Usage (from repository root):
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t04b_migration_ddl_probe.py --reset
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
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "t04b"
DEFAULT_REPORT = RUNTIME_DIR / "migration_ddl_report.json"
TEMP_DB = "db_enterprise_qa_t04b_migration"
UP_SQL = SERVER_DIR / "sql" / "migrations" / "20261128_t04b_index_versions_up.sql"
DOWN_SQL = SERVER_DIR / "sql" / "migrations" / "20261128_t04b_index_versions_down.sql"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T04b isolated migration DDL probe")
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
    if TEMP_DB == "db_enterprise_qa" or not TEMP_DB.startswith("db_enterprise_qa_t04b_migration"):
        raise SystemExit(f"refusing unsafe temp database: {TEMP_DB}")
    report_path = resolve_report(args.report)
    os.environ["DB_NAME"] = TEMP_DB
    sys.path.insert(0, str(SERVER_DIR))
    from config import Config

    if Config.DB_NAME != TEMP_DB:
        raise SystemExit(f"DB_NAME guard failed: {Config.DB_NAME!r}")

    result: dict = {"task": "T04b-migration-ddl", "database": TEMP_DB,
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
            cur.execute("CREATE TABLE t_document (id INT NOT NULL AUTO_INCREMENT "
                        "PRIMARY KEY, uploaded_by INT NULL) ENGINE=InnoDB")
            for statement in statements(UP_SQL):
                cur.execute(statement)
            cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='t_document' "
                "AND COLUMN_NAME IN ('active_version_id','index_generation')",
                (TEMP_DB,),
            )
            up_columns = sorted(row[0] for row in cur.fetchall())
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='t_document_version'",
                (TEMP_DB,),
            )
            up_table = int(cur.fetchone()[0])
            result["checks"].append({
                "name": "up_columns", "pass": up_columns == [
                    "active_version_id", "index_generation"],
                "actual": up_columns,
            })
            result["checks"].append({
                "name": "up_version_table", "pass": up_table == 1, "actual": up_table,
            })

            for statement in statements(DOWN_SQL):
                cur.execute(statement)
            cur.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='t_document' "
                "AND COLUMN_NAME IN ('active_version_id','index_generation')",
                (TEMP_DB,),
            )
            down_columns = sorted(row[0] for row in cur.fetchall())
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='t_document_version'",
                (TEMP_DB,),
            )
            down_table = int(cur.fetchone()[0])
            result["checks"].append({
                "name": "down_columns_removed", "pass": down_columns == [],
                "actual": down_columns,
            })
            result["checks"].append({
                "name": "down_version_table_removed", "pass": down_table == 0,
                "actual": down_table,
            })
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
    print(f"T04b migration DDL: {'PASS' if result['pass'] else 'FAIL'}; report={report_path}")
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
