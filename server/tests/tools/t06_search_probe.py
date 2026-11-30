"""T06 isolated search probe.

Runs after ``t01_isolated_run.py --reset`` and uses the same isolated
``db_enterprise_qa_t01`` database and ``tests/.runtime`` Chroma directory.
It calls the real ``POST /api/search`` route through Flask's test client, so
the real MySQL version snapshot, Chroma candidate filter, Ollama embedding and
(optionally) rerank model are exercised.

It does not touch the real ``db_enterprise_qa`` database, ``server/chroma_db``,
``server/uploads``, real accounts, or any non-local service.

Usage (from the repository root):
    $env:PYTHONIOENCODING='utf-8'
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t06_search_probe.py
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t06_search_probe.py --no-rerank
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime"
REPORT_FILE = RUNTIME_DIR / "t06" / "search_probe.json"
TEST_DB_NAME = "db_enterprise_qa_t01"
TEST_COLLECTION = "t01_verification"
TEST_USERNAME = "t01_admin"
TEST_PASSWORD = "t01-local-only"  # test-only credential in the isolated DB

os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T06 isolated search API probe")
    parser.add_argument("--no-rerank", action="store_true",
                        help="disable rerank for this probe run")
    parser.add_argument("--report", default=str(REPORT_FILE))
    return parser.parse_args()


def prepare_env(args: argparse.Namespace) -> None:
    os.environ["DB_NAME"] = TEST_DB_NAME
    os.environ["JWT_SECRET"] = "t01-local-jwt-secret-not-for-production-0123456789"
    os.environ["VISION_MODEL"] = ""
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    if args.no_rerank:
        os.environ["RERANK_MODEL"] = ""


def main() -> int:
    args = parse_args()
    prepare_env(args)
    sys.path.insert(0, str(SERVER_DIR))

    from config import Config

    if Config.DB_NAME != TEST_DB_NAME:
        print(f"refusing to run: DB_NAME={Config.DB_NAME!r}, expected {TEST_DB_NAME!r}",
              file=sys.stderr)
        return 1

    Config.UPLOAD_DIR = str(RUNTIME_DIR / "uploads")
    Config.IMAGE_DIR = str(RUNTIME_DIR / "uploads" / "images")
    Config.CHROMA_DIR = str(RUNTIME_DIR / "chroma_t01")
    Config.CHROMA_COLLECTION = TEST_COLLECTION
    Config.VISION_MODEL = ""

    from app import create_app
    from extensions import db
    from models import Document, DocumentVersion

    app = create_app()
    app.config.update(TESTING=True)
    client = app.test_client()

    response = client.post("/api/auth/login", json={
        "username": TEST_USERNAME, "password": TEST_PASSWORD})
    body = response.get_json()
    if response.status_code != 200 or body.get("code") != 0:
        print(f"login failed: HTTP {response.status_code} {body}", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {body['data']['token']}"}

    with app.app_context():
        docs = {doc.file_name: doc for doc in Document.query.all()}
        missing = [name for name in (
            "t01_reading_notes.txt", "t01_equipment_table.docx", "t01_travel_plan.pdf")
            if name not in docs]
        if missing:
            print(f"missing T01 documents: {missing}; run t01_isolated_run.py --reset first",
                  file=sys.stderr)
            return 1
        doc_ids = {name: doc.id for name, doc in docs.items()}
        kb_id = docs["t01_reading_notes.txt"].kb_id

        # A document whose active pointer points at a writing version must be invisible.
        invalid = Document(
            kb_id=kb_id,
            file_name="t06_invalid_version.txt",
            file_path="tests/.runtime/t06/invalid.txt",
            file_type="txt",
            file_size=1,
            status=Document.STATUS_DONE,
        )
        db.session.add(invalid)
        db.session.flush()
        invalid_version = DocumentVersion(
            doc_id=invalid.id, version_no=1,
            status=DocumentVersion.STATUS_WRITING,
            chunk_count=0, expected_chunk_count=2,
        )
        db.session.add(invalid_version)
        db.session.flush()
        invalid.active_version_id = invalid_version.id
        db.session.commit()
        invalid_doc_id = invalid.id
        invalid_version_id = invalid_version.id

    checks: list[dict] = []

    def record(name: str, passed: bool, details: dict) -> None:
        checks.append({"name": name, "passed": bool(passed), "details": details})
        print(f"[{'PASS' if passed else 'FAIL'}] {name}: {json.dumps(details, ensure_ascii=False)[:300]}")

    def search(payload: dict, with_auth: bool = True):
        headers_arg = headers if with_auth else {}
        resp = client.post("/api/search", json=payload, headers=headers_arg)
        return resp, (resp.get_json(silent=True) or {})

    # 1. Login is required.
    resp, body = search({"query": "番茄钟"}, with_auth=False)
    record("auth_required", resp.status_code == 401 and body.get("code") == 401,
           {"http_status": resp.status_code, "code": body.get("code")})

    # 2. Chinese query returns the actual note text and required fields.
    resp, body = search({"query": "一个番茄钟包含多长时间的专注和休息？", "limit": 4})
    results = (body.get("data") or {}).get("results") or []
    chinese = next((r for r in results
                    if r.get("file_name") == "t01_reading_notes.txt"), None)
    required = {"chunk_id", "doc_id", "file_name", "section", "content",
                "version", "score", "score_type"}
    record(
        "chinese_query_returns_real_text",
        resp.status_code == 200 and body.get("code") == 0 and chinese is not None
        and required.issubset(chinese)
        and "25 分钟" in (chinese or {}).get("content", ""),
        {
            "http_status": resp.status_code,
            "result_count": len(results),
            "file_name": (chinese or {}).get("file_name"),
            "chunk_id": (chinese or {}).get("chunk_id"),
            "version": (chinese or {}).get("version"),
            "score_type": (chinese or {}).get("score_type"),
            "has_page": "page" in (chinese or {}),
            "content_head": ((chinese or {}).get("content") or "")[:120],
        },
    )

    # 3. Numbered query recalls the DOCX table row, not only the vector ranking.
    resp, body = search({"query": "设备 EQ-204 的负责人是谁？", "limit": 4})
    results = (body.get("data") or {}).get("results") or []
    numbered = next((r for r in results
                     if r.get("file_name") == "t01_equipment_table.docx"
                     and "EQ-204" in r.get("content", "")), None)
    record(
        "numbered_query_recalls_docx_row",
        resp.status_code == 200 and numbered is not None,
        {
            "result_count": len(results),
            "file_name": (numbered or {}).get("file_name"),
            "score_type": (numbered or {}).get("score_type"),
            "content_head": ((numbered or {}).get("content") or "")[:120],
        },
    )

    # 4. Document filter keeps every result in the requested document.
    travel_id = doc_ids["t01_travel_plan.pdf"]
    resp, body = search({"query": "杭州之行的行程安排", "doc_ids": [travel_id], "limit": 5})
    results = (body.get("data") or {}).get("results") or []
    record(
        "document_filter_limits_results",
        resp.status_code == 200 and bool(results)
        and all(r.get("doc_id") == travel_id for r in results),
        {
            "doc_id": travel_id,
            "result_count": len(results),
            "result_doc_ids": [r.get("doc_id") for r in results],
            "file_names": [r.get("file_name") for r in results],
        },
    )

    # 5. A non-active writing version is hidden by the shared version snapshot.
    resp, body = search({"query": "失效版本不应被检索", "doc_ids": [invalid_doc_id]})
    results = (body.get("data") or {}).get("results")
    record(
        "invalid_version_hidden",
        resp.status_code == 200 and results == [],
        {"doc_id": invalid_doc_id, "result_count": len(results or [])},
    )

    # Remove the synthetic invalid-version rows from the isolated DB.
    with app.app_context():
        version = db.session.get(DocumentVersion, invalid_version_id)
        doc = db.session.get(Document, invalid_doc_id)
        if version is not None:
            db.session.delete(version)
        if doc is not None:
            db.session.delete(doc)
        db.session.commit()

    passed = sum(1 for item in checks if item["passed"])
    report = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "db_name": Config.DB_NAME,
        "chroma_dir": str(Path(Config.CHROMA_DIR).relative_to(SERVER_DIR)).replace("\\", "/"),
        "chroma_collection": Config.CHROMA_COLLECTION,
        "rerank_enabled": bool(Config.RERANK_MODEL),
        "real_db_touched": False,
        "real_chroma_touched": False,
        "real_uploads_touched": False,
        "checks": checks,
        "summary": {"passed": passed, "total": len(checks)},
    }
    report_path = Path(args.report).resolve()
    if not report_path.is_relative_to((RUNTIME_DIR / "t06").resolve()):
        raise SystemExit(f"refusing to write report outside tests/.runtime/t06: {report_path}")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\nT06 search probe: {passed}/{len(checks)} pass; report={report_path}")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
