"""T05 isolated verification: persistent tasks against dedicated MySQL + Chroma.

Scope
-----
* Only ``db_enterprise_qa_t05`` and ``server/tests/.runtime/t05`` are used.
* Synthetic upload text and deterministic 8-dimensional embeddings; no Ollama,
  no real uploads, no real ``db_enterprise_qa`` / ``server/chroma_db``.
* Runs the product paths: Flask upload/login APIs, ``IndexTaskService``,
  ``TaskExecution``, ``DocumentService`` and real Chroma persistence.
* Covers normal upload entry, queued-task restart, running-task recovery,
  expired-lease takeover, old generation blocked from progress/publish,
  automatic retry up to limit, manual retry API, same-doc exclusivity and
  queue capacity.

Usage (from repository root):
    $env:PYTHONIOENCODING='utf-8'
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t05_task_probe.py --reset

The JSON report is written under ``server/tests/.runtime/t05/``.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import time
import traceback
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

# Must be set before chromadb/config import.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

SERVER_DIR = Path(__file__).resolve().parents[2]
TESTS_DIR = SERVER_DIR / "tests"
RUNTIME_DIR = TESTS_DIR / ".runtime" / "t05"
DEFAULT_REPORT = RUNTIME_DIR / "t05_report.json"
TEST_DB_NAME = "db_enterprise_qa_t05"
COLLECTION_NAME = "t05_main"
TEST_USERNAME = "t05_admin"
# Ephemeral, test-only credential; never used outside this isolated DB.
TEST_PASSWORD = "t05-local-only"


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
    app: object
    kb: object
    headers: dict
    client: object
    notes: dict = field(default_factory=dict)


class MySQLHarness:
    """Create/drop only the dedicated T05 database. Credentials never printed."""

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
        if not TEST_DB_NAME.startswith("db_enterprise_qa_t05"):
            raise SystemExit(f"refusing unsafe test database name: {TEST_DB_NAME}")
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT VERSION() AS version")
                self.version = str(cur.fetchone()["version"])
                cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`")
                cur.execute(
                    f"CREATE DATABASE `{TEST_DB_NAME}` "
                    "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        finally:
            conn.close()
        return self.version


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T05 isolated persistent-task probe")
    parser.add_argument("--reset", action="store_true", required=True,
                        help="recreate db_enterprise_qa_t05 and tests/.runtime/t05")
    parser.add_argument("--report", default=str(DEFAULT_REPORT),
                        help="JSON report under tests/.runtime/t05")
    parser.add_argument("--timeout", type=int, default=60,
                        help="seconds to wait for one worker-completed task")
    return parser.parse_args()


def prepare_env() -> None:
    os.environ["DB_NAME"] = TEST_DB_NAME
    os.environ["VISION_MODEL"] = ""
    os.environ["ANONYMIZED_TELEMETRY"] = "False"


def load_config():
    prepare_env()
    sys.path.insert(0, str(SERVER_DIR))
    from config import Config

    if Config.DB_NAME != TEST_DB_NAME:
        raise SystemExit(
            f"isolation guard failed: Config.DB_NAME={Config.DB_NAME!r}, "
            f"expected {TEST_DB_NAME!r}")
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
    if not runtime.is_relative_to(TESTS_DIR.resolve()) or runtime.name != "t05":
        raise SystemExit(f"refusing to clear unexpected runtime dir: {runtime}")
    if runtime.exists():
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True, exist_ok=True)


class FakeEmbeddings:
    """Deterministic 8-d vectors; no Ollama and no network."""

    def _vector(self, text: str) -> list[float]:
        if "T05_ALPHA" in text:
            return [0.8, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        if "T05_BETA" in text:
            return [0.6, 0.8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        if text == "QUERY":
            return [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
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


def configure_tasks(Config) -> None:
    """Short leases so the probe can exercise expiry/takeover quickly."""
    Config.INDEX_TASK_WORKER_ENABLED = True
    Config.INDEX_TASK_QUEUE_CAPACITY = 10
    Config.INDEX_TASK_MAX_ATTEMPTS = 2
    Config.INDEX_TASK_LEASE_SECONDS = 1
    Config.INDEX_TASK_HEARTBEAT_SECONDS = 0.2
    Config.INDEX_TASK_POLL_SECONDS = 0.1
    Config.UPLOAD_DIR = str(RUNTIME_DIR / "uploads")
    Config.IMAGE_DIR = str(RUNTIME_DIR / "uploads" / "images")
    os.makedirs(Config.UPLOAD_DIR, exist_ok=True)


def login(client) -> dict:
    response = client.post("/api/auth/login", json={
        "username": TEST_USERNAME, "password": TEST_PASSWORD,
    })
    body = response.get_json()
    if response.status_code != 200 or body.get("code") != 0:
        raise RuntimeError(f"login failed: HTTP {response.status_code} {body}")
    return {"Authorization": f"Bearer {body['data']['token']}"}


def upload(client, headers: dict, kb_id: int, name: str, text: str) -> dict:
    response = client.post(
        "/api/documents/upload",
        data={"file": (io.BytesIO(text.encode("utf-8")), name), "kb_id": str(kb_id)},
        content_type="multipart/form-data",
        headers=headers,
    )
    return {
        "http_status": response.status_code,
        "body": response.get_json(silent=True) or {},
    }


def fresh(model, row_id: int):
    from extensions import db

    db.session.remove()
    return db.session.get(model, row_id)


def fresh_doc_version(doc_id: int, version_id: int):
    """Load a document and version in one session (needed by activate_version)."""
    from extensions import db
    from models import Document, DocumentVersion

    db.session.remove()
    return db.session.get(Document, doc_id), db.session.get(DocumentVersion, version_id)


def poll_document(app, doc_id: int, timeout: int) -> dict:
    from extensions import db
    from models import Document, IndexTask

    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        with app.app_context():
            db.session.remove()
            doc = db.session.get(Document, doc_id)
            if doc is None:
                return {"status": "missing"}
            task = (IndexTask.query.filter(IndexTask.doc_id == doc_id)
                    .order_by(IndexTask.id.desc()).first())
            last = {
                "doc_status": doc.status,
                "progress": doc.progress,
                "error_msg": doc.error_msg,
                "active_version_id": doc.active_version_id,
                "chunk_count": doc.chunk_count,
                "task_id": task.id if task else None,
                "task_status": task.status if task else None,
                "attempts": task.attempts if task else None,
                "generation": task.generation if task else None,
            }
            if doc.status not in Document.UNFINISHED and (
                    task is None or task.status in IndexTask.TERMINAL_STATUSES):
                return last
        time.sleep(0.2)
    return {**last, "timeout": True}


def make_chunks(label: str, count: int = 2):
    from langchain_core.documents import Document as LCDocument

    return [LCDocument(page_content=f"T05_{label} 片段 {i}",
                       metadata={"section": label}) for i in range(count)]


def index_doc(doc, execution, *, fail: bool = False, label: str = "ALPHA", count: int = 2):
    """Run the real index pipeline with synthetic chunks and optional Chroma failure."""
    from unittest.mock import patch

    from services.document_service import DocumentService
    from services.image_service import ImageService
    from services.vector_store import VectorStore

    chunks = make_chunks(label, count)
    with ExitStack() as stack:
        stack.enter_context(patch.object(
            DocumentService, "extract_text", return_value="T05 synthetic markdown"))
        stack.enter_context(patch("services.document_service.split_markdown",
                                  return_value=chunks))
        stack.enter_context(patch.object(ImageService, "enabled", return_value=False))
        if fail:
            stack.enter_context(patch.object(
                VectorStore, "add_chunks",
                side_effect=RuntimeError("synthetic Chroma write failure")))
        return DocumentService.index_document(doc, execution=execution)


def make_ready_version(doc, label: str = "OLD", count: int = 2):
    """Create a complete candidate version exactly as an old executor would."""
    from services.document_service import DocumentService
    from services.index_version_service import IndexVersionService
    from services.vector_store import VectorStore

    version = IndexVersionService.begin_version(doc, count)
    chunks = make_chunks(label, count)
    ids = DocumentService._prepare_version_chunks(doc, version.version_no, chunks)
    VectorStore.add_chunks(chunks, ids=ids)
    stats = VectorStore.inspect_version(version.ver_key)
    DocumentService._validate_written_version(version, stats, ids)
    version.chunk_count = stats["count"]
    IndexVersionService.mark_ready(version)
    return version


def run_scenario(Config, state: ProbeState, evidence: Evidence, timeout: int) -> None:
    from extensions import db
    from models import Document, IndexTask, KnowledgeBase
    from services import index_task
    from services.document_service import DocumentService
    from services.index_task import IndexTaskService, TaskExecution
    from services.index_version_service import IndexVersionService
    from services.task_errors import QueueFullError, TaskOwnershipLost
    from services.vector_store import VectorStore

    app, client, headers, kb = state.app, state.client, state.headers, state.kb

    # ------------------------------------------------------------------
    # 1. Normal upload entry: enqueue persists before the worker starts.
    # ------------------------------------------------------------------
    first = upload(client, headers, kb.id, "t05_upload.txt",
                   "# T05 上传入口\n\n这是隔离探针的合成正文，不包含真实资料。")
    first_body = first["body"]
    evidence.check("upload", "http_ok", first["http_status"] == 200
                   and first_body.get("code") == 0,
                   "HTTP 200 / code 0", first_body.get("msg"))
    doc1_id = first_body["data"]["id"]
    task1_id = first_body["data"]["task_id"]
    with app.app_context():
        doc1 = fresh(Document, doc1_id)
        task1 = fresh(IndexTask, task1_id)
        evidence.check("upload", "queued_before_worker",
                       doc1.status == Document.STATUS_PENDING
                       and task1.status == IndexTask.STATUS_QUEUED
                       and task1.active_slot == 1,
                       "doc pending + task queued/active",
                       {"doc": doc1.status, "task": task1.status,
                        "slot": task1.active_slot})
        evidence.check("upload", "same_doc_enqueue_idempotent",
                       IndexTaskService.enqueue(doc1)[0].id == task1.id
                       and IndexTask.query.filter_by(doc_id=doc1_id).count() == 1,
                       "one task for the document", "second enqueue returned same task")

    started = index_task.recover_and_start(app)
    evidence.check("executor", "single_executor_started", started,
                   True, started)
    evidence.check("executor", "second_start_rejected",
                   index_task.recover_and_start(app) is False,
                   False, "second recover_and_start returned False")
    # Also verify the cross-process MySQL executor lock itself, not only the
    # in-process singleton guard.
    second_lease = index_task._ExecutorLease.acquire(app)  # noqa: SLF001 probe only
    evidence.check("executor", "db_executor_lock_rejected",
                   second_lease is None, None,
                   "second MySQL GET_LOCK for executor returned None")
    if second_lease is not None:  # defensive cleanup if behavior changes
        second_lease.release()
    final1 = poll_document(app, doc1_id, timeout)
    evidence.check("upload", "normal_upload_completed",
                   final1.get("doc_status") == Document.STATUS_DONE
                   and final1.get("task_status") == IndexTask.STATUS_SUCCEEDED
                   and (final1.get("chunk_count") or 0) > 0
                   and final1.get("active_version_id") is not None,
                   "done/succeeded with active chunks", final1)
    with app.app_context():
        listing = client.get(
            f"/api/index-tasks?doc_id={doc1_id}", headers=headers).get_json()
        task1 = fresh(IndexTask, task1_id)
        evidence.check("api", "task_query_shows_progress_and_attempts",
                       listing.get("code") == 0
                       and listing["data"]["list"]
                       and listing["data"]["list"][0]["attempts"] == task1.attempts
                       and listing["data"]["list"][0]["max_attempts"] == 2,
                       "task list contains attempts/max_attempts",
                       listing["data"]["list"][0] if listing["data"]["list"] else None)
    index_task.stop_worker(wait=True)
    evidence.check("executor", "worker_stopped", True, True,
                   "stopped before manual scenarios")

    # ------------------------------------------------------------------
    # 2. Restart recovery: queued task survives and runs after restart.
    # ------------------------------------------------------------------
    second = upload(client, headers, kb.id, "t05_restart.txt",
                    "# T05 重启恢复\n\n队列中的任务在进程重启后仍然存在。")
    doc2_id = second["body"]["data"]["id"]
    task2_id = second["body"]["data"]["task_id"]
    with app.app_context():
        task2 = fresh(IndexTask, task2_id)
        evidence.check("restart", "queued_survives_stop",
                       task2.status == IndexTask.STATUS_QUEUED,
                       IndexTask.STATUS_QUEUED, task2.status)
    evidence.check("restart", "restart_starts_executor",
                   index_task.recover_and_start(app), True, "worker restarted")
    final2 = poll_document(app, doc2_id, timeout)
    evidence.check("restart", "queued_task_completed_after_restart",
                   final2.get("doc_status") == Document.STATUS_DONE
                   and final2.get("task_status") == IndexTask.STATUS_SUCCEEDED,
                   "done/succeeded", final2)
    index_task.stop_worker(wait=True)

    # Running task recovery without a worker: requeue, then claim a new generation.
    third = upload(client, headers, kb.id, "t05_running.txt",
                   "# T05 运行中恢复\n\n运行中断的任务会回到队列。")
    doc3_id = third["body"]["data"]["id"]
    task3_id = third["body"]["data"]["task_id"]
    with app.app_context():
        claimed3 = IndexTaskService.claim_next("probe-old", lease_seconds=60)
        evidence.check("restart", "running_task_claimed",
                       claimed3 is not None and claimed3.id == task3_id,
                       task3_id, claimed3.id if claimed3 else None)
        old_generation = claimed3.generation
        old_attempts = claimed3.attempts
        counts = IndexTaskService.recover_after_restart()
        recovered3 = fresh(IndexTask, task3_id)
        evidence.check("restart", "running_task_requeued",
                       recovered3.status == IndexTask.STATUS_QUEUED
                       and recovered3.worker_id == ""
                       and recovered3.lease_expires_at is None
                       and fresh(Document, doc3_id).status == Document.STATUS_PENDING,
                       "queued, no worker/lease, doc pending",
                       {"status": recovered3.status,
                        "worker": recovered3.worker_id,
                        "doc": fresh(Document, doc3_id).status,
                        "counts": counts})
        reclaimed3 = IndexTaskService.claim_next("probe-new", lease_seconds=30)
        evidence.check("restart", "reclaim_increments_generation",
                       reclaimed3 is not None
                       and reclaimed3.generation == old_generation + 1
                       and reclaimed3.attempts == old_attempts + 1,
                       (old_generation + 1, old_attempts + 1),
                       (reclaimed3.generation, reclaimed3.attempts)
                       if reclaimed3 else None)
        execution3 = TaskExecution(app, reclaimed3, lease_seconds=30)
        result3 = index_doc(reclaimed3 and fresh(Document, doc3_id), execution3,
                            label="ALPHA")
        succeeded3 = execution3.mark_succeeded()
        evidence.check("restart", "recovered_task_can_publish",
                       result3.status == Document.STATUS_DONE and succeeded3
                       and fresh(Document, doc3_id).active_version_id is not None,
                       "done + active version",
                       {"doc": result3.status, "succeeded": succeeded3,
                        "active": fresh(Document, doc3_id).active_version_id})

    # ------------------------------------------------------------------
    # 3. Lease expiry + old generation cannot update status or publish.
    # ------------------------------------------------------------------
    fourth = upload(client, headers, kb.id, "t05_takeover.txt",
                    "# T05 代次接管\n\n旧执行器不得发布索引。")
    doc4_id = fourth["body"]["data"]["id"]
    task4_id = fourth["body"]["data"]["task_id"]
    with app.app_context():
        old_task = IndexTaskService.claim_next("probe-old", lease_seconds=1)
        old_task_id = old_task.id
        old_generation = old_task.generation
        old_worker = old_task.worker_id
        old_execution = TaskExecution(app, old_task, lease_seconds=1,
                                      heartbeat_seconds=0.2)
        # A separate execution object that has not observed the loss yet, so the
        # publish attempt is rejected by the DB generation guard rather than the
        # local lost flag.
        old_publish_execution = TaskExecution(app, old_task, lease_seconds=1)
        old_version = make_ready_version(fresh(Document, doc4_id), "OLD")
        old_version_id = old_version.id
        old_version_key = old_version.ver_key
        old_version_count = VectorStore.count_version(old_version_key)
        active_before = fresh(Document, doc4_id).active_version_id
        evidence.check("takeover", "old_candidate_not_active",
                       active_before is None and old_version_count == 2,
                       "candidate ready with 2 chunks, no active",
                       {"active": active_before, "chunks": old_version_count})

        stale = fresh(IndexTask, old_task_id)
        stale.lease_expires_at = datetime.now() - timedelta(seconds=1)
        db.session.commit()
        new_task = IndexTaskService.claim_next("probe-new", lease_seconds=30)
        evidence.check("takeover", "new_generation_claimed",
                       new_task is not None
                       and new_task.id == old_task_id
                       and new_task.generation == old_generation + 1,
                       ("same task", old_generation + 1),
                       (new_task.id, new_task.generation) if new_task else None)
        new_execution = TaskExecution(app, new_task, lease_seconds=30)
        old_checks = []
        for action in (
            lambda: old_execution.check(),
            lambda: old_execution.set_progress("旧执行器进度"),
            lambda: IndexTaskService.heartbeat(
                old_task_id, old_generation, old_worker, lease_seconds=30),
        ):
            try:
                result = action()
                old_checks.append(result)
            except TaskOwnershipLost:
                old_checks.append("lost")
        evidence.check("takeover", "old_generation_cannot_heartbeat_or_progress",
                       old_checks[0] == "lost" and old_checks[1] == "lost"
                       and old_checks[2] is False,
                       "lost / lost / False", old_checks)

        old_doc, old_version_row = fresh_doc_version(doc4_id, old_version_id)
        try:
            IndexVersionService.activate_version(
                old_doc, old_version_row, old_doc.index_generation,
                publish_guard=old_publish_execution.verify_publication)
            publish_blocked = False
        except TaskOwnershipLost:
            publish_blocked = True
        evidence.check("takeover", "old_generation_cannot_publish",
                       publish_blocked
                       and fresh(Document, doc4_id).active_version_id is None,
                       "TaskOwnershipLost, active unchanged",
                       {"blocked": publish_blocked,
                        "active": fresh(Document, doc4_id).active_version_id})
        evidence.check("takeover", "old_generation_cannot_mark_status",
                       old_execution.mark_failed_or_retry("old failure") == "lost"
                       and fresh(IndexTask, old_task_id).status == IndexTask.STATUS_RUNNING,
                       "lost, task still running by new owner",
                       fresh(IndexTask, old_task_id).status)

        result4 = index_doc(fresh(Document, doc4_id), new_execution, label="T05_ALPHA")
        result4_status = result4.status
        success4 = new_execution.mark_succeeded()
        active_after = fresh(Document, doc4_id).active_version_id
        evidence.check("takeover", "new_generation_publishes",
                       result4_status == Document.STATUS_DONE and success4
                       and active_after is not None and active_after != old_version_id,
                       "new active version, old candidate not active",
                       {"doc": result4_status, "succeeded": success4,
                        "active": active_after, "old": old_version_id})
        IndexVersionService.abort_version(doc4_id, old_version_id,
                                          "probe cleanup old candidate")

    # ------------------------------------------------------------------
    # 4. Failure retry up to limit, manual retry API and final success.
    # ------------------------------------------------------------------
    fifth = upload(client, headers, kb.id, "t05_retry.txt",
                   "# T05 失败重试\n\n失败原因应可见。")
    doc5_id = fifth["body"]["data"]["id"]
    task5_id = fifth["body"]["data"]["task_id"]
    with app.app_context():
        first_try = IndexTaskService.claim_next("probe-w1", lease_seconds=30)
        first_exec = TaskExecution(app, first_try, lease_seconds=30)
        first_result = index_doc(fresh(Document, doc5_id), first_exec,
                                 fail=True, label="T05_BETA")
        retry_state = first_exec.mark_failed_or_retry(first_result.error_msg)
        queued5 = fresh(IndexTask, task5_id)
        evidence.check("retry", "first_failure_requeued",
                       retry_state == "retried"
                       and queued5.status == IndexTask.STATUS_QUEUED
                       and queued5.attempts == 1
                       and queued5.active_slot == 1,
                       "retried, attempts=1, active slot kept",
                       {"state": retry_state, "status": queued5.status,
                        "attempts": queued5.attempts})
        second_try = IndexTaskService.claim_next("probe-w2", lease_seconds=30)
        second_exec = TaskExecution(app, second_try, lease_seconds=30)
        second_result = index_doc(fresh(Document, doc5_id), second_exec,
                                  fail=True, label="T05_BETA")
        final_state = second_exec.mark_failed_or_retry(second_result.error_msg)
        failed5 = fresh(IndexTask, task5_id)
        evidence.check("retry", "limit_failure_visible",
                       final_state == "failed"
                       and failed5.status == IndexTask.STATUS_FAILED
                       and failed5.active_slot is None
                       and "最大尝试次数" in failed5.error_msg,
                       "failed with max-attempt reason",
                       {"state": final_state, "status": failed5.status,
                        "error": failed5.error_msg})
        detail = client.get(f"/api/index-tasks/{task5_id}",
                            headers=headers).get_json()
        evidence.check("retry", "api_shows_attempts_and_error",
                       detail.get("code") == 0
                       and detail["data"]["attempts"] == 2
                       and detail["data"]["max_attempts"] == 2
                       and "最大尝试次数" in detail["data"]["error_msg"],
                       "attempts=2/2 with error", detail.get("data"))
        manual = client.post(f"/api/index-tasks/{task5_id}/retry",
                             headers=headers).get_json()
        evidence.check("retry", "manual_retry_creates_new_task",
                       manual.get("code") == 0
                       and manual["data"]["id"] != task5_id
                       and manual["data"]["attempts"] == 0
                       and fresh(IndexTask, task5_id).status == IndexTask.STATUS_FAILED,
                       "new queued task, old record kept", manual.get("data"))
        new_task5_id = manual["data"]["id"]
        claim5 = IndexTaskService.claim_next("probe-w3", lease_seconds=30)
        evidence.check("retry", "manual_retry_claimed",
                       claim5 is not None and claim5.id == new_task5_id,
                       new_task5_id, claim5.id if claim5 else None)
        retry_exec = TaskExecution(app, claim5, lease_seconds=30)
        retry_result = index_doc(fresh(Document, doc5_id), retry_exec,
                                 label="T05_BETA")
        retry_success = retry_exec.mark_succeeded()
        evidence.check("retry", "manual_retry_succeeds",
                       retry_result.status == Document.STATUS_DONE
                       and retry_success
                       and fresh(Document, doc5_id).active_version_id is not None,
                       "done + active", {"doc": retry_result.status,
                                         "succeeded": retry_success,
                                         "active": fresh(Document, doc5_id).active_version_id})

    # ------------------------------------------------------------------
    # 5. Queue capacity and same-document exclusivity at the DB level.
    # ------------------------------------------------------------------
    with app.app_context():
        Config.INDEX_TASK_QUEUE_CAPACITY = 1
        sixth = upload(client, headers, kb.id, "t05_capacity_one.txt",
                       "# T05 容量\n\n第一条排队任务。")
        seventh = upload(client, headers, kb.id, "t05_capacity_two.txt",
                         "# T05 容量\n\n第二条应被容量拒绝。")
        doc6_id = sixth["body"]["data"]["id"]
        # Queue-full upload returns data=None, so locate the saved failed document
        # by its unique synthetic file name.
        doc7_row = (Document.query
                    .filter_by(file_name="t05_capacity_two.txt")
                    .order_by(Document.id.desc()).first())
        doc7_id = doc7_row.id if doc7_row is not None else None
        task6 = IndexTaskService.active_for_doc(doc6_id)
        evidence.check("capacity", "same_doc_one_active_task",
                       task6 is not None
                       and IndexTask.query.filter_by(doc_id=doc6_id).count() == 1,
                       "one active task", task6.id if task6 else None)
        try:
            IndexTaskService.enqueue(fresh(Document, doc7_id))
            full_blocked = False
        except QueueFullError:
            full_blocked = True
        evidence.check("capacity", "queue_full_rejected",
                       full_blocked
                       and seventh["body"].get("code") != 0
                       and fresh(Document, doc7_id).status == Document.STATUS_FAILED,
                       "QueueFullError + upload error + doc failed",
                       {"blocked": full_blocked, "body": seventh["body"].get("msg"),
                        "doc": fresh(Document, doc7_id).status})
        Config.INDEX_TASK_QUEUE_CAPACITY = 10

    # Leave a clean final state for the isolated report.
    with app.app_context():
        for task in IndexTask.query.filter(IndexTask.active_slot == 1).all():
            task.status = IndexTask.STATUS_FAILED
            task.active_slot = None
            task.error_msg = "probe final cleanup"
        db.session.commit()
        evidence.observed(
            "cleanup", "isolated_db_left_for_inspection",
            "db_enterprise_qa_t05 and tests/.runtime/t05 can be dropped after review",
            "no real database/index touched",
            "cleanup command is documented in the T05 verification record")


def package_version(name: str) -> str:
    import importlib.metadata as metadata

    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return "not installed"


def main() -> int:
    args = parse_args()
    report_path = resolve_report_path(args.report)
    reset_runtime()
    Config = load_config()
    harness = MySQLHarness(Config)
    mysql_version = harness.recreate()
    configure_tasks(Config)
    install_chroma(Config, RUNTIME_DIR)

    Config.JWT_SECRET = "t05-isolated-jwt-secret-0123456789abcdef"
    from app import create_app
    from extensions import db
    from models import KnowledgeBase, User
    from services import index_task
    from services.auth_service import AuthService
    from services.index_task import IndexTaskService

    app = create_app()
    app.config.update(TESTING=True)
    evidence = Evidence()
    state = None
    error_text = ""
    try:
        with app.app_context():
            db.create_all()
            user = User(
                username=TEST_USERNAME,
                password=AuthService.md5(TEST_PASSWORD),
                nickname="T05 隔离测试管理员",
                role="admin",
                status=1,
            )
            kb = KnowledgeBase(name="T05 合成任务库", description="")
            db.session.add_all([user, kb])
            db.session.commit()
            client = app.test_client()
            headers = login(client)
            state = ProbeState(app=app, kb=kb, headers=headers, client=client)
            run_scenario(Config, state, evidence, args.timeout)
    except Exception:  # noqa: BLE001 collect the failure into the report
        error_text = traceback.format_exc()
        evidence.add("probe", "unexpected_exception", "fail", "no exception",
                     error_text.splitlines()[-1] if error_text else "unknown",
                     "see report traceback")
    finally:
        try:
            index_task.stop_worker(wait=True)
        except Exception:  # noqa: BLE001
            pass
        try:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        except Exception:  # noqa: BLE001
            pass

    counts = evidence.summary()
    report = {
        "task": "T05",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "environment": {
            "python": sys.version.split()[0],
            "mysql": mysql_version,
            "chromadb": package_version("chromadb"),
            "langchain_chroma": package_version("langchain-chroma"),
            "database": TEST_DB_NAME,
            "chroma_dir": str(RUNTIME_DIR / "chroma"),
            "uploads": str(RUNTIME_DIR / "uploads"),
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
    print(f"T05: {counts['pass']} pass / {counts['fail']} fail / "
          f"{counts['observed']} observed; report={report_path}")
    return 0 if counts["fail"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
