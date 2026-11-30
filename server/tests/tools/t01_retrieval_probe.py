"""Print retrieval/rerank scores for the T01 PDF failure cases.

Reads only the isolated Chroma index under ``server/tests/.runtime/chroma_t01``
and the isolated ``db_enterprise_qa_t01`` effective-version mapping; calls the
local Ollama embedding + rerank models. It does not touch the real Chroma index,
``db_enterprise_qa``, or the real uploads directory.

Prerequisite: run ``t01_isolated_run.py --reset`` (with or without --qa) so the
isolated index and T04b version rows exist.

Usage (from the repository root):
    server/.venv/Scripts/python.exe server/tests/tools/t01_retrieval_probe.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime"


def main() -> int:
    os.environ["DB_NAME"] = "db_enterprise_qa_t01"
    os.environ["VISION_MODEL"] = ""
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    sys.path.insert(0, str(SERVER_DIR))

    from flask import Flask

    from config import Config
    from extensions import db
    Config.CHROMA_DIR = str(RUNTIME_DIR / "chroma_t01")
    Config.CHROMA_COLLECTION = "t01_verification"
    Config.VISION_MODEL = ""

    if Config.DB_NAME != "db_enterprise_qa_t01":
        print(f"refusing non-T01 database: {Config.DB_NAME!r}", file=sys.stderr)
        return 1
    if not Path(Config.CHROMA_DIR).exists():
        print(f"isolated Chroma not found: {Config.CHROMA_DIR}", file=sys.stderr)
        return 1

    from services.rerank_service import RerankService
    from services.vector_store import VectorStore

    app = Flask(__name__)
    app.config.from_object(Config)
    db.init_app(app)
    queries = [
        "杭州之行的出行日期是哪几天？",
        "杭州旅行的预算总额是多少？",
        "旅行预算总额",
    ]
    with app.app_context():
        for query in queries:
            print("=" * 30)
            print("QUERY:", query)
            results = VectorStore.search(query, k=8)
            print("-- vector top 5 --")
            for doc, score in results[:5]:
                print(f"{float(score):.4f} {doc.metadata.get('file_name')} "
                      f"{doc.page_content[:70]!r}")
            ranked = RerankService.rerank(query, [doc for doc, _ in results])
            print("-- rerank top 5 --")
            for doc, score in ranked[:5]:
                print(f"{float(score):.4f} {doc.metadata.get('file_name')} "
                      f"{doc.page_content[:70]!r}")
            print("-- PDF chunks --")
            for doc, score in ranked:
                if doc.metadata.get("file_name") == "t01_travel_plan.pdf":
                    print(f"{float(score):.4f} {doc.page_content[:100]!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
