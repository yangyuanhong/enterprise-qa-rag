"""T04b 旧索引 metadata 回填与 v1 版本建立（默认 dry-run）。

安全约束
--------
* 默认只读 dry-run；``--apply`` 必须同时提供 ``--backup-confirmed`` 和
  ``--confirm-db <数据库名>``；
* 数据库名必须是 ``db_enterprise_qa`` 或 ``db_enterprise_qa_*``；
  生产库 ``db_enterprise_qa`` 还要额外 ``--allow-production``；
* 只回填 Chroma metadata（ver_key/chunk_id/version/seq），不重算向量；
* 只处理没有 active_version_id 的旧文档，已迁移文档只做校验；
* 不删除任何片段，不清理旧版本，不读 .env 内容到输出。

生产迁移顺序见 docs/T04b-验证记录.md：先备份，再停写，运行本脚本 dry-run，
确认计数后 apply，最后切换新代码读路径并验证；回滚依赖旧片段仍在。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

DB_NAME_RE = re.compile(r"^db_enterprise_qa(?:_[a-z0-9_]+)?$")
PRODUCTION_DB = "db_enterprise_qa"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T04b legacy index metadata migration")
    parser.add_argument("--db-name", required=True,
                        help="目标数据库名；必须与运行环境 DB_NAME 一致")
    parser.add_argument("--apply", action="store_true",
                        help="实际写 Chroma/MySQL；默认 dry-run")
    parser.add_argument("--backup-confirmed", action="store_true",
                        help="确认已备份 MySQL、Chroma 和原始文件；apply 时必填")
    parser.add_argument("--confirm-db", default="",
                        help="apply 时再次输入数据库名，防止连错库")
    parser.add_argument("--allow-production", action="store_true",
                        help="允许连接 db_enterprise_qa；仍默认 dry-run")
    parser.add_argument("--doc-id", type=int, action="append", default=None,
                        help="只迁移指定文档，可重复；默认全部文档")
    parser.add_argument("--report", default="",
                        help="可选 JSON 报告路径，必须位于 server/tests/.runtime/ 下")
    return parser.parse_args()


def load_config(db_name: str):
    # Config 在导入时读取 .env；显式环境变量优先，且不会打印凭据。
    os.environ["DB_NAME"] = db_name
    from config import Config

    if Config.DB_NAME != db_name:
        raise SystemExit(f"DB_NAME guard failed: {Config.DB_NAME!r} != {db_name!r}")
    return Config


def resolve_report_path(raw: str) -> Path | None:
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    runtime = (SERVER_DIR / "tests" / ".runtime").resolve()
    if not path.is_relative_to(runtime):
        raise SystemExit(f"refusing report outside server/tests/.runtime: {path}")
    return path


def main() -> int:
    args = parse_args()
    if not DB_NAME_RE.match(args.db_name):
        raise SystemExit(f"refusing unexpected database name: {args.db_name!r}")
    if args.db_name == PRODUCTION_DB and not args.allow_production:
        raise SystemExit("refusing production database without --allow-production")
    if args.apply:
        if not args.backup_confirmed:
            raise SystemExit("refusing --apply without --backup-confirmed")
        if args.confirm_db != args.db_name:
            raise SystemExit("--confirm-db must exactly match --db-name")
    report_path = resolve_report_path(args.report)

    Config = load_config(args.db_name)
    from flask import Flask
    from extensions import db
    from models import Document
    from services.index_migration_service import IndexMigrationService

    app = Flask(__name__)
    app.config.from_object(Config)
    db.init_app(app)
    results = []
    with app.app_context():
        query = Document.query.order_by(Document.id)
        if args.doc_id:
            query = query.filter(Document.id.in_(args.doc_id))
        docs = query.all()
        if not docs:
            print("no documents selected")
        for doc in docs:
            try:
                result = IndexMigrationService.migrate_document(doc.id, dry_run=not args.apply)
                payload = result.to_dict()
            except Exception as exc:  # noqa: BLE001 单文档失败继续报告其余文档
                db.session.rollback()
                payload = {"doc_id": doc.id, "status": "error", "detail": str(exc)[:500]}
            results.append(payload)
            print(f"doc={payload['doc_id']} status={payload['status']} "
                  f"version={payload.get('version_no')} chunks={payload.get('chunks')} "
                  f"backfilled={payload.get('backfilled')} detail={payload.get('detail', '')}")

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps({"db_name": args.db_name, "apply": args.apply,
                        "results": results}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"report={report_path}")
    return 1 if any(item["status"] == "error" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
