"""T08 isolated verification: downtime backup + restore, docs and retrieval compared.

Scope
-----
* Only ``db_enterprise_qa_t08`` and ``server/tests/.runtime/t08`` are used.
* Synthetic documents and deterministic 8-dimensional embeddings; no Ollama,
  no real uploads, no real ``db_enterprise_qa`` / ``server/chroma_db``.
* Runs the real ``server/scripts/kb_backup.py`` (mysqldump + copy) and restore
  path, then compares the document list and retrieval results before/after.

Usage (from repository root, PowerShell):
    $env:PYTHONIOENCODING='utf-8'
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t08_backup_restore_probe.py --reset

The JSON report is written under ``server/tests/.runtime/t08/``.
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import shutil
import sys
import traceback
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

# Must be set before chromadb is imported.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

SERVER_DIR = Path(__file__).resolve().parents[2]
TESTS_DIR = SERVER_DIR / "tests"
RUNTIME_DIR = TESTS_DIR / ".runtime" / "t08"
DEFAULT_REPORT = RUNTIME_DIR / "t08_backup_restore_report.json"
TEST_DB_NAME = "db_enterprise_qa_t08"
COLLECTION_NAME = "t08_main"


class Evidence:
    def __init__(self) -> None:
        self.checks: list[dict] = []

    def add(self, group: str, name: str, status: str, expected, actual,
            detail: str = "") -> bool:
        self.checks.append({
            "group": group, "name": name, "status": status,
            "expected": expected, "actual": actual, "detail": detail,
        })
        mark = {"pass": "PASS", "fail": "FAIL", "observed": "OBS "}.get(status, "????")
        print(f"[{mark}] {group}/{name}: {detail or actual}")
        return status == "pass"

    def check(self, group: str, name: str, condition: bool, expected, actual,
              detail: str = "") -> bool:
        return self.add(group, name, "pass" if condition else "fail",
                        expected, actual, detail)

    def summary(self) -> dict:
        counts = {"pass": 0, "fail": 0, "observed": 0}
        for check in self.checks:
            counts[check["status"]] = counts.get(check["status"], 0) + 1
        return counts


class MySQLHarness:
    def __init__(self, config) -> None:
        self.host = config.DB_HOST
        self.port = config.DB_PORT
        self.user = config.DB_USER
        self.password = config.DB_PASSWORD
        self.version = ""

    def _connect(self, database: str | None = None):
        import pymysql

        kwargs = {
            "host": self.host, "port": self.port, "user": self.user,
            "password": self.password, "charset": "utf8mb4",
            "connect_timeout": 5, "autocommit": True,
        }
        if database:
            kwargs["database"] = database
        return pymysql.connect(**kwargs)

    def recreate(self) -> str:
        if not TEST_DB_NAME.startswith("db_enterprise_qa_t08"):
            raise SystemExit(f"refusing unsafe test database name: {TEST_DB_NAME}")
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT VERSION() AS version")
                self.version = str(cur.fetchone()[0])
                cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`")
                cur.execute(
                    f"CREATE DATABASE `{TEST_DB_NAME}` "
                    "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
        finally:
            conn.close()
        return self.version


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T08 isolated backup/restore probe")
    parser.add_argument("--reset", action="store_true", required=True,
                        help="recreate db_enterprise_qa_t08 and tests/.runtime/t08")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    return parser.parse_args()


def prepare_env() -> None:
    os.environ["DB_NAME"] = TEST_DB_NAME
    os.environ["ANONYMIZED_TELEMETRY"] = "False"


def load_config():
    prepare_env()
    sys.path.insert(0, str(SERVER_DIR))
    from config import Config

    if Config.DB_NAME != TEST_DB_NAME:
        raise SystemExit(
            f"isolation guard failed: Config.DB_NAME={Config.DB_NAME!r}")
    return Config


def resolve_report_path(raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    resolved = path.resolve()
    if not resolved.is_relative_to(RUNTIME_DIR.resolve()):
        raise SystemExit(f"refusing report outside isolated runtime dir: {resolved}")
    return resolved


def reset_runtime() -> None:
    runtime = RUNTIME_DIR.resolve()
    if not runtime.is_relative_to(TESTS_DIR.resolve()) or runtime.name != "t08":
        raise SystemExit(f"refusing to clear unexpected runtime dir: {runtime}")
    if runtime.exists():
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True, exist_ok=True)


class FakeEmbeddings:
    """Deterministic 8-d vectors; ALPHA/BETA 各映射到不同方向，其余落到同一兜底向量。"""

    def _vector(self, text: str) -> list[float]:
        if "BETA" in text:
            return [0.6, 0.8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        if "ALPHA" in text:
            return [0.8, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        return [0.5, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    def embed_documents(self, texts):
        return [self._vector(text) for text in texts]

    def embed_query(self, text):
        return self._vector(text)


def install_chroma(Config, runtime: Path) -> None:
    from langchain_chroma import Chroma
    from services.vector_store import VectorStore

    Config.CHROMA_DIR = str(runtime / "chroma")
    Config.CHROMA_COLLECTION = COLLECTION_NAME
    VectorStore._instance = None
    VectorStore._instance = Chroma(
        collection_name=COLLECTION_NAME,
        embedding_function=FakeEmbeddings(),
        persist_directory=str(runtime / "chroma"),
        collection_metadata={"hnsw:space": "cosine"},
    )


def close_chroma() -> None:
    """释放 Chroma 客户端句柄，模拟停机后进程退出（否则 Windows 会锁住段文件）。"""
    from services.vector_store import VectorStore

    instance = VectorStore._instance
    VectorStore._instance = None
    if instance is not None:
        try:
            instance._client.close()
        except Exception:  # noqa: BLE001 关闭失败不应阻断备份流程
            pass
    gc.collect()


def make_doc(kb, name: str, label: str):
    from extensions import db
    from models import Document

    uploads = RUNTIME_DIR / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    path = uploads / name
    path.write_text(f"T08 synthetic {name}", encoding="utf-8")
    doc = Document(
        kb_id=kb.id, file_name=name, file_path=f"uploads/{name}", file_type="txt",
        file_size=path.stat().st_size, status=Document.STATUS_PENDING,
        chunk_count=0,
    )
    db.session.add(doc)
    db.session.commit()
    return doc, label


def index_doc(doc, label: str, count: int) -> None:
    from unittest.mock import patch

    from services.document_service import DocumentService
    from services.image_service import ImageService

    chunks = [__import__("langchain_core.documents", fromlist=["Document"]).Document(
        page_content=f"T08_{label} 片段 {i}", metadata={"section": label})
        for i in range(count)]
    with patch.object(DocumentService, "extract_text", return_value="T08 synthetic markdown"), \
         patch("services.document_service.split_markdown", return_value=chunks), \
         patch.object(ImageService, "enabled", return_value=False):
        return DocumentService.index_document(doc)


def doc_snapshot():
    from extensions import db
    from models import Document, DocumentVersion

    db.session.expire_all()
    docs = (Document.query.order_by(Document.id).all())
    versions = (DocumentVersion.query
                .order_by(DocumentVersion.doc_id, DocumentVersion.version_no).all())
    return {
        "documents": [(d.id, d.file_name, d.status, d.active_version_id,
                       d.chunk_count, d.index_generation) for d in docs],
        "versions": [(v.doc_id, v.version_no, v.status, v.chunk_count,
                      v.expected_chunk_count) for v in versions],
    }


def retrieval_snapshot(kb_id: int):
    from services.vector_store import VectorStore

    vector = VectorStore.search("T08_ALPHA", 10, kb_id=kb_id)
    keyword = VectorStore.keyword_search("T08_ALPHA", 10, kb_id=kb_id)
    return {
        "vector_chunk_ids": sorted(d.metadata.get("chunk_id") for d, _ in vector),
        "vector_scores": {d.metadata.get("chunk_id"): round(score, 6)
                          for d, score in vector},
        "keyword_chunk_ids": sorted(d.metadata.get("chunk_id") for d in keyword),
    }


def main() -> int:
    args = parse_args()
    report_path = resolve_report_path(args.report)
    reset_runtime()
    Config = load_config()
    harness = MySQLHarness(Config)
    mysql_version = harness.recreate()

    from flask import Flask
    from extensions import db
    import services.document_service as document_service
    from models import KnowledgeBase

    Config.UPLOAD_DIR = str(RUNTIME_DIR / "uploads")
    Config.IMAGE_DIR = str(RUNTIME_DIR / "uploads" / "images")
    document_service.BASE_DIR = str(RUNTIME_DIR)
    install_chroma(Config, RUNTIME_DIR)

    app = Flask(__name__)
    app.config.from_object(Config)
    db.init_app(app)
    evidence = Evidence()
    error_text = ""
    backup_dir: Path | None = None
    with app.app_context():
        try:
            db.create_all()
            kb = KnowledgeBase(name="T08 备份知识库", description="")
            db.session.add(kb)
            db.session.commit()

            doc1, _ = make_doc(kb, "alpha.txt", "ALPHA")
            doc2, _ = make_doc(kb, "beta.md", "BETA")
            index_doc(doc1, "ALPHA", 2)
            index_doc(doc2, "BETA", 2)
            db.session.expire_all()

            before_docs = doc_snapshot()
            before_retrieval = retrieval_snapshot(kb.id)
            evidence.check("baseline", "two_docs_indexed",
                           len(before_docs["documents"]) == 2
                           and before_retrieval["vector_chunk_ids"]
                           and before_retrieval["keyword_chunk_ids"],
                           "2 docs, vector+keyword hits",
                           {"docs": len(before_docs["documents"]),
                            "vector": len(before_retrieval["vector_chunk_ids"]),
                            "keyword": len(before_retrieval["keyword_chunk_ids"])})

            # 停机一致性：先释放 Chroma 句柄（相当于停进程），再备份，模拟没有在途写入的时点。
            close_chroma()

            sys.path.insert(0, str(SERVER_DIR / "scripts"))
            import kb_backup  # noqa: E402

            backup_root = RUNTIME_DIR / "backups"
            backup_args = SimpleNamespace(
                db_name=TEST_DB_NAME, backup_dir=str(backup_root),
                uploads_dir=str(RUNTIME_DIR / "uploads"),
                chroma_dir=str(RUNTIME_DIR / "chroma"),
                wait_seconds=0, mysqldump="mysqldump",
            )
            rc = kb_backup.do_backup(backup_args, Config)
            evidence.check("backup", "tool_returns_zero", rc == 0, 0, rc)
            backups = sorted(backup_root.glob("kb_backup_*"))
            evidence.check("backup", "backup_dir_created",
                           len(backups) == 1 and (backups[0] / "manifest.json").exists(),
                           "1 backup with manifest", [p.name for p in backups])
            backup_dir = backups[0]

            # 模拟故障：清空数据库与上传/Chroma 目录。
            db.session.remove()
            db.engine.dispose()
            harness.recreate()
            for sub in ("uploads", "chroma"):
                target = RUNTIME_DIR / sub
                if target.exists():
                    shutil.rmtree(target)

            restore_args = SimpleNamespace(
                db_name=TEST_DB_NAME, backup_dir=str(backup_dir),
                uploads_dir=str(RUNTIME_DIR / "uploads"),
                chroma_dir=str(RUNTIME_DIR / "chroma"),
                mysql="mysql", force=True,
            )
            rc2 = kb_backup.do_restore(restore_args, Config)
            evidence.check("restore", "tool_returns_zero", rc2 == 0, 0, rc2)

            # 重新打开恢复后的 Chroma，再读文档与检索结果。
            install_chroma(Config, RUNTIME_DIR)
            db.session.remove()
            after_docs = doc_snapshot()
            after_retrieval = retrieval_snapshot(kb.id)

            evidence.check("compare", "documents_identical",
                           after_docs == before_docs, before_docs, after_docs)
            evidence.check("compare", "retrieval_identical",
                           after_retrieval == before_retrieval,
                           before_retrieval, after_retrieval)
        except Exception:  # noqa: BLE001 collect failure into report
            error_text = traceback.format_exc()
            evidence.add("probe", "unexpected_exception", "fail", "no exception",
                         error_text.splitlines()[-1] if error_text else "unknown",
                         "see report traceback")

    counts = evidence.summary()
    report = {
        "task": "T08",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "environment": {
            "python": sys.version.split()[0],
            "mysql": mysql_version,
            "database": TEST_DB_NAME,
            "runtime_dir": str(RUNTIME_DIR),
            "backup_dir": str(backup_dir) if backup_dir else "",
            "embeddings": "deterministic 8-d fake; no Ollama",
        },
        "summary": counts,
        "checks": evidence.checks,
        "traceback": error_text,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print()
    print(f"T08: {counts['pass']} pass / {counts['fail']} fail / "
          f"{counts['observed']} observed; report={report_path}")
    return 0 if counts["fail"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
