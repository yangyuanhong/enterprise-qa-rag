"""T09/T11 isolated DDL probe: integration tables up/down + init.sql fresh init.

Only ``db_enterprise_qa_t09_migration`` (and ``db_enterprise_qa_t09_init``) are
created and dropped in the same run. The real ``db_enterprise_qa``, Chroma and
uploads are never touched. Credentials come from Config and are never printed.

Usage (from repository root):
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t09_migration_ddl_probe.py --reset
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
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "t09"
DEFAULT_REPORT = RUNTIME_DIR / "t09_migration_ddl_report.json"
TEMP_DB = "db_enterprise_qa_t09_migration"
TEMP_INIT_DB = "db_enterprise_qa_t09_init"
UP_SQL = SERVER_DIR / "sql" / "migrations" / "20261204_t09_integration_up.sql"
DOWN_SQL = SERVER_DIR / "sql" / "migrations" / "20261204_t09_integration_down.sql"
INIT_SQL = SERVER_DIR / "sql" / "init.sql"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T09 isolated migration DDL probe")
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
        path = path.cwd() / path
    path = path.resolve()
    if not path.is_relative_to(RUNTIME_DIR.resolve()):
        raise SystemExit(f"refusing report outside {RUNTIME_DIR}: {path}")
    return path


def table_exists(config, database: str, table: str) -> bool:
    conn = connect(config, database)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s", (database, table))
            return int(cur.fetchone()[0]) == 1
    finally:
        conn.close()


def indexes(config, database: str, table: str) -> dict[str, list[str]]:
    conn = connect(config, database)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT INDEX_NAME, COLUMN_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
                "ORDER BY INDEX_NAME, SEQ_IN_INDEX", (database, table))
            result: dict[str, list[str]] = {}
            for name, column in cur.fetchall():
                result.setdefault(name, []).append(column)
            return result
    finally:
        conn.close()


def main() -> int:
    args = parse_args()
    if not TEMP_DB.startswith("db_enterprise_qa_t09_migration"):
        raise SystemExit(f"refusing unsafe temp database: {TEMP_DB}")
    report_path = resolve_report(args.report)
    os.environ["DB_NAME"] = TEMP_DB
    sys.path.insert(0, str(SERVER_DIR))
    from config import Config

    if Config.DB_NAME != TEMP_DB:
        raise SystemExit(f"DB_NAME guard failed: {Config.DB_NAME!r}")

    result: dict = {"task": "T09-migration-ddl", "database": TEMP_DB,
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
            for statement in statements(UP_SQL):
                cur.execute(statement)
            result["checks"].append({
                "name": "up_creates_upload_table",
                "pass": table_exists(Config, TEMP_DB, "t_integration_upload"),
            })
            result["checks"].append({
                "name": "up_creates_import_table",
                "pass": table_exists(Config, TEMP_DB, "t_integration_import"),
            })
            import_indexes = indexes(Config, TEMP_DB, "t_integration_import")
            unique_cols = import_indexes.get("uk_integration_client_idem")
            result["checks"].append({
                "name": "up_has_client_idempotency_unique_key",
                "pass": unique_cols == ["client_name", "idempotency_key"],
                "actual": unique_cols,
            })
            # 两个 NULL 幂等键允许共存（MySQL/SQLite 的多 NULL 规则）。
            cur.execute(
                "INSERT INTO t_integration_import (client_name, idempotency_key, "
                "doc_id, task_id, file_hash) VALUES "
                "('c1', NULL, 1, 1, 'a'), ('c1', NULL, 2, 2, 'b')")
            cur.execute("SELECT COUNT(*) FROM t_integration_import")
            null_rows = int(cur.fetchone()[0])
            result["checks"].append({
                "name": "import_allows_multiple_null_idempotency_keys",
                "pass": null_rows == 2,
                "actual": null_rows,
            })
            # 同一凭据的同一非空键只能有一行。
            cur.execute(
                "INSERT INTO t_integration_import (client_name, idempotency_key, "
                "doc_id, task_id, file_hash) VALUES ('c1', 'same', 3, 3, 'c')")
            duplicate_blocked = False
            try:
                cur.execute(
                    "INSERT INTO t_integration_import (client_name, idempotency_key, "
                    "doc_id, task_id, file_hash) VALUES ('c1', 'same', 4, 4, 'd')")
            except Exception:  # noqa: BLE001 expected duplicate-key failure
                duplicate_blocked = True
                conn.rollback()
            result["checks"].append({
                "name": "import_duplicate_non_null_key_rejected",
                "pass": duplicate_blocked,
            })

            for statement in statements(DOWN_SQL):
                cur.execute(statement)
            result["checks"].append({
                "name": "down_drops_upload_table",
                "pass": not table_exists(Config, TEMP_DB, "t_integration_upload"),
            })
            result["checks"].append({
                "name": "down_drops_import_table",
                "pass": not table_exists(Config, TEMP_DB, "t_integration_import"),
            })

        init_conn = connect(Config)
        try:
            clean = re.sub(r"--.*$", "", INIT_SQL.read_text(encoding="utf-8"), flags=re.M)
            clean = clean.replace("db_enterprise_qa", TEMP_INIT_DB)
            with init_conn.cursor() as cur:
                for statement in [item.strip() for item in clean.split(";")
                                  if item.strip()]:
                    cur.execute(statement)
            result["checks"].append({
                "name": "fresh_init_has_upload_table",
                "pass": table_exists(Config, TEMP_INIT_DB, "t_integration_upload"),
            })
            result["checks"].append({
                "name": "fresh_init_has_import_table",
                "pass": table_exists(Config, TEMP_INIT_DB, "t_integration_import"),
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
        print(f"[{'PASS' if check['pass'] else 'FAIL'}] {check['name']}: {check.get('actual', '')}")
    if result["error"]:
        print(f"[FAIL] error: {result['error']}")
    print(f"T09 migration DDL: {'PASS' if result['pass'] else 'FAIL'}; report={report_path}")
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
