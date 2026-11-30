"""T04b offline checks: version lifecycle, candidate filters, migration and rollback.

The tests use an in-memory SQLite database and an in-memory fake vector store.
They do not connect to MySQL, Chroma, Ollama or the real uploads/chroma_db.

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t04b_versioning -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from flask import Flask
from langchain_core.documents import Document as LCDocument

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import Document, DocumentVersion, KnowledgeBase  # noqa: E402
from services.agent_service import AgentService  # noqa: E402
from services.document_service import DocumentService  # noqa: E402
from services.image_service import ImageService  # noqa: E402
from services.index_migration_service import IndexMigrationService  # noqa: E402
from services.index_version_service import (  # noqa: E402
    ROLLBACK_REQUIRES_REINDEX,
    IndexVersionService,
    VersionConflictError,
    VersionSnapshot,
)
from services.vector_store import VectorStore  # noqa: E402


class FakeVectorStore:
    """In-memory Chroma substitute with failure injection for lifecycle tests."""

    chunks: dict[str, dict] = {}
    fail_after: int | None = None
    fail_delete: bool = False
    add_calls: list[dict] = []

    @classmethod
    def reset(cls) -> None:
        cls.chunks = {}
        cls.fail_after = None
        cls.fail_delete = False
        cls.add_calls = []

    @classmethod
    def put_legacy(cls, chunk_id: str, metadata: dict, content: str = "") -> None:
        cls.chunks[chunk_id] = {
            "id": chunk_id,
            "metadata": dict(metadata),
            "content": content or chunk_id,
        }

    @classmethod
    def add_chunks(cls, chunks, on_progress=None, ids=None):
        cls.add_calls.append({"count": len(chunks), "ids": list(ids or [])})
        limit = len(chunks) if cls.fail_after is None else min(len(chunks), cls.fail_after)
        for index in range(limit):
            chunk_id = ids[index] if ids is not None else f"auto-{len(cls.chunks)}"
            cls.chunks[chunk_id] = {
                "id": chunk_id,
                "metadata": dict(chunks[index].metadata),
                "content": chunks[index].page_content,
            }
        if on_progress:
            on_progress(limit, len(chunks))
        if cls.fail_after is not None and limit < len(chunks):
            raise RuntimeError("synthetic partial Chroma write")
        return len(chunks)

    @classmethod
    def inspect_version(cls, ver_key: str) -> dict:
        rows = [(cid, row) for cid, row in cls.chunks.items()
                if row["metadata"].get("ver_key") == ver_key]
        return {
            "ids": [cid for cid, _ in rows],
            "metadatas": [dict(row["metadata"]) for _, row in rows],
            "count": len(rows),
        }

    @classmethod
    def count_version(cls, ver_key: str) -> int:
        return cls.inspect_version(ver_key)["count"]

    @classmethod
    def delete_by_version(cls, doc_id: int, version_no: int) -> None:
        if cls.fail_delete:
            raise RuntimeError("synthetic Chroma delete failure")
        ver_key = IndexVersionService.ver_key(doc_id, version_no)
        for cid in [cid for cid, row in cls.chunks.items()
                    if row["metadata"].get("doc_id") == doc_id
                    and row["metadata"].get("ver_key") == ver_key]:
            del cls.chunks[cid]

    @classmethod
    def delete_by_doc(cls, doc_id: int) -> None:
        for cid in [cid for cid, row in cls.chunks.items()
                    if row["metadata"].get("doc_id") == doc_id]:
            del cls.chunks[cid]

    @classmethod
    def list_doc_chunks(cls, doc_id: int) -> dict:
        rows = [(cid, row) for cid, row in cls.chunks.items()
                if row["metadata"].get("doc_id") == doc_id]
        return {
            "ids": [cid for cid, _ in rows],
            "metadatas": [dict(row["metadata"]) for _, row in rows],
            "documents": [row["content"] for _, row in rows],
        }

    @classmethod
    def update_metadata(cls, ids, metadatas) -> None:
        for chunk_id, metadata in zip(ids, metadatas):
            if chunk_id not in cls.chunks:
                raise AssertionError(f"update_metadata for unknown id {chunk_id}")
            cls.chunks[chunk_id]["metadata"] = dict(metadata)


class T04bBase(unittest.TestCase):
    def setUp(self) -> None:
        FakeVectorStore.reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.uploads = self.root / "uploads"
        self.uploads.mkdir()

        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()

        self.kb = KnowledgeBase(name="T04b 合成知识库", description="")
        db.session.add(self.kb)
        db.session.commit()

        for target in (
            "services.document_service.VectorStore",
            "services.vector_store.VectorStore",
            "services.index_migration_service.VectorStore",
        ):
            patcher = patch(target, FakeVectorStore)
            patcher.start()
            self.addCleanup(patcher.stop)
        base_patch = patch("services.document_service.BASE_DIR", str(self.root))
        base_patch.start()
        self.addCleanup(base_patch.stop)
        upload_patch = patch.object(Config, "UPLOAD_DIR", str(self.uploads))
        upload_patch.start()
        self.addCleanup(upload_patch.stop)
        image_patch = patch.object(Config, "IMAGE_DIR", str(self.uploads / "images"))
        image_patch.start()
        self.addCleanup(image_patch.stop)
        enabled_patch = patch.object(ImageService, "enabled", return_value=False)
        enabled_patch.start()
        self.addCleanup(enabled_patch.stop)

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make_doc(self, name: str = "synthetic.txt") -> Document:
        path = self.uploads / name
        path.write_text("T04b synthetic document", encoding="utf-8")
        doc = Document(
            kb_id=self.kb.id,
            file_name=name,
            file_path=f"uploads/{name}",
            file_type="txt",
            file_size=path.stat().st_size,
            status=Document.STATUS_PENDING,
        )
        db.session.add(doc)
        db.session.commit()
        return doc

    @staticmethod
    def make_chunks(count: int, prefix: str = "片段") -> list[LCDocument]:
        return [
            LCDocument(page_content=f"{prefix} {i}", metadata={"section": "测试"})
            for i in range(count)
        ]

    def index(self, doc: Document, count: int = 2) -> Document:
        chunks = self.make_chunks(count)
        with patch("services.document_service.split_markdown", return_value=chunks):
            return DocumentService.index_document(doc)

    def fresh_doc(self, doc_id: int) -> Document:
        db.session.expire_all()
        doc = db.session.get(Document, doc_id)
        assert doc is not None
        return doc

    def versions(self, doc_id: int) -> list[DocumentVersion]:
        db.session.expire_all()
        return (DocumentVersion.query.filter_by(doc_id=doc_id)
                .order_by(DocumentVersion.version_no).all())

    def snapshot_keys(self, kb_id: int | None = None) -> tuple[str, ...]:
        db.session.expire_all()
        return IndexVersionService.capture_snapshot(kb_id).version_keys


class T04bStableIdTests(unittest.TestCase):
    def test_stable_id_uses_doc_version_and_sequence(self) -> None:
        self.assertEqual(IndexVersionService.ver_key(7, 3), "7:v3")
        self.assertEqual(IndexVersionService.stable_chunk_id(7, 3, 0), "7:v3:c0")
        self.assertEqual(IndexVersionService.stable_chunk_id(7, 3, 11), "7:v3:c11")
        # Same inputs are deterministic; a retry writes the same Chroma row.
        self.assertEqual(
            IndexVersionService.stable_chunk_id(7, 3, 11),
            IndexVersionService.stable_chunk_id(7, 3, 11),
        )


class T04bIndexLifecycleTests(T04bBase):
    def test_first_index_failure_exposes_nothing(self) -> None:
        doc = self.make_doc()
        FakeVectorStore.fail_after = 0
        result = self.index(doc, count=2)

        self.assertEqual(result.status, Document.STATUS_FAILED)
        self.assertIsNone(result.active_version_id)
        versions = self.versions(doc.id)
        self.assertEqual([v.status for v in versions], [DocumentVersion.STATUS_FAILED])
        self.assertEqual(FakeVectorStore.chunks, {})
        self.assertEqual(self.snapshot_keys(), ())
        # Empty effective set returns [] without calling Chroma (empty $in would raise).
        with patch.object(VectorStore, "get") as get:
            self.assertEqual(VectorStore.search("q", 2, version_keys=()), [])
            self.assertEqual(VectorStore.keyword_search("q", 2, version_keys=()), [])
        get.assert_not_called()

    def test_rebuild_partial_failure_keeps_old_version_searchable(self) -> None:
        doc = self.make_doc()
        self.index(doc, count=3)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v1",))

        FakeVectorStore.fail_after = 1
        result = self.index(doc, count=3)
        self.assertEqual(result.status, Document.STATUS_FAILED)
        self.assertEqual(result.active_version_id, self.versions(doc.id)[0].id)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v1",))
        # The v2 residue must not appear in the effective key set.
        self.assertNotIn(f"{doc.id}:v2", self.snapshot_keys())
        # The old v1 rows are still present.
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v1"), 3)
        self.assertFalse(any(row["metadata"].get("ver_key") == f"{doc.id}:v2"
                             for row in FakeVectorStore.chunks.values()))

    def test_partial_failure_cleanup_failure_hides_residue(self) -> None:
        doc = self.make_doc()
        self.index(doc, count=2)
        FakeVectorStore.fail_after = 1
        FakeVectorStore.fail_delete = True
        result = self.index(doc, count=2)

        self.assertEqual(result.status, Document.STATUS_FAILED)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v1",))
        # The failed v2 residue remains in Chroma, but effective filtering excludes it.
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v2"), 1)
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v1"), 2)
        FakeVectorStore.fail_delete = False
        IndexVersionService.abort_version(
            doc.id, self.versions(doc.id)[1].id, "maintenance retry")
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v2"), 0)

    def test_retry_after_failure_publishes_new_version_without_duplicates(self) -> None:
        doc = self.make_doc()
        FakeVectorStore.fail_after = 0
        self.index(doc, count=2)
        FakeVectorStore.fail_after = None
        result = self.index(doc, count=2)

        self.assertEqual(result.status, Document.STATUS_DONE)
        versions = self.versions(doc.id)
        self.assertEqual([v.status for v in versions],
                         [DocumentVersion.STATUS_FAILED, DocumentVersion.STATUS_READY])
        self.assertEqual(result.active_version_id, versions[-1].id)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v2",))
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v2"), 2)
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v1"), 0)

    def test_successful_switch_keeps_old_version_but_filters_it(self) -> None:
        doc = self.make_doc()
        self.index(doc, count=2)
        first_version_id = self.fresh_doc(doc.id).active_version_id
        result = self.index(doc, count=3)

        self.assertEqual(result.status, Document.STATUS_DONE)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v2",))
        versions = self.versions(doc.id)
        self.assertEqual(versions[0].id, first_version_id)
        self.assertEqual(versions[0].status, DocumentVersion.STATUS_RETIRED)
        self.assertEqual(versions[1].status, DocumentVersion.STATUS_READY)
        # Old chunks remain for in-flight readers and rollback.
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v1"), 2)
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v2"), 3)

    def test_startup_recovery_cleans_non_active_candidate(self) -> None:
        doc = self.make_doc()
        self.index(doc, count=2)
        FakeVectorStore.fail_after = 1
        # Simulate a crash before the failure handler can clean; the candidate
        # stays writing and is not active.
        with patch.object(IndexVersionService, "abort_version", return_value=None):
            self.index(doc, count=2)
        candidate = self.versions(doc.id)[1]
        self.assertEqual(candidate.status, DocumentVersion.STATUS_WRITING)
        self.assertEqual(FakeVectorStore.count_version(candidate.ver_key), 1)

        cleaned = IndexVersionService.recover_incomplete_versions()
        self.assertEqual(cleaned, 1)
        self.assertEqual(FakeVectorStore.count_version(candidate.ver_key), 0)
        self.assertEqual(self.versions(doc.id)[1].status, DocumentVersion.STATUS_FAILED)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v1",))

    def test_cleanup_removes_retired_only_and_rollback_requires_reindex(self) -> None:
        doc = self.make_doc()
        self.index(doc, count=2)
        self.index(doc, count=2)
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v1"), 2)

        self.assertEqual(DocumentService.cleanup_retired_versions(doc.id), 1)
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v1"), 0)
        self.assertEqual(FakeVectorStore.count_version(f"{doc.id}:v2"), 2)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v2",))
        with self.assertRaisesRegex(Exception, ROLLBACK_REQUIRES_REINDEX):
            IndexMigrationService.rollback_document(doc.id, 1)

    def test_stale_generation_cannot_publish(self) -> None:
        doc = self.make_doc()
        self.index(doc, count=2)
        current = self.fresh_doc(doc.id)
        expected_generation = current.index_generation
        version = IndexVersionService.begin_version(current, 2)
        chunks = self.make_chunks(2, "stale")
        ids = DocumentService._prepare_version_chunks(current, version.version_no, chunks)
        FakeVectorStore.add_chunks(chunks, ids=ids)
        stats = FakeVectorStore.inspect_version(version.ver_key)
        DocumentService._validate_written_version(version, stats, ids)
        version.chunk_count = stats["count"]
        IndexVersionService.mark_ready(version)

        # Another executor completes a switch after this worker captured generation.
        current = self.fresh_doc(doc.id)
        current.index_generation += 1
        db.session.commit()

        with self.assertRaises(VersionConflictError):
            IndexVersionService.activate_version(current, version, expected_generation)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v1",))
        IndexVersionService.abort_version(doc.id, version.id, "stale generation")
        self.assertEqual(self.versions(doc.id)[1].status, DocumentVersion.STATUS_FAILED)

    def test_delete_document_removes_all_versions_and_chunks(self) -> None:
        doc = self.make_doc()
        self.index(doc, count=2)
        self.index(doc, count=2)
        self.assertEqual(len(self.versions(doc.id)), 2)

        DocumentService.delete_document(self.fresh_doc(doc.id))
        self.assertIsNone(db.session.get(Document, doc.id))
        self.assertEqual(self.versions(doc.id), [])
        self.assertEqual(FakeVectorStore.chunks, {})


class T04bCandidateFilterTests(T04bBase):
    def test_vector_and_keyword_filters_use_the_same_version_keys(self) -> None:
        store = MagicMock()
        store.similarity_search_with_relevance_scores.return_value = []
        store.get.return_value = {"documents": [], "metadatas": [], "ids": []}
        with patch.object(VectorStore, "get", return_value=store):
            VectorStore.search("q", 2, kb_id=3, version_keys=("1:v2", "2:v1"))
            vector_filter = store.similarity_search_with_relevance_scores.call_args.kwargs["filter"]
            VectorStore.keyword_search("q", 2, kb_id=3, version_keys=("1:v2", "2:v1"))
            keyword_filter = store.get.call_args.kwargs["where"]

        expected = {"$and": [{"kb_id": 3},
                             {"ver_key": {"$in": ["1:v2", "2:v1"]}}]}
        self.assertEqual(vector_filter, expected)
        self.assertEqual(keyword_filter, expected)

    def test_empty_version_keys_short_circuit_both_paths(self) -> None:
        with patch.object(VectorStore, "get") as get:
            self.assertEqual(VectorStore.search("q", 2, kb_id=1, version_keys=()), [])
            self.assertEqual(VectorStore.keyword_search("q", 2, kb_id=1, version_keys=()), [])
        get.assert_not_called()

    def test_agent_retrieval_passes_one_snapshot_to_both_paths(self) -> None:
        snapshot = VersionSnapshot(version_keys=("1:v1",), generations={1: 4},
                                   active_versions={1: 1})
        with patch.object(IndexVersionService, "capture_snapshot", return_value=snapshot), \
                patch.object(IndexVersionService, "snapshot_is_stale", return_value=False), \
                patch("services.agent_service.RerankService.enabled", return_value=True), \
                patch("services.agent_service.RerankService.rerank", return_value=[]), \
                patch("services.agent_service.VectorStore.search", return_value=[]) as vector, \
                patch("services.agent_service.VectorStore.keyword_search", return_value=[]) as keyword:
            result = AgentService._retrieve("ABC-1 是什么", None, [])

        self.assertEqual(result, "")
        vector.assert_called_once()
        keyword.assert_called_once()
        self.assertEqual(vector.call_args.kwargs["version_keys"], ("1:v1",))
        self.assertEqual(keyword.call_args.kwargs["version_keys"], ("1:v1",))

    def test_snapshot_recheck_sees_committed_generation(self) -> None:
        doc = self.make_doc()
        self.index(doc, count=2)
        snap = IndexVersionService.capture_snapshot()
        self.assertFalse(IndexVersionService.snapshot_is_stale(snap))

        current = self.fresh_doc(doc.id)
        current.index_generation += 1
        db.session.commit()
        self.assertTrue(IndexVersionService.snapshot_is_stale(snap))

    def test_agent_retrieval_retries_once_after_generation_change(self) -> None:
        first = VersionSnapshot(version_keys=("1:v1",), generations={1: 1},
                                active_versions={1: 1})
        second = VersionSnapshot(version_keys=("1:v2",), generations={1: 2},
                                 active_versions={1: 2})
        with patch.object(IndexVersionService, "capture_snapshot",
                          side_effect=[first, second]) as capture, \
                patch.object(IndexVersionService, "snapshot_is_stale", return_value=True), \
                patch("services.agent_service.RerankService.enabled", return_value=False), \
                patch("services.agent_service.VectorStore.search", return_value=[]) as vector:
            result = AgentService._retrieve("问题", None, [])

        self.assertEqual(result, "")
        self.assertEqual(capture.call_count, 2)
        self.assertEqual([call.kwargs["version_keys"] for call in vector.call_args_list],
                         [("1:v1",), ("1:v2",)])


class T04bMigrationAndRollbackTests(T04bBase):
    def _make_legacy_doc(self) -> Document:
        doc = self.make_doc("legacy.txt")
        doc.chunk_count = 2
        db.session.commit()
        FakeVectorStore.put_legacy("legacy-a", {
            "kb_id": doc.kb_id, "doc_id": doc.id, "file_name": doc.file_name,
            "seq": 99,  # 旧数据里的非法序号必须在迁移时重新分配
        }, "旧片段 A")
        FakeVectorStore.put_legacy("legacy-b", {
            "kb_id": doc.kb_id, "doc_id": doc.id, "file_name": doc.file_name,
        }, "旧片段 B")
        return doc

    def test_legacy_migration_backfills_metadata_and_is_idempotent(self) -> None:
        doc = self._make_legacy_doc()
        dry = IndexMigrationService.migrate_document(doc.id, dry_run=True)
        self.assertEqual(dry.status, "dry_run")
        self.assertIsNone(self.fresh_doc(doc.id).active_version_id)
        self.assertFalse(any("ver_key" in row["metadata"]
                             for row in FakeVectorStore.chunks.values()))

        result = IndexMigrationService.migrate_document(doc.id)
        self.assertEqual(result.status, "migrated")
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v1",))
        metas = [row["metadata"] for row in FakeVectorStore.chunks.values()]
        self.assertTrue(all(m["ver_key"] == f"{doc.id}:v1" for m in metas))
        self.assertTrue(all(m["chunk_id"] in ("legacy-a", "legacy-b") for m in metas))
        self.assertEqual(sorted(m["seq"] for m in metas), [0, 1])

        again = IndexMigrationService.migrate_document(doc.id)
        self.assertEqual(again.status, "already_migrated")
        self.assertEqual(len(self.versions(doc.id)), 1)

    def test_rollback_to_retained_old_version_and_after_cleanup(self) -> None:
        doc = self._make_legacy_doc()
        IndexMigrationService.migrate_document(doc.id)
        self.index(doc, count=2)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v2",))

        IndexMigrationService.rollback_document(doc.id, 1)
        self.assertEqual(self.snapshot_keys(), (f"{doc.id}:v1",))
        versions = self.versions(doc.id)
        self.assertEqual(versions[0].status, DocumentVersion.STATUS_READY)
        self.assertEqual(versions[1].status, DocumentVersion.STATUS_RETIRED)

        DocumentService.cleanup_retired_versions(doc.id)
        with self.assertRaisesRegex(Exception, ROLLBACK_REQUIRES_REINDEX):
            IndexMigrationService.rollback_document(doc.id, 2)


class T04bMiddlewareAndMigrationFileTests(unittest.TestCase):
    def test_migration_sql_contains_required_columns_and_table(self) -> None:
        sql = (SERVER_DIR / "sql" / "migrations"
               / "20261128_t04b_index_versions_up.sql").read_text(encoding="utf-8")
        for token in ("active_version_id", "index_generation",
                      "CREATE TABLE t_document_version", "ver_key",
                      "uk_doc_version"):
            self.assertIn(token, sql)

    def test_migration_script_defaults_to_dry_run_and_has_guards(self) -> None:
        script = (SERVER_DIR / "scripts"
                  / "migrate_t04b_legacy_index.py").read_text(encoding="utf-8")
        for token in ("--apply", "--backup-confirmed", "--confirm-db",
                      "--allow-production", "dry_run=not args.apply"):
            self.assertIn(token, script)


if __name__ == "__main__":
    unittest.main(verbosity=2)
