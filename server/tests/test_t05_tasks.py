"""T05 offline checks: persistent index tasks, lease/generation and retry.

The tests use an in-memory SQLite database and an in-memory fake Chroma. They do
not connect to MySQL, Chroma, Ollama, the real ``server/uploads`` or
``server/chroma_db``.

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t05_tasks -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from langchain_core.documents import Document as LCDocument
from sqlalchemy.exc import IntegrityError

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.document import document_bp  # noqa: E402
from api.index_task import index_task_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import Document, DocumentVersion, IndexTask, KnowledgeBase, User  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.document_service import DocumentService  # noqa: E402
from services.image_service import ImageService  # noqa: E402
from services.index_task import IndexTaskService, TaskExecution  # noqa: E402
from services.index_version_service import IndexVersionService  # noqa: E402
from services.task_errors import QueueFullError, TaskOwnershipLost  # noqa: E402


class FakeVectorStore:
    """In-memory Chroma substitute with stable IDs and failure injection."""

    chunks: dict[str, dict] = {}

    @classmethod
    def reset(cls) -> None:
        cls.chunks = {}

    @classmethod
    def add_chunks(cls, chunks, on_progress=None, ids=None):
        for index, chunk in enumerate(chunks):
            chunk_id = ids[index] if ids is not None else f"auto-{len(cls.chunks)}"
            cls.chunks[chunk_id] = {
                "id": chunk_id,
                "metadata": dict(chunk.metadata),
                "content": chunk.page_content,
            }
        if on_progress:
            on_progress(len(chunks), len(chunks))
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


class T05Base(unittest.TestCase):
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
            JWT_SECRET="t05-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.app.register_blueprint(index_task_bp, url_prefix="/api/index-tasks")
        self.app.register_blueprint(document_bp, url_prefix="/api/documents")

        self.kb = KnowledgeBase(name="T05 合成知识库", description="")
        self.admin = User(username="t05_admin", password=AuthService.md5("x"),
                          nickname="T05", role="admin", status=1)
        db.session.add_all([self.kb, self.admin])
        db.session.commit()
        self.token = AuthService.create_token(self.admin)
        self.headers = {"Authorization": f"Bearer {self.token}"}
        self.client = self.app.test_client()

        for target in (
            "services.document_service.VectorStore",
            "services.vector_store.VectorStore",
        ):
            patcher = patch(target, FakeVectorStore)
            patcher.start()
            self.addCleanup(patcher.stop)
        base_patch = patch("services.document_service.BASE_DIR", str(self.root))
        base_patch.start()
        self.addCleanup(base_patch.stop)
        for attr, value in (
            ("UPLOAD_DIR", str(self.uploads)),
            ("IMAGE_DIR", str(self.uploads / "images")),
            ("INDEX_TASK_QUEUE_CAPACITY", 10),
            ("INDEX_TASK_MAX_ATTEMPTS", 3),
            ("INDEX_TASK_LEASE_SECONDS", 30),
            ("INDEX_TASK_HEARTBEAT_SECONDS", 5),
            ("INDEX_TASK_POLL_SECONDS", 0.1),
        ):
            patcher = patch.object(Config, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        enabled_patch = patch.object(ImageService, "enabled", return_value=False)
        enabled_patch.start()
        self.addCleanup(enabled_patch.stop)

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make_doc(self, name: str = "synthetic.txt") -> Document:
        path = self.uploads / name
        path.write_text("T05 synthetic document", encoding="utf-8")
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
        return [LCDocument(page_content=f"{prefix} {i}", metadata={"section": "测试"})
                for i in range(count)]

    def fresh(self, model, row_id):
        db.session.expire_all()
        return db.session.get(model, row_id)

    def run_index(self, doc: Document, execution=None, *, count: int = 2,
                  fail: bool = False):
        chunks = self.make_chunks(count)
        with patch("services.document_service.split_markdown", return_value=chunks):
            if fail:
                with patch("services.document_service.VectorStore.add_chunks",
                           side_effect=RuntimeError("synthetic write failure")):
                    return DocumentService.index_document(doc, execution=execution)
            return DocumentService.index_document(doc, execution=execution)

    def make_ready_version(self, doc: Document, count: int = 2):
        """Create a complete, non-active candidate version like an old executor would."""
        version = IndexVersionService.begin_version(doc, count)
        chunks = self.make_chunks(count, "candidate")
        ids = DocumentService._prepare_version_chunks(doc, version.version_no, chunks)
        FakeVectorStore.add_chunks(chunks, ids=ids)
        stats = FakeVectorStore.inspect_version(version.ver_key)
        DocumentService._validate_written_version(version, stats, ids)
        version.chunk_count = stats["count"]
        IndexVersionService.mark_ready(version)
        return version


class T05EnqueueTests(T05Base):
    def test_enqueue_is_atomic_same_doc_idempotent_and_unique(self) -> None:
        doc = self.make_doc()
        task1, created1 = IndexTaskService.enqueue(doc)
        task2, created2 = IndexTaskService.enqueue(doc)

        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(task1.id, task2.id)
        self.assertEqual(IndexTask.query.count(), 1)
        self.assertEqual(task1.active_slot, 1)
        self.assertEqual(self.fresh(Document, doc.id).status, Document.STATUS_PENDING)
        self.assertEqual(self.fresh(Document, doc.id).progress, "排队中")

        # The database-level unique key must reject a second active task even if
        # application-level checks are bypassed.
        duplicate = IndexTask(doc_id=doc.id, kb_id=doc.kb_id,
                              status=IndexTask.STATUS_QUEUED, active_slot=1,
                              attempts=0, max_attempts=3, generation=0,
                              worker_id="", progress="", error_msg="")
        db.session.add(duplicate)
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()
        self.assertEqual(IndexTask.query.count(), 1)

    def test_queue_capacity_rejects_another_document(self) -> None:
        doc1 = self.make_doc("one.txt")
        doc2 = self.make_doc("two.txt")
        with patch.object(Config, "INDEX_TASK_QUEUE_CAPACITY", 1):
            IndexTaskService.enqueue(doc1)
            with self.assertRaises(QueueFullError):
                IndexTaskService.enqueue(doc2)
        self.assertEqual(IndexTask.query.count(), 1)

    def test_claim_records_generation_lease_and_processing_status(self) -> None:
        doc = self.make_doc()
        IndexTaskService.enqueue(doc)
        task = IndexTaskService.claim_next("worker-a", lease_seconds=30)

        self.assertIsNotNone(task)
        self.assertEqual(task.status, IndexTask.STATUS_RUNNING)
        self.assertEqual(task.generation, 1)
        self.assertEqual(task.attempts, 1)
        self.assertEqual(task.worker_id, "worker-a")
        self.assertIsNotNone(task.lease_expires_at)
        self.assertGreater(task.lease_expires_at, datetime.now())
        self.assertEqual(self.fresh(Document, doc.id).status, Document.STATUS_PROCESSING)
        self.assertEqual(self.fresh(Document, doc.id).progress, "已领取任务")
        # No queued work remains; a second worker cannot claim the same doc.
        self.assertIsNone(IndexTaskService.claim_next("worker-b", lease_seconds=30))

    def test_manual_retry_creates_new_task_after_failure(self) -> None:
        doc = self.make_doc()
        task, _ = IndexTaskService.enqueue(doc, max_attempts=1)
        task = IndexTaskService.claim_next("worker", lease_seconds=30)
        execution = TaskExecution(self.app, task)
        result = self.run_index(doc, execution=execution, fail=True)
        self.assertIn("synthetic write failure", result.error_msg)
        self.assertEqual(execution.mark_failed_or_retry(result.error_msg), "failed")
        failed = self.fresh(IndexTask, task.id)
        self.assertEqual(failed.status, IndexTask.STATUS_FAILED)
        self.assertIsNone(failed.active_slot)
        self.assertIn("最大尝试次数", failed.error_msg)

        retried = IndexTaskService.retry(task.id)
        self.assertNotEqual(retried.id, task.id)
        self.assertEqual(retried.status, IndexTask.STATUS_QUEUED)
        self.assertEqual(retried.attempts, 0)
        self.assertEqual(self.fresh(Document, doc.id).status, Document.STATUS_PENDING)
        self.assertEqual(self.fresh(IndexTask, task.id).status, IndexTask.STATUS_FAILED)


class T05LeaseAndPublishTests(T05Base):
    def test_expired_takeover_blocks_old_generation_progress_and_publish(self) -> None:
        doc = self.make_doc()
        IndexTaskService.enqueue(doc)
        old_task = IndexTaskService.claim_next("old-worker", lease_seconds=1)
        old_task_id = old_task.id
        old_generation = old_task.generation
        old_attempts = old_task.attempts
        old_worker = old_task.worker_id
        old_execution = TaskExecution(self.app, old_task,
                                      lease_seconds=1, heartbeat_seconds=0.2)

        # Old executor completed a candidate version before losing its lease.
        old_version = self.make_ready_version(doc)
        active_before = self.fresh(Document, doc.id).active_version_id
        self.assertIsNone(active_before)

        # Force the lease into the past, then let a new generation claim the task.
        db_session_task = self.fresh(IndexTask, old_task_id)
        db_session_task.lease_expires_at = datetime.now() - timedelta(seconds=1)
        db.session.commit()
        new_task = IndexTaskService.claim_next("new-worker", lease_seconds=30)
        self.assertIsNotNone(new_task)
        self.assertEqual(new_task.generation, old_generation + 1)
        self.assertEqual(new_task.attempts, old_attempts + 1)

        with self.assertRaises(TaskOwnershipLost):
            old_execution.check()
        with self.assertRaises(TaskOwnershipLost):
            old_execution.set_progress("旧执行器不得更新进度")
        self.assertFalse(IndexTaskService.heartbeat(
            old_task_id, old_generation, old_worker, lease_seconds=30))

        expected_generation = self.fresh(Document, doc.id).index_generation
        with self.assertRaises(TaskOwnershipLost):
            IndexVersionService.activate_version(
                self.fresh(Document, doc.id), old_version, expected_generation,
                publish_guard=old_execution.verify_publication)
        self.assertIsNone(self.fresh(Document, doc.id).active_version_id)
        self.assertEqual(old_execution.mark_failed_or_retry("旧代次失败"), "lost")
        self.assertEqual(self.fresh(IndexTask, new_task.id).status, IndexTask.STATUS_RUNNING)

        # The new generation can still publish a complete version and become active.
        new_execution = TaskExecution(self.app, new_task, lease_seconds=30)
        new_version = self.make_ready_version(doc)
        self.assertTrue(IndexVersionService.activate_version(
            self.fresh(Document, doc.id), new_version, expected_generation,
            publish_guard=new_execution.verify_publication))
        active = self.fresh(Document, doc.id).active_version_id
        self.assertEqual(active, new_version.id)
        self.assertNotEqual(active, old_version.id)
        self.assertTrue(new_execution.mark_succeeded())
        self.assertEqual(self.fresh(IndexTask, new_task.id).status,
                         IndexTask.STATUS_SUCCEEDED)
        self.assertIsNone(self.fresh(IndexTask, new_task.id).active_slot)

    def test_lost_execution_cannot_write_chroma_or_document_status(self) -> None:
        doc = self.make_doc()
        IndexTaskService.enqueue(doc)
        old_task = IndexTaskService.claim_next("old", lease_seconds=1)
        old_execution = TaskExecution(self.app, old_task, lease_seconds=1)
        old_task.lease_expires_at = datetime.now() - timedelta(seconds=1)
        db.session.commit()
        IndexTaskService.claim_next("new", lease_seconds=30)

        with patch("services.document_service.split_markdown",
                   return_value=self.make_chunks(2)), \
                patch("services.document_service.VectorStore.add_chunks") as add_chunks:
            with self.assertRaises(TaskOwnershipLost):
                DocumentService.index_document(
                    self.fresh(Document, doc.id), execution=old_execution)
            add_chunks.assert_not_called()
        # The old executor must not overwrite the new owner's processing status.
        self.assertEqual(self.fresh(Document, doc.id).status,
                         Document.STATUS_PROCESSING)

    def test_publish_guard_rolls_back_document_fields_when_lost(self) -> None:
        doc = self.make_doc()
        IndexTaskService.enqueue(doc)
        old_task = IndexTaskService.claim_next("old", lease_seconds=1)
        old_execution = TaskExecution(self.app, old_task, lease_seconds=1)
        version = self.make_ready_version(doc)
        old_task.lease_expires_at = datetime.now() - timedelta(seconds=1)
        db.session.commit()
        IndexTaskService.claim_next("new", lease_seconds=30)

        document = self.fresh(Document, doc.id)
        document.status = Document.STATUS_DONE
        document.chunk_count = 2
        with self.assertRaises(TaskOwnershipLost):
            IndexVersionService.activate_version(
                document, version, document.index_generation,
                publish_guard=old_execution.verify_publication)
        after = self.fresh(Document, doc.id)
        self.assertEqual(after.status, Document.STATUS_PROCESSING)
        self.assertEqual(after.chunk_count, 0)
        self.assertIsNone(after.active_version_id)


class T05RetryTests(T05Base):
    def test_failure_retries_until_limit_then_manual_retry(self) -> None:
        doc = self.make_doc()
        task, _ = IndexTaskService.enqueue(doc, max_attempts=2)

        first = IndexTaskService.claim_next("w1", lease_seconds=30)
        first_exec = TaskExecution(self.app, first)
        result = self.run_index(doc, execution=first_exec, fail=True)
        self.assertIn("synthetic write failure", result.error_msg)
        self.assertEqual(first_exec.mark_failed_or_retry(result.error_msg), "retried")
        queued = self.fresh(IndexTask, task.id)
        self.assertEqual(queued.status, IndexTask.STATUS_QUEUED)
        self.assertEqual(queued.attempts, 1)
        self.assertEqual(queued.active_slot, 1)
        self.assertIn("等待自动重试", self.fresh(Document, doc.id).progress)

        second = IndexTaskService.claim_next("w2", lease_seconds=30)
        self.assertEqual(second.attempts, 2)
        self.assertEqual(second.generation, 2)
        second_exec = TaskExecution(self.app, second)
        result = self.run_index(doc, execution=second_exec, fail=True)
        self.assertEqual(second_exec.mark_failed_or_retry(result.error_msg), "failed")
        failed = self.fresh(IndexTask, task.id)
        self.assertEqual(failed.status, IndexTask.STATUS_FAILED)
        self.assertIsNone(failed.active_slot)
        self.assertIn("最大尝试次数", failed.error_msg)
        self.assertEqual(self.fresh(Document, doc.id).status, Document.STATUS_FAILED)

        # Manual retry starts a fresh task with attempts=0; the failed record remains.
        new_task = IndexTaskService.retry(task.id)
        self.assertEqual(new_task.attempts, 0)
        self.assertEqual(new_task.status, IndexTask.STATUS_QUEUED)
        self.assertEqual(self.fresh(IndexTask, task.id).status, IndexTask.STATUS_FAILED)
        self.assertEqual(self.fresh(Document, doc.id).status, Document.STATUS_PENDING)


class T05RecoveryTests(T05Base):
    def test_restart_requeues_queued_and_running_tasks_and_fails_exhausted(self) -> None:
        queued_doc = self.make_doc("queued.txt")
        running_doc = self.make_doc("running.txt")
        exhausted_doc = self.make_doc("exhausted.txt")
        orphan_doc = self.make_doc("orphan.txt")
        legacy_pending = self.make_doc("legacy.txt")

        # Claim in creation order so each variable refers to the intended document.
        running_task, _ = IndexTaskService.enqueue(running_doc)
        running_task = IndexTaskService.claim_next("old", lease_seconds=30)
        exhausted_task, _ = IndexTaskService.enqueue(exhausted_doc)
        exhausted_task = IndexTaskService.claim_next("old", lease_seconds=30)
        exhausted_task.attempts = exhausted_task.max_attempts
        db.session.commit()
        queued_task, _ = IndexTaskService.enqueue(queued_doc)
        orphan_doc.status = Document.STATUS_PROCESSING
        legacy_pending.status = Document.STATUS_PENDING
        db.session.commit()

        counts = IndexTaskService.recover_after_restart()

        queued_after = self.fresh(IndexTask, queued_task.id)
        running_after = self.fresh(IndexTask, running_task.id)
        exhausted_after = self.fresh(IndexTask, exhausted_task.id)
        self.assertEqual(queued_after.status, IndexTask.STATUS_QUEUED)
        self.assertEqual(running_after.status, IndexTask.STATUS_QUEUED)
        self.assertEqual(running_after.worker_id, "")
        self.assertIsNone(running_after.lease_expires_at)
        self.assertEqual(self.fresh(Document, running_doc.id).status,
                         Document.STATUS_PENDING)
        self.assertEqual(exhausted_after.status, IndexTask.STATUS_FAILED)
        self.assertIsNone(exhausted_after.active_slot)
        self.assertIn("最大尝试次数", exhausted_after.error_msg)
        self.assertEqual(self.fresh(Document, orphan_doc.id).status,
                         Document.STATUS_FAILED)
        self.assertEqual(self.fresh(Document, legacy_pending.id).status,
                         Document.STATUS_PENDING)
        self.assertEqual(counts["requeued"], 1)
        self.assertEqual(counts["exhausted"], 1)
        self.assertEqual(counts["orphan_processing"], 1)
        self.assertGreaterEqual(counts["orphan_pending"], 1)

        # A new claim increments the generation from the persisted value.
        old_generation = running_after.generation
        old_attempts = running_after.attempts
        claimed = IndexTaskService.claim_next("new", lease_seconds=30)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.id, running_task.id)
        self.assertEqual(claimed.generation, old_generation + 1)
        self.assertEqual(claimed.attempts, old_attempts + 1)


class T05ApiTests(T05Base):
    def test_reindex_pending_document_without_task_is_allowed(self) -> None:
        # Fresh init.sql/legacy rows can be pending without a persistent task.
        doc = self.make_doc("legacy_pending.txt")
        response = self.client.post(
            f"/api/documents/{doc.id}/reindex", headers=self.headers)
        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["code"], 0)
        self.assertIsNotNone(body["data"]["task_id"])
        task = IndexTaskService.active_for_doc(doc.id)
        self.assertIsNotNone(task)
        self.assertEqual(task.status, IndexTask.STATUS_QUEUED)

    def test_task_api_lists_detail_and_retries_failed_task(self) -> None:
        doc = self.make_doc()
        task, _ = IndexTaskService.enqueue(doc, max_attempts=1)
        task.status = IndexTask.STATUS_FAILED
        task.active_slot = None
        task.attempts = 1
        task.error_msg = "synthetic failure"
        db.session.commit()

        listing = self.client.get(
            f"/api/index-tasks?doc_id={doc.id}", headers=self.headers).get_json()
        self.assertEqual(listing["code"], 0)
        self.assertEqual(listing["data"]["total"], 1)
        item = listing["data"]["list"][0]
        self.assertEqual(item["id"], task.id)
        self.assertEqual(item["attempts"], 1)
        self.assertEqual(item["max_attempts"], 1)
        self.assertEqual(item["error_msg"], "synthetic failure")

        detail = self.client.get(
            f"/api/index-tasks/{task.id}", headers=self.headers).get_json()
        self.assertEqual(detail["code"], 0)
        self.assertEqual(detail["data"]["status"], IndexTask.STATUS_FAILED)

        # The document list includes the most recent task, which is what the Web
        # table shows without an extra request.
        docs = self.client.get("/api/documents", headers=self.headers).get_json()
        self.assertEqual(docs["code"], 0)
        listed = docs["data"]["list"][0]
        self.assertEqual(listed["id"], doc.id)
        self.assertEqual(listed["task"]["id"], task.id)
        self.assertEqual(listed["task"]["status"], IndexTask.STATUS_FAILED)

        retried = self.client.post(
            f"/api/index-tasks/{task.id}/retry", headers=self.headers).get_json()
        self.assertEqual(retried["code"], 0)
        self.assertEqual(retried["data"]["status"], IndexTask.STATUS_QUEUED)
        self.assertEqual(retried["data"]["attempts"], 0)
        self.assertNotEqual(retried["data"]["id"], task.id)
        self.assertEqual(self.fresh(Document, doc.id).status, Document.STATUS_PENDING)

        # A second retry while the first new task is active must be rejected.
        conflict = self.client.post(
            f"/api/index-tasks/{task.id}/retry", headers=self.headers).get_json()
        self.assertNotEqual(conflict["code"], 0)


class T05SqlContractTests(unittest.TestCase):
    def test_migration_and_init_sql_contain_task_contract(self) -> None:
        up = (SERVER_DIR / "sql" / "migrations"
              / "20261201_t05_index_tasks_up.sql").read_text(encoding="utf-8")
        down = (SERVER_DIR / "sql" / "migrations"
                / "20261201_t05_index_tasks_down.sql").read_text(encoding="utf-8")
        init = (SERVER_DIR / "sql" / "init.sql").read_text(encoding="utf-8")
        for token in ("CREATE TABLE t_index_task", "active_slot", "uk_doc_active_task",
                      "generation", "lease_expires_at", "heartbeat_at",
                      "max_attempts", "worker_id"):
            self.assertIn(token, up)
        self.assertIn("DROP TABLE IF EXISTS t_index_task", down)
        self.assertIn("CREATE TABLE t_index_task", init)
        self.assertIn("DROP TABLE IF EXISTS t_index_task", init)
        self.assertEqual(IndexTask.__tablename__, "t_index_task")


if __name__ == "__main__":
    unittest.main(verbosity=2)
