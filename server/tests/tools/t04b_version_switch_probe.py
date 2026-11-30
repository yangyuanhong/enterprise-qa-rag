"""T04b isolated verification: product versioning against dedicated MySQL + Chroma.

Scope
-----
* Only ``db_enterprise_qa_t04b`` and ``server/tests/.runtime/t04b`` are used.
* Synthetic documents and deterministic 8-dimensional embeddings; no Ollama,
  no real uploads, no real ``db_enterprise_qa`` / ``server/chroma_db``.
* Runs the product code paths (DocumentService, IndexVersionService,
  VectorStore, IndexMigrationService) rather than a copy of the logic.
* Covers first failure, partial rebuild failure with old version still
  searchable, residue isolation, retry, successful switch, stable-ID upsert,
  empty effective set short-circuit, candidate-stage filtering on both paths,
  cleanup, delete, legacy metadata migration and rollback.

Usage (from repository root, PowerShell):
    $env:PYTHONIOENCODING='utf-8'
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t04b_version_switch_probe.py --reset

The JSON report is written under ``server/tests/.runtime/t04b/``.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import traceback
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# Must be set before chromadb is imported.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

SERVER_DIR = Path(__file__).resolve().parents[2]
TESTS_DIR = SERVER_DIR / "tests"
RUNTIME_DIR = TESTS_DIR / ".runtime" / "t04b"
DEFAULT_REPORT = RUNTIME_DIR / "t04b_report.json"
TEST_DB_NAME = "db_enterprise_qa_t04b"
COLLECTION_NAME = "t04b_main"


class Evidence:
    """Collect pass/fail/observed checks and print one concise line each."""

    def __init__(self) -> None:
        self.checks: list[dict] = []

    def add(self, group: str, name: str, status: str, expected, actual,
            detail: str = "") -> bool:
        record = {
            "group": group, "name": name, "status": status,
            "expected": expected, "actual": actual, "detail": detail,
        }
        self.checks.append(record)
        mark = {"pass": "PASS", "fail": "FAIL", "observed": "OBS "}.get(status, "????")
        print(f"[{mark}] {group}/{name}: {detail or actual}")
        return status == "pass"

    def check(self, group: str, name: str, condition: bool, expected, actual,
              detail: str = "") -> bool:
        return self.add(group, name, "pass" if condition else "fail",
                        expected, actual, detail)

    def observed(self, group: str, name: str, expected, actual, detail: str = "") -> bool:
        return self.add(group, name, "observed", expected, actual, detail)

    def summary(self) -> dict:
        counts = {"pass": 0, "fail": 0, "observed": 0}
        for check in self.checks:
            counts[check["status"]] = counts.get(check["status"], 0) + 1
        return counts


@dataclass
class ProbeState:
    """Mutable objects shared by the scenario functions."""

    app: object
    kb1: object | None = None
    kb2: object | None = None
    doc1: object | None = None
    doc2: object | None = None
    doc3: object | None = None
    doc4: object | None = None
    notes: dict = field(default_factory=dict)


class MySQLHarness:
    """Create/drop only the dedicated T04b database. Credentials never printed."""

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
            "cursorclass": pymysql.cursors.DictCursor,
        }
        if database:
            kwargs["database"] = database
        return pymysql.connect(**kwargs)

    def recreate(self) -> str:
        if not TEST_DB_NAME.startswith("db_enterprise_qa_t04b"):
            raise SystemExit(f"refusing unsafe test database name: {TEST_DB_NAME}")
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT VERSION() AS version")
                self.version = str(cur.fetchone()["version"])
                cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`")
                cur.execute(
                    f"CREATE DATABASE `{TEST_DB_NAME}` "
                    "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
        finally:
            conn.close()
        return self.version


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T04b isolated version-switch probe")
    parser.add_argument("--reset", action="store_true", required=True,
                        help="recreate db_enterprise_qa_t04b and tests/.runtime/t04b")
    parser.add_argument("--report", default=str(DEFAULT_REPORT),
                        help="JSON report under tests/.runtime/t04b")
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
            f"isolation guard failed: Config.DB_NAME={Config.DB_NAME!r}, "
            f"expected {TEST_DB_NAME!r}"
        )
    return Config


def resolve_report_path(raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    resolved = path.resolve()
    runtime = RUNTIME_DIR.resolve()
    if not resolved.is_relative_to(runtime):
        raise SystemExit(f"refusing report outside isolated runtime dir: {resolved}")
    return resolved


def reset_runtime() -> None:
    runtime = RUNTIME_DIR.resolve()
    if not runtime.is_relative_to(TESTS_DIR.resolve()) or runtime.name != "t04b":
        raise SystemExit(f"refusing to clear unexpected runtime dir: {runtime}")
    if runtime.exists():
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True, exist_ok=True)


class FakeEmbeddings:
    """Deterministic 8-d vectors; POISON is an exact match for the query."""

    def _vector(self, text: str) -> list[float]:
        if "POISON" in text or text == "QUERY":
            return [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        if "ALPHA" in text:
            return [0.8, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        if "BETA" in text:
            return [0.6, 0.8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        return [0.5, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    def embed_documents(self, texts):
        return [self._vector(text) for text in texts]

    def embed_query(self, text):
        return self._vector("QUERY")


def install_chroma(Config, runtime: Path) -> None:
    from langchain_chroma import Chroma
    from services.vector_store import VectorStore

    Config.CHROMA_DIR = str(runtime / "chroma")
    Config.CHROMA_COLLECTION = COLLECTION_NAME
    VectorStore._instance = Chroma(
        collection_name=COLLECTION_NAME,
        embedding_function=FakeEmbeddings(),
        persist_directory=str(runtime / "chroma"),
        collection_metadata={"hnsw:space": "cosine"},
    )


def make_doc(state: ProbeState, kb, name: str, chunk_count: int = 0):
    from extensions import db
    from models import Document

    uploads = RUNTIME_DIR / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    path = uploads / name
    path.write_text(f"T04b synthetic {name}", encoding="utf-8")
    doc = Document(
        kb_id=kb.id, file_name=name, file_path=f"uploads/{name}", file_type="txt",
        file_size=path.stat().st_size, status=Document.STATUS_PENDING,
        chunk_count=chunk_count,
    )
    db.session.add(doc)
    db.session.commit()
    return doc


def make_chunks(label: str, count: int):
    from langchain_core.documents import Document as LCDocument

    return [LCDocument(page_content=f"T04B_{label} 片段 {i}",
                       metadata={"section": label}) for i in range(count)]


def index_doc(doc, count: int, label: str, *, fail_after: int | None = None,
              suppress_abort: bool = False):
    """Run the real index pipeline with synthetic chunks and optional failure."""
    from unittest.mock import patch

    from services.document_service import DocumentService
    from services.image_service import ImageService
    from services.index_version_service import IndexVersionService
    from services.vector_store import VectorStore

    chunks = make_chunks(label, count)
    with ExitStack() as stack:
        stack.enter_context(patch.object(DocumentService, "extract_text",
                                         return_value="T04b synthetic markdown"))
        stack.enter_context(patch("services.document_service.split_markdown",
                                  return_value=chunks))
        stack.enter_context(patch.object(ImageService, "enabled", return_value=False))
        if fail_after is not None:
            original = VectorStore.add_chunks

            def partial(chunks_arg, on_progress=None, ids=None):
                limit = min(fail_after, len(chunks_arg))
                if limit:
                    original(chunks_arg[:limit],
                             ids=ids[:limit] if ids is not None else None)
                if on_progress:
                    on_progress(limit, len(chunks_arg))
                raise RuntimeError("synthetic partial Chroma write")

            stack.enter_context(patch.object(VectorStore, "add_chunks",
                                             side_effect=partial))
        if suppress_abort:
            stack.enter_context(patch.object(IndexVersionService, "abort_version",
                                             return_value=None))
        return DocumentService.index_document(doc)


def fresh_doc(doc_id: int):
    from extensions import db
    from models import Document

    db.session.expire_all()
    return db.session.get(Document, doc_id)


def versions(doc_id: int):
    from extensions import db
    from models import DocumentVersion

    db.session.expire_all()
    return (DocumentVersion.query.filter_by(doc_id=doc_id)
            .order_by(DocumentVersion.version_no).all())


def snapshot(evidence: Evidence):
    from services.index_version_service import IndexVersionService

    return IndexVersionService.capture_snapshot()


def run_scenario(Config, state: ProbeState, evidence: Evidence) -> None:
    from extensions import db
    from models import Document, DocumentVersion, KnowledgeBase
    from services.document_service import DocumentService
    from services.index_migration_service import IndexMigrationService
    from services.index_version_service import (
        ROLLBACK_REQUIRES_REINDEX, IndexVersionService,
    )
    from services.vector_store import VectorStore

    # ---------------------------------------------------------------
    # 1. Two complete v1 docs; first failure in a separate KB.
    # ---------------------------------------------------------------
    kb1 = KnowledgeBase(name="T04b 主知识库", description="")
    kb2 = KnowledgeBase(name="T04b 失败知识库", description="")
    db.session.add_all([kb1, kb2])
    db.session.commit()
    state.kb1, state.kb2 = kb1, kb2
    state.doc1 = make_doc(state, kb1, "alpha.txt")
    state.doc2 = make_doc(state, kb1, "beta.md")
    state.doc3 = make_doc(state, kb2, "gamma.txt")

    index_doc(state.doc1, 2, "ALPHA")
    index_doc(state.doc2, 2, "BETA")
    snap = snapshot(evidence)
    expected = (f"{state.doc1.id}:v1", f"{state.doc2.id}:v1")
    evidence.check("initial", "two_active_v1", snap.version_keys == expected,
                   expected, snap.version_keys, "two docs, one complete v1 each")
    evidence.check("initial", "generation_is_one",
                   snap.generations == {state.doc1.id: 1, state.doc2.id: 1},
                   {state.doc1.id: 1, state.doc2.id: 1}, snap.generations)

    index_doc(state.doc3, 2, "GAMMA", fail_after=0)
    doc3 = fresh_doc(state.doc3.id)
    evidence.check("first_failure", "no_active_pointer",
                   doc3.active_version_id is None, None, doc3.active_version_id)
    evidence.check("first_failure", "status_failed",
                   doc3.status == Document.STATUS_FAILED,
                   Document.STATUS_FAILED, doc3.status)
    doc3_versions = versions(state.doc3.id)
    evidence.check("first_failure", "version_failed_and_no_chunks",
                   len(doc3_versions) == 1
                   and doc3_versions[0].status == DocumentVersion.STATUS_FAILED
                   and VectorStore.count_version(f"{state.doc3.id}:v1") == 0,
                   "1 failed version, 0 Chroma rows",
                   [(v.status, VectorStore.count_version(v.ver_key)) for v in doc3_versions])
    evidence.check("first_failure", "empty_effective_set_short_circuits",
                   IndexVersionService.capture_snapshot(kb2.id).empty
                   and VectorStore.search("QUERY", 2, kb_id=kb2.id) == []
                   and VectorStore.keyword_search("T04B_GAMMA", 2, kb_id=kb2.id) == [],
                   "empty snapshot and both paths return []",
                   "no ValueError from empty $in")

    # ---------------------------------------------------------------
    # 2. Partial rebuild failure: residue hidden, old v1 searchable.
    # ---------------------------------------------------------------
    doc1_before = fresh_doc(state.doc1.id)
    old_active = doc1_before.active_version_id
    index_doc(state.doc1, 2, "ALPHA", fail_after=1, suppress_abort=True)
    doc1_after = fresh_doc(state.doc1.id)
    partial_version = versions(state.doc1.id)[1]
    evidence.check("partial_rebuild", "old_active_unchanged",
                   doc1_after.active_version_id == old_active,
                   old_active, doc1_after.active_version_id)
    evidence.check("partial_rebuild", "residue_exists_but_not_effective",
                   VectorStore.count_version(partial_version.ver_key) == 1
                   and partial_version.ver_key not in snapshot(evidence).version_keys,
                   f"{partial_version.ver_key} has 1 residue row, absent from snapshot",
                   {"residue": VectorStore.count_version(partial_version.ver_key),
                    "keys": snapshot(evidence).version_keys})
    search_keys = snapshot(evidence).version_keys
    hits = VectorStore.search("T04B_ALPHA", 5, kb_id=kb1.id,
                              version_keys=search_keys)
    evidence.check("partial_rebuild", "vector_path_returns_only_old_version",
                   hits and all(d.metadata.get("ver_key") in search_keys for d, _ in hits),
                   "all hits in effective snapshot",
                   [d.metadata.get("ver_key") for d, _ in hits])
    keyword_hits = VectorStore.keyword_search("T04B_ALPHA", 5, kb_id=kb1.id,
                                              version_keys=search_keys)
    evidence.check("partial_rebuild", "keyword_path_returns_only_old_version",
                   keyword_hits and all(d.metadata.get("ver_key") in search_keys
                                        for d in keyword_hits),
                   "all hits in effective snapshot",
                   [d.metadata.get("ver_key") for d in keyword_hits])

    IndexVersionService.abort_version(state.doc1.id, partial_version.id,
                                      "probe cleanup")
    evidence.check("partial_rebuild", "maintenance_cleanup_by_ver_key",
                   VectorStore.count_version(partial_version.ver_key) == 0,
                   0, VectorStore.count_version(partial_version.ver_key))

    # ---------------------------------------------------------------
    # 3. Retry -> v3 active; stable IDs upsert; successful switch.
    # ---------------------------------------------------------------
    index_doc(state.doc1, 2, "ALPHA")
    doc1 = fresh_doc(state.doc1.id)
    doc1_versions = versions(state.doc1.id)
    evidence.check("retry_switch", "retry_publishes_v3",
                   doc1.active_version_id == doc1_versions[2].id
                   and doc1_versions[2].ver_key == f"{state.doc1.id}:v3",
                   f"{state.doc1.id}:v3 active",
                   [(v.version_no, v.status) for v in doc1_versions])
    evidence.check("retry_switch", "old_v1_retained_after_switch",
                   doc1_versions[0].status == DocumentVersion.STATUS_RETIRED
                   and VectorStore.count_version(f"{state.doc1.id}:v1") == 2,
                   "v1 retired with 2 rows retained",
                   (doc1_versions[0].status,
                    VectorStore.count_version(f"{state.doc1.id}:v1")))
    evidence.check("retry_switch", "snapshot_contains_only_current",
                   snapshot(evidence).version_keys ==
                   (f"{state.doc1.id}:v3", f"{state.doc2.id}:v1"),
                   (f"{state.doc1.id}:v3", f"{state.doc2.id}:v1"),
                   snapshot(evidence).version_keys)

    v3_key = f"{state.doc1.id}:v3"
    stats_before = VectorStore.inspect_version(v3_key)
    raw = VectorStore.get().get(where={"ver_key": v3_key},
                                include=["documents", "metadatas"])
    from langchain_core.documents import Document as LCDocument
    rewritten = [LCDocument(page_content=text, metadata=meta)
                 for text, meta in zip(raw["documents"], raw["metadatas"])]
    VectorStore.add_chunks(rewritten, ids=stats_before["ids"])
    stats_after = VectorStore.inspect_version(v3_key)
    evidence.check("retry_switch", "stable_id_upsert_no_duplicates",
                   stats_after["count"] == stats_before["count"] == 2
                   and set(stats_after["ids"]) == set(stats_before["ids"]),
                   "same 2 IDs after rewriting the same version",
                   {"before": stats_before["ids"], "after": stats_after["ids"]})

    # ---------------------------------------------------------------
    # 4. Candidate-stage filtering beats a more similar poison row.
    # ---------------------------------------------------------------
    poison_meta = {
        "kb_id": state.doc1.kb_id, "doc_id": state.doc1.id,
        "file_name": state.doc1.file_name, "version": 1,
        "ver_key": f"{state.doc1.id}:v1", "chunk_id": "poison-v1", "seq": 999,
    }
    VectorStore.get().add_texts(
        ["T04B_POISON v1"], metadatas=[poison_meta], ids=["poison-v1"])
    unfiltered = VectorStore.get().similarity_search_with_relevance_scores("QUERY", k=1)
    filtered = VectorStore.search("QUERY", k=5, kb_id=kb1.id,
                                  version_keys=snapshot(evidence).version_keys)
    filtered_keyword = VectorStore.keyword_search(
        "T04B_POISON", limit=5, kb_id=kb1.id,
        version_keys=snapshot(evidence).version_keys)
    evidence.check("candidate_filter", "unfiltered_top1_is_poison",
                   bool(unfiltered) and unfiltered[0][0].metadata.get("chunk_id") == "poison-v1",
                   "poison-v1", [d.metadata.get("chunk_id") for d, _ in unfiltered])
    evidence.check("candidate_filter", "vector_filter_excludes_poison",
                   filtered and all(d.metadata.get("chunk_id") != "poison-v1"
                                    for d, _ in filtered),
                   "no poison in filtered vector results",
                   [d.metadata.get("chunk_id") for d, _ in filtered])
    evidence.check("candidate_filter", "keyword_filter_excludes_poison",
                   filtered_keyword == [],
                   [], [d.metadata.get("chunk_id") for d in filtered_keyword])

    # ---------------------------------------------------------------
    # 5. Switch to v4, cleanup retired, delete doc2.
    # ---------------------------------------------------------------
    inflight = snapshot(evidence)
    index_doc(state.doc1, 2, "ALPHA")
    evidence.check("switch_cleanup", "switch_to_v4_hides_old",
                   snapshot(evidence).version_keys ==
                   (f"{state.doc1.id}:v4", f"{state.doc2.id}:v1"),
                   (f"{state.doc1.id}:v4", f"{state.doc2.id}:v1"),
                   snapshot(evidence).version_keys)
    old_hits = VectorStore.search("T04B_ALPHA", 5, kb_id=kb1.id,
                                  version_keys=inflight.version_keys)
    evidence.check("switch_cleanup", "in_flight_old_snapshot_still_readable",
                   old_hits and all(d.metadata.get("ver_key") in inflight.version_keys
                                    for d, _ in old_hits),
                   "old key snapshot still bounded by retained old chunks",
                   [d.metadata.get("ver_key") for d, _ in old_hits])
    cleaned = DocumentService.cleanup_retired_versions(state.doc1.id)
    evidence.check("switch_cleanup", "cleanup_retired_only",
                   cleaned == 2
                   and VectorStore.count_version(f"{state.doc1.id}:v1") == 0
                   and VectorStore.count_version(f"{state.doc1.id}:v3") == 0
                   and VectorStore.count_version(f"{state.doc1.id}:v4") == 2,
                   "2 retired versions cleaned; v4 keeps 2 rows",
                   {"cleaned": cleaned,
                    "v1": VectorStore.count_version(f"{state.doc1.id}:v1"),
                    "v3": VectorStore.count_version(f"{state.doc1.id}:v3"),
                    "v4": VectorStore.count_version(f"{state.doc1.id}:v4")})
    # Remove the still-failed v2 poison row explicitly; failed rows are not
    # retired and are cleaned by the failure path, not by retired cleanup.
    VectorStore.delete_by_version(state.doc1.id, 2)

    DocumentService.delete_document(fresh_doc(state.doc2.id))
    evidence.check("delete", "delete_removes_doc_versions_chunks",
                   fresh_doc(state.doc2.id) is None
                   and versions(state.doc2.id) == []
                   and VectorStore.count_version(f"{state.doc2.id}:v1") == 0,
                   "doc/versions/chunks gone",
                   {"doc": fresh_doc(state.doc2.id),
                    "versions": versions(state.doc2.id)})

    # ---------------------------------------------------------------
    # 6. Legacy migration, switch, rollback, cleanup and reindex.
    # ---------------------------------------------------------------
    state.doc4 = make_doc(state, kb1, "legacy.txt", chunk_count=2)
    VectorStore.get().add_texts(
        ["T04B_LEGACY 旧片段 0", "T04B_LEGACY 旧片段 1"],
        metadatas=[
            {"kb_id": kb1.id, "doc_id": state.doc4.id,
             "file_name": state.doc4.file_name},
            {"kb_id": kb1.id, "doc_id": state.doc4.id,
             "file_name": state.doc4.file_name},
        ],
        ids=["legacy-a", "legacy-b"],
    )
    dry = IndexMigrationService.migrate_document(state.doc4.id, dry_run=True)
    evidence.check("legacy", "dry_run_writes_nothing",
                   dry.status == "dry_run"
                   and fresh_doc(state.doc4.id).active_version_id is None
                   and any("ver_key" not in row
                           for row in VectorStore.list_doc_chunks(state.doc4.id)["metadatas"]),
                   "dry-run leaves active null and metadata unchanged", dry.to_dict())
    migrated = IndexMigrationService.migrate_document(state.doc4.id)
    legacy_meta = VectorStore.list_doc_chunks(state.doc4.id)["metadatas"]
    evidence.check("legacy", "migration_backfills_and_activates",
                   migrated.status == "migrated"
                   and fresh_doc(state.doc4.id).active_version_id is not None
                   and all(m.get("ver_key") == f"{state.doc4.id}:v1"
                           and m.get("chunk_id") in ("legacy-a", "legacy-b")
                           and isinstance(m.get("seq"), int)
                           for m in legacy_meta),
                   "v1 active; opaque IDs kept as chunk_id",
                   migrated.to_dict())
    again = IndexMigrationService.migrate_document(state.doc4.id)
    evidence.check("legacy", "migration_is_idempotent",
                   again.status == "already_migrated"
                   and len(versions(state.doc4.id)) == 1,
                   "already_migrated; one version", again.to_dict())

    index_doc(state.doc4, 2, "LEGACY")
    evidence.check("rollback", "switch_to_v2",
                   snapshot(evidence).version_keys[-1] == f"{state.doc4.id}:v2",
                   f"{state.doc4.id}:v2 active",
                   snapshot(evidence).version_keys)
    IndexMigrationService.rollback_document(state.doc4.id, 1)
    evidence.check("rollback", "rollback_to_retained_v1",
                   snapshot(evidence).version_keys[-1] == f"{state.doc4.id}:v1"
                   and VectorStore.count_version(f"{state.doc4.id}:v1") == 2,
                   f"{state.doc4.id}:v1 active with 2 rows",
                   snapshot(evidence).version_keys)
    generation_after_rollback = fresh_doc(state.doc4.id).index_generation
    evidence.check("rollback", "generation_increments",
                   generation_after_rollback >= 3,
                   ">=3", generation_after_rollback)

    DocumentService.cleanup_retired_versions(state.doc4.id)
    try:
        IndexMigrationService.rollback_document(state.doc4.id, 2)
        rollback_error = ""
    except Exception as exc:  # noqa: BLE001 expected limitation
        rollback_error = str(exc)
    evidence.check("rollback", "rollback_after_cleanup_requires_reindex",
                   ROLLBACK_REQUIRES_REINDEX in rollback_error,
                   ROLLBACK_REQUIRES_REINDEX, rollback_error)

    index_doc(state.doc4, 2, "LEGACY")
    evidence.observed(
        "rollback", "reindex_restores_searchable_version",
        "after clean+reindex, active version has complete chunks",
        {"keys": snapshot(evidence).version_keys,
         "active": fresh_doc(state.doc4.id).active_version_id},
        "reindex is the required recovery path after cleanup",
    )

    # ---------------------------------------------------------------
    # 7. Same snapshot for both paths and explicit empty short-circuit.
    # ---------------------------------------------------------------
    final_snap = snapshot(evidence)
    vector_hits = VectorStore.search("T04B_ALPHA", 5, kb_id=kb1.id,
                                     version_keys=final_snap.version_keys)
    keyword_hits = VectorStore.keyword_search("T04B_ALPHA", 5, kb_id=kb1.id,
                                              version_keys=final_snap.version_keys)
    evidence.check("snapshot", "both_paths_use_shared_keys",
                   all(d.metadata.get("ver_key") in final_snap.version_keys
                       for d, _ in vector_hits)
                   and all(d.metadata.get("ver_key") in final_snap.version_keys
                           for d in keyword_hits),
                   "all vector/keyword hits in one shared snapshot",
                   {"keys": final_snap.version_keys,
                    "vector": [d.metadata.get("ver_key") for d, _ in vector_hits],
                    "keyword": [d.metadata.get("ver_key") for d in keyword_hits]})
    evidence.check("snapshot", "explicit_empty_short_circuit",
                   VectorStore.search("QUERY", 2, kb_id=kb1.id, version_keys=()) == []
                   and VectorStore.keyword_search("T04B_ALPHA", 2, kb_id=kb1.id,
                                                  version_keys=()) == [],
                   "both paths return [] without Chroma ValueError",
                   "empty version_keys")

    # ---------------------------------------------------------------
    # 8. Final delete of the synthetic docs.
    # ---------------------------------------------------------------
    for doc in (state.doc1, state.doc3, state.doc4):
        current = fresh_doc(doc.id)
        if current is not None:
            DocumentService.delete_document(current)
    evidence.check("delete", "all_probe_docs_removed",
                   fresh_doc(state.doc1.id) is None
                   and fresh_doc(state.doc3.id) is None
                   and fresh_doc(state.doc4.id) is None,
                   "doc1/doc3/doc4 gone",
                   "cleanup complete")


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

    Config.UPLOAD_DIR = str(RUNTIME_DIR / "uploads")
    Config.IMAGE_DIR = str(RUNTIME_DIR / "uploads" / "images")
    document_service.BASE_DIR = str(RUNTIME_DIR)
    install_chroma(Config, RUNTIME_DIR)

    app = Flask(__name__)
    app.config.from_object(Config)
    db.init_app(app)
    evidence = Evidence()
    state = ProbeState(app=app)
    error_text = ""
    with app.app_context():
        db.create_all()
        try:
            run_scenario(Config, state, evidence)
        except Exception:  # noqa: BLE001 collect the failure into the report
            error_text = traceback.format_exc()
            evidence.add("probe", "unexpected_exception", "fail", "no exception",
                         error_text.splitlines()[-1] if error_text else "unknown",
                         "see report traceback")

    counts = evidence.summary()
    report = {
        "task": "T04b",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "environment": {
            "python": sys.version.split()[0],
            "mysql": mysql_version,
            "chromadb": _package_version("chromadb"),
            "langchain_chroma": _package_version("langchain-chroma"),
            "database": TEST_DB_NAME,
            "chroma_dir": str(RUNTIME_DIR / "chroma"),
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
    print(f"T04b: {counts['pass']} pass / {counts['fail']} fail / "
          f"{counts['observed']} observed; report={report_path}")
    return 0 if counts["fail"] == 0 else 1


def _package_version(name: str) -> str:
    import importlib.metadata as metadata

    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return "not installed"


if __name__ == "__main__":
    raise SystemExit(main())
