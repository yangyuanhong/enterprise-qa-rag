"""MySQL 持久化文档索引任务与单执行器。

T05 把原来的进程内线程池改成“MySQL 任务表 + 单执行器”：

* 上传/重建只负责原子入队，立刻返回任务 ID；解析和向量化由唯一执行器领取。
* 同一文档通过 ``t_index_task.doc_id + active_slot`` 唯一键保证最多一个未完成任务。
* 每次领取生成新的执行代次（``generation``），并写入 worker_id、租约到期时间和心跳。
* 租约过期后新执行器可以接管；旧执行器在进度更新、Chroma 写入前和切换 active
  版本前都必须校验 ``worker_id + generation + 租约``，旧代次不能更新状态或发布索引。
* 发布条件与 active 版本切换在同一个 MySQL 事务中提交：``verify_publication``
  使用条件 UPDATE（当前读），不依赖会话快照，因此默认 REPEATABLE READ 下也安全。
* 重启后 queued 任务保留，running/到期任务重新排队；已用尽尝试次数的任务标记失败，
  等待人工重试。单进程部署，debug reloader 被禁用，防止出现第二个执行器。

MySQL 与 Chroma 仍然没有跨库原子事务；失败/接管的候选版本只作为非 active 残片，
由 T04b 的有效版本过滤隐藏，并在启动恢复时清理。
"""
from __future__ import annotations

import logging
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

from flask import Flask
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError

from config import Config
from extensions import db
from models import Document, IndexTask
from services.document_service import DocumentService
from services.index_version_service import IndexVersionService
from services.resource_scheduler import (
    INDEX_TYPES,
    ResourceScheduler,
    ResourceUnavailable,
)
from services.task_errors import (
    QueueFullError,
    TaskConflictError,
    TaskError,
    TaskNotFoundError,
    TaskOwnershipLost,
)

logger = logging.getLogger(__name__)

ACTIVE_SLOT = 1
_LOCAL_ENQUEUE_LOCK = threading.Lock()
_LOCAL_EXECUTOR_LOCK = threading.Lock()

_worker: "_TaskWorker | None" = None
_worker_guard = threading.Lock()


def _now() -> datetime:
    """任务时间统一用本地时钟；MySQL DATETIME 字段保存无时区时间。"""
    return datetime.now()


def _lease_delta(seconds: int | float | None = None) -> timedelta:
    value = float(Config.INDEX_TASK_LEASE_SECONDS if seconds is None else seconds)
    if value <= 0:
        raise ValueError("INDEX_TASK_LEASE_SECONDS 必须大于 0")
    return timedelta(seconds=value)


def _truncate(value: object, limit: int) -> str:
    return str(value or "")[:limit]


def _advisory_lock_name() -> str:
    # 只使用库名，不包含连接串或密码；GET_LOCK 最长 64 字符。
    return f"{Config.DB_NAME}:index_task_enqueue"[:64]


@contextmanager
def _enqueue_lock():
    """原子入队锁：MySQL 用 GET_LOCK，其它方言/离线测试用进程锁。

    锁只保护“检查容量 + 检查同文档活动任务 + 插入”这段短事务，不覆盖文件保存
    或解析。拿到锁后先结束请求会话里可能存在的旧快照，再读取计数。
    """
    if db.engine.dialect.name == "mysql":
        name = _advisory_lock_name()
        connection = db.engine.connect()
        try:
            acquired = connection.execute(
                text("SELECT GET_LOCK(:name, 5)"), {"name": name}
            ).scalar()
            if acquired != 1:
                raise TaskError("无法获取任务入队锁，请稍后重试")
            try:
                yield
            finally:
                connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
        finally:
            connection.close()
    else:
        with _LOCAL_ENQUEUE_LOCK:
            yield


class _ExecutorLease:
    """单执行器跨进程锁。

    有 MySQL 时用连接级 ``GET_LOCK``；离线/测试方言用进程内锁。锁不能替代
    “只部署一个业务进程”的部署要求，但能防止误启动的第二个进程同时领取任务。
    """

    def __init__(self) -> None:
        self._conn = None
        self._thread_lock: threading.Lock | None = None
        self._name = ""
        self._guard = threading.Lock()

    @classmethod
    def lock_name(cls) -> str:
        return f"{Config.DB_NAME}:index_task_executor"[:64]

    @classmethod
    def acquire(cls, app: Flask) -> "_ExecutorLease | None":
        lease = cls()
        with app.app_context():
            if db.engine.dialect.name == "mysql":
                import pymysql

                conn = pymysql.connect(
                    host=Config.DB_HOST,
                    port=Config.DB_PORT,
                    user=Config.DB_USER,
                    password=Config.DB_PASSWORD,
                    charset="utf8mb4",
                    connect_timeout=5,
                    autocommit=True,
                )
                name = cls.lock_name()
                with conn.cursor() as cur:
                    cur.execute("SELECT GET_LOCK(%s, 0)", (name,))
                    row = cur.fetchone()
                    acquired = bool(row) and int(row[0] or 0) == 1
                if not acquired:
                    conn.close()
                    return None
                lease._conn = conn
                lease._name = name
            else:
                if not _LOCAL_EXECUTOR_LOCK.acquire(blocking=False):
                    return None
                lease._thread_lock = _LOCAL_EXECUTOR_LOCK
        return lease

    def verify(self) -> bool:
        """执行器主循环使用；锁连接断开/被释放时返回 False 并停止领取。"""
        with self._guard:
            if self._conn is not None:
                try:
                    with self._conn.cursor() as cur:
                        cur.execute("SELECT IS_USED_LOCK(%s)", (self._name,))
                        row = cur.fetchone()
                    return bool(row) and int(row[0] or 0) == int(self._conn.thread_id())
                except Exception:  # noqa: BLE001 连接丢失时交给部署层重启
                    return False
            return self._thread_lock is not None

    def release(self) -> None:
        with self._guard:
            if self._conn is not None:
                try:
                    with self._conn.cursor() as cur:
                        cur.execute("SELECT RELEASE_LOCK(%s)", (self._name,))
                        cur.fetchone()
                except Exception:  # noqa: BLE001 连接已断开时 MySQL 会自动释放
                    pass
                try:
                    self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
            if self._thread_lock is not None:
                try:
                    self._thread_lock.release()
                except RuntimeError:
                    pass
                self._thread_lock = None


class IndexTaskService:
    """持久化任务的入队、领取、心跳、发布守卫和重启恢复。"""

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    @staticmethod
    def validate_config() -> None:
        """启动时校验任务配置，避免心跳间隔大于租约导致任务互相接管。"""
        if int(Config.INDEX_TASK_QUEUE_CAPACITY) < 1:
            raise ValueError("INDEX_TASK_QUEUE_CAPACITY 必须大于 0")
        if int(Config.INDEX_TASK_MAX_ATTEMPTS) < 1:
            raise ValueError("INDEX_TASK_MAX_ATTEMPTS 必须大于 0")
        lease = float(Config.INDEX_TASK_LEASE_SECONDS)
        heartbeat = float(Config.INDEX_TASK_HEARTBEAT_SECONDS)
        poll = float(Config.INDEX_TASK_POLL_SECONDS)
        if lease <= 0 or heartbeat <= 0 or poll <= 0:
            raise ValueError("任务租约、心跳和轮询间隔必须大于 0")
        if heartbeat >= lease:
            raise ValueError("INDEX_TASK_HEARTBEAT_SECONDS 必须小于 INDEX_TASK_LEASE_SECONDS")

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    @classmethod
    def active_for_doc(cls, doc_id: int) -> IndexTask | None:
        """返回文档当前 queued/running 任务；没有则返回 None。"""
        return (IndexTask.query
                .filter(IndexTask.doc_id == doc_id,
                        IndexTask.active_slot == ACTIVE_SLOT)
                .first())

    @classmethod
    def latest_for_docs(cls, doc_ids) -> dict[int, IndexTask]:
        """一次查出当前页文档的最近任务，避免文档列表 N+1 查询。"""
        ids = [int(item) for item in doc_ids if item is not None]
        if not ids:
            return {}
        rows = (IndexTask.query
                .filter(IndexTask.doc_id.in_(ids))
                .order_by(IndexTask.id.desc())
                .all())
        latest: dict[int, IndexTask] = {}
        for row in rows:
            latest.setdefault(row.doc_id, row)
        return latest

    # ------------------------------------------------------------------
    # 原子入队
    # ------------------------------------------------------------------
    @classmethod
    def enqueue(cls, doc: Document, *, max_attempts: int | None = None
                ) -> tuple[IndexTask, bool]:
        """原子入队。

        :return: ``(task, created)``；同一文档已有未完成任务时返回已有任务且
                 ``created=False``，不创建重复任务。
        :raises QueueFullError: queued 数量达到容量上限
        """
        attempts_limit = int(max_attempts or Config.INDEX_TASK_MAX_ATTEMPTS)
        if attempts_limit < 1:
            raise TaskError("最大尝试次数必须大于 0")

        with _enqueue_lock():
            # 结束请求事务里可能存在的旧快照；广告锁保证检查到插入之间没有其他入队。
            db.session.commit()
            existing = cls.active_for_doc(doc.id)
            if existing is not None:
                return existing, False

            queued = db.session.scalar(
                select(func.count()).select_from(IndexTask)
                .where(IndexTask.status == IndexTask.STATUS_QUEUED)
            )
            capacity = int(Config.INDEX_TASK_QUEUE_CAPACITY)
            if int(queued or 0) >= capacity:
                db.session.rollback()
                raise QueueFullError(f"任务队列已满（{queued}/{capacity}），请稍后重试")

            now = _now()
            task = IndexTask(
                doc_id=doc.id,
                kb_id=doc.kb_id,
                status=IndexTask.STATUS_QUEUED,
                active_slot=ACTIVE_SLOT,
                attempts=0,
                max_attempts=attempts_limit,
                generation=0,
                worker_id="",
                progress="排队中",
                error_msg="",
                queued_at=now,
            )
            doc.status = Document.STATUS_PENDING
            doc.progress = "排队中"
            doc.error_msg = ""
            db.session.add(task)
            try:
                db.session.commit()
            except IntegrityError:
                # 并发入队时由唯一键兜底：回滚后返回赢家创建的任务。
                db.session.rollback()
                existing = cls.active_for_doc(doc.id)
                if existing is not None:
                    return existing, False
                raise
            return task, True

    @classmethod
    def retry(cls, task_id: int) -> IndexTask:
        """人工重试：只允许终态任务；创建新任务，尝试次数从 0 开始。"""
        task = db.session.get(IndexTask, task_id)
        if task is None:
            raise TaskNotFoundError("任务不存在")
        if task.status not in IndexTask.TERMINAL_STATUSES:
            raise TaskConflictError("任务尚未结束，不能手工重试")
        doc = db.session.get(Document, task.doc_id)
        if doc is None:
            raise TaskNotFoundError("任务关联的文档不存在")
        existing = cls.active_for_doc(doc.id)
        if existing is not None:
            raise TaskConflictError(f"文档已有未完成任务 #{existing.id}，请等待结束")
        new_task, created = cls.enqueue(doc, max_attempts=task.max_attempts)
        if not created:
            raise TaskConflictError(f"文档已有未完成任务 #{new_task.id}，请等待结束")
        return new_task

    @classmethod
    def mark_enqueue_failed(cls, doc: Document, message: str) -> None:
        """上传已保存但入队失败时，把文档标记为失败并保留可读原因。"""
        doc.status = Document.STATUS_FAILED
        doc.progress = ""
        doc.error_msg = _truncate(message, 500)
        db.session.commit()

    # ------------------------------------------------------------------
    # 原子领取与接管
    # ------------------------------------------------------------------
    @classmethod
    def claim_next(cls, worker_id: str, *, lease_seconds: int | float | None = None,
                   candidate_limit: int = 20) -> IndexTask | None:
        """领取最早的可执行任务。

        可领取的是 queued 任务，以及 ``lease_expires_at < now`` 的 running 任务。
        更新条件包含旧代次/旧状态，多个执行器同时抢时只有一个 rowcount=1。
        """
        if not worker_id:
            raise ValueError("worker_id 不能为空")
        now = _now()
        lease = _lease_delta(lease_seconds)
        cls.fail_exhausted_expired(now)

        candidates = (
            IndexTask.query
            .filter(
                or_(
                    IndexTask.status == IndexTask.STATUS_QUEUED,
                    and_(
                        IndexTask.status == IndexTask.STATUS_RUNNING,
                        IndexTask.lease_expires_at.isnot(None),
                        IndexTask.lease_expires_at < now,
                    ),
                ),
                IndexTask.attempts < IndexTask.max_attempts,
            )
            .order_by(IndexTask.id)
            .limit(candidate_limit)
            .all()
        )
        # 查询事务结束，后续使用普通元组，避免 rollback 后 ORM 对象过期。
        candidate_rows = [(item.id, item.status, int(item.generation or 0))
                          for item in candidates]
        db.session.rollback()

        for task_id, old_status, old_generation in candidate_rows:
            now = _now()
            conditions = [
                IndexTask.id == task_id,
                IndexTask.attempts < IndexTask.max_attempts,
            ]
            if old_status == IndexTask.STATUS_QUEUED:
                conditions.append(IndexTask.status == IndexTask.STATUS_QUEUED)
            else:
                conditions.extend([
                    IndexTask.status == IndexTask.STATUS_RUNNING,
                    IndexTask.generation == old_generation,
                    IndexTask.lease_expires_at.isnot(None),
                    IndexTask.lease_expires_at < now,
                ])

            rowcount = (
                db.session.query(IndexTask)
                .filter(*conditions)
                .update(
                    {
                        IndexTask.status: IndexTask.STATUS_RUNNING,
                        IndexTask.worker_id: _truncate(worker_id, 64),
                        IndexTask.generation: IndexTask.generation + 1,
                        IndexTask.attempts: IndexTask.attempts + 1,
                        IndexTask.lease_expires_at: now + lease,
                        IndexTask.heartbeat_at: now,
                        IndexTask.started_at: func.coalesce(IndexTask.started_at, now),
                        IndexTask.progress: "已领取任务",
                        IndexTask.error_msg: "",
                    },
                    synchronize_session=False,
                )
            )
            if rowcount != 1:
                db.session.rollback()
                continue

            db.session.expire_all()
            task = db.session.get(IndexTask, task_id)
            if task is not None:
                doc = db.session.get(Document, task.doc_id)
                if doc is not None:
                    doc.status = Document.STATUS_PROCESSING
                    doc.progress = "已领取任务"
                    doc.error_msg = ""
            db.session.commit()
            if task is None:
                return None
            db.session.refresh(task)
            return task
        return None

    @classmethod
    def fail_exhausted_expired(cls, now: datetime | None = None) -> int:
        """把已经无法再领取的任务落为 failed，避免无限停留在 running。"""
        now = now or _now()
        rows = (
            IndexTask.query
            .filter(
                IndexTask.attempts >= IndexTask.max_attempts,
                or_(
                    IndexTask.status == IndexTask.STATUS_QUEUED,
                    and_(
                        IndexTask.status == IndexTask.STATUS_RUNNING,
                        or_(IndexTask.lease_expires_at.is_(None),
                            IndexTask.lease_expires_at < now),
                    ),
                ),
            )
            # 短事务锁住候选行，避免并发领取在读取和更新之间抢到同一任务。
            .with_for_update()
            .all()
        )
        if not rows:
            db.session.rollback()
            return 0
        for task in rows:
            task.status = IndexTask.STATUS_FAILED
            task.active_slot = None
            task.worker_id = ""
            task.progress = ""
            task.lease_expires_at = None
            task.heartbeat_at = None
            task.finished_at = now
            task.error_msg = _truncate(
                f"已达到最大尝试次数 {task.max_attempts}，请手工重试", 500)
            doc = db.session.get(Document, task.doc_id)
            if doc is not None and doc.status in Document.UNFINISHED:
                doc.status = Document.STATUS_FAILED
                doc.progress = ""
                doc.error_msg = task.error_msg
        db.session.commit()
        return len(rows)

    # ------------------------------------------------------------------
    # 所有权与心跳
    # ------------------------------------------------------------------
    @classmethod
    def is_owner(cls, task_id: int, generation: int, worker_id: str,
                 *, require_lease: bool = True) -> bool:
        """用独立连接读取最新已提交状态，避免 REPEATABLE READ 旧快照误判。"""
        statement = select(IndexTask.id).where(
            IndexTask.id == task_id,
            IndexTask.status == IndexTask.STATUS_RUNNING,
            IndexTask.generation == generation,
            IndexTask.worker_id == worker_id,
        )
        if require_lease:
            statement = statement.where(
                IndexTask.lease_expires_at.isnot(None),
                IndexTask.lease_expires_at > _now(),
            )
        with db.engine.connect() as connection:
            return connection.execute(statement).first() is not None

    @classmethod
    def heartbeat(cls, task_id: int, generation: int, worker_id: str,
                  *, lease_seconds: int | float | None = None) -> bool:
        """续租；租约已经过期时返回 False，旧执行器必须停止。"""
        now = _now()
        lease = _lease_delta(lease_seconds)
        rowcount = (
            db.session.query(IndexTask)
            .filter(
                IndexTask.id == task_id,
                IndexTask.status == IndexTask.STATUS_RUNNING,
                IndexTask.generation == generation,
                IndexTask.worker_id == worker_id,
                IndexTask.lease_expires_at.isnot(None),
                IndexTask.lease_expires_at > now,
            )
            .update(
                {
                    IndexTask.heartbeat_at: now,
                    IndexTask.lease_expires_at: now + lease,
                },
                synchronize_session=False,
            )
        )
        db.session.commit()
        return rowcount == 1

    @classmethod
    def update_progress(cls, task_id: int, generation: int, worker_id: str,
                        doc_id: int, message: str,
                        *, lease_seconds: int | float | None = None) -> None:
        """带所有权校验地更新任务和文档进度；旧代次直接抛 TaskOwnershipLost。"""
        now = _now()
        lease = _lease_delta(lease_seconds)
        text_value = _truncate(message, 100)
        rowcount = (
            db.session.query(IndexTask)
            .filter(
                IndexTask.id == task_id,
                IndexTask.status == IndexTask.STATUS_RUNNING,
                IndexTask.generation == generation,
                IndexTask.worker_id == worker_id,
                IndexTask.lease_expires_at.isnot(None),
                IndexTask.lease_expires_at > now,
            )
            .update(
                {
                    IndexTask.progress: text_value,
                    IndexTask.heartbeat_at: now,
                    IndexTask.lease_expires_at: now + lease,
                },
                synchronize_session=False,
            )
        )
        if rowcount != 1:
            db.session.rollback()
            raise TaskOwnershipLost(
                f"任务 #{task_id} 的所有权已丢失（generation={generation}）")
        doc = db.session.get(Document, doc_id)
        if doc is not None:
            doc.status = Document.STATUS_PROCESSING
            doc.progress = text_value
            doc.error_msg = ""
        db.session.commit()

    @classmethod
    def verify_publication(cls, task_id: int, generation: int, worker_id: str,
                           *, lease_seconds: int | float | None = None) -> None:
        """发布索引前的同事务守卫。

        只做条件 UPDATE，不 commit；调用方紧接着切换 active 指针并在同一事务提交。
        这样“任务所有权”与“active 版本发布”原子生效：旧代次即使已经写完 Chroma，
        也无法把结果发布出去。
        """
        now = _now()
        lease = _lease_delta(lease_seconds)
        rowcount = (
            db.session.query(IndexTask)
            .filter(
                IndexTask.id == task_id,
                IndexTask.status == IndexTask.STATUS_RUNNING,
                IndexTask.generation == generation,
                IndexTask.worker_id == worker_id,
                IndexTask.lease_expires_at.isnot(None),
                IndexTask.lease_expires_at > now,
            )
            .update(
                {
                    IndexTask.heartbeat_at: now,
                    IndexTask.lease_expires_at: now + lease,
                    IndexTask.progress: "切换有效版本",
                },
                synchronize_session=False,
            )
        )
        if rowcount != 1:
            db.session.rollback()
            raise TaskOwnershipLost(
                f"任务 #{task_id} 已不属于 generation={generation}，拒绝发布索引")

    @classmethod
    def mark_succeeded(cls, task_id: int, generation: int, worker_id: str) -> bool:
        """成功收尾；旧代次返回 False，不覆盖新执行器的状态。"""
        now = _now()
        rowcount = (
            db.session.query(IndexTask)
            .filter(
                IndexTask.id == task_id,
                IndexTask.status == IndexTask.STATUS_RUNNING,
                IndexTask.generation == generation,
                IndexTask.worker_id == worker_id,
                IndexTask.lease_expires_at.isnot(None),
                IndexTask.lease_expires_at > now,
            )
            .update(
                {
                    IndexTask.status: IndexTask.STATUS_SUCCEEDED,
                    IndexTask.active_slot: None,
                    IndexTask.worker_id: "",
                    IndexTask.progress: "",
                    IndexTask.error_msg: "",
                    IndexTask.finished_at: now,
                    IndexTask.lease_expires_at: None,
                    IndexTask.heartbeat_at: now,
                },
                synchronize_session=False,
            )
        )
        if rowcount != 1:
            db.session.rollback()
            return False
        task = db.session.get(IndexTask, task_id)
        if task is not None:
            doc = db.session.get(Document, task.doc_id)
            if doc is not None:
                doc.status = Document.STATUS_DONE
                doc.progress = ""
                doc.error_msg = ""
        db.session.commit()
        return True

    @classmethod
    def mark_failed_or_retry(cls, task_id: int, generation: int, worker_id: str,
                             error: object) -> str:
        """失败收尾：未到上限自动重新排队，到上限则失败并保留原因。

        :return: ``retried`` / ``failed`` / ``lost``；``lost`` 表示任务已被接管，
                 调用方不得再写文档或发布索引。
        """
        now = _now()
        task = db.session.execute(
            select(IndexTask).where(IndexTask.id == task_id).with_for_update()
        ).scalar_one_or_none()
        if task is None:
            db.session.rollback()
            return "lost"
        if (task.status != IndexTask.STATUS_RUNNING
                or task.generation != generation
                or task.worker_id != worker_id
                or task.lease_expires_at is None
                or task.lease_expires_at <= now):
            db.session.rollback()
            return "lost"

        error_text = _truncate(error, 500) or "处理失败"
        doc = db.session.get(Document, task.doc_id)
        if task.attempts < task.max_attempts:
            task.status = IndexTask.STATUS_QUEUED
            task.worker_id = ""
            task.lease_expires_at = None
            task.heartbeat_at = None
            task.progress = _truncate(
                f"等待自动重试（{task.attempts}/{task.max_attempts}）", 100)
            task.error_msg = error_text
            if doc is not None:
                doc.status = Document.STATUS_PENDING
                doc.progress = task.progress
                doc.error_msg = error_text
            db.session.commit()
            return "retried"

        task.status = IndexTask.STATUS_FAILED
        task.active_slot = None
        task.worker_id = ""
        task.progress = ""
        task.lease_expires_at = None
        task.heartbeat_at = None
        task.finished_at = now
        task.error_msg = _truncate(
            f"{error_text}（已达到最大尝试次数 {task.max_attempts}，请手工重试）", 500)
        if doc is not None:
            doc.status = Document.STATUS_FAILED
            doc.progress = ""
            doc.error_msg = task.error_msg
        db.session.commit()
        return "failed"

    # ------------------------------------------------------------------
    # 重启恢复
    # ------------------------------------------------------------------
    @classmethod
    def recover_after_restart(cls) -> dict:
        """启动时恢复 queued 和中断的 running 任务。

        单执行器部署下，启动时本进程是唯一执行器，因此所有 running 任务都视为
        上次进程遗留：未超过尝试上限的重新排队，已超过的标记失败。必须在启动
        执行器线程之前调用；随后 ``recover_incomplete_versions`` 清理死进程留下
        的非 active 候选版本。
        """
        now = _now()
        counts = {
            "requeued": 0,
            "exhausted": 0,
            "orphan_processing": 0,
            "orphan_pending": 0,
            "cleaned_versions": 0,
        }

        running = IndexTask.query.filter_by(status=IndexTask.STATUS_RUNNING).all()
        for task in running:
            doc = db.session.get(Document, task.doc_id)
            if task.attempts >= task.max_attempts:
                task.status = IndexTask.STATUS_FAILED
                task.active_slot = None
                task.worker_id = ""
                task.progress = ""
                task.lease_expires_at = None
                task.heartbeat_at = None
                task.finished_at = now
                task.error_msg = "服务重启时已达到最大尝试次数，请手工重试"
                if doc is not None:
                    doc.status = Document.STATUS_FAILED
                    doc.progress = ""
                    doc.error_msg = task.error_msg
                counts["exhausted"] += 1
            else:
                task.status = IndexTask.STATUS_QUEUED
                task.worker_id = ""
                task.lease_expires_at = None
                task.heartbeat_at = None
                task.progress = "服务重启，等待恢复"
                task.error_msg = ""
                if doc is not None:
                    doc.status = Document.STATUS_PENDING
                    doc.progress = task.progress
                    doc.error_msg = ""
                counts["requeued"] += 1
        db.session.commit()

        # queued 任务对应的文档必须显示排队中；active_slot 缺失说明历史数据不完整。
        for task in IndexTask.query.filter_by(status=IndexTask.STATUS_QUEUED).all():
            if task.active_slot != ACTIVE_SLOT:
                task.active_slot = ACTIVE_SLOT
            doc = db.session.get(Document, task.doc_id)
            if doc is not None and doc.status not in (Document.STATUS_PENDING,
                                                      Document.STATUS_PROCESSING):
                doc.status = Document.STATUS_PENDING
                doc.progress = task.progress or "排队中"
                doc.error_msg = ""
        db.session.commit()

        active_doc_ids = select(IndexTask.doc_id).where(IndexTask.active_slot == ACTIVE_SLOT)
        orphan_processing = (
            Document.query
            .filter(Document.status == Document.STATUS_PROCESSING,
                    Document.id.notin_(active_doc_ids))
            .all()
        )
        for doc in orphan_processing:
            doc.status = Document.STATUS_FAILED
            doc.progress = ""
            doc.error_msg = "服务重启：未找到可恢复的持久化任务，请重新上传或重建索引"
            counts["orphan_processing"] += 1
        if orphan_processing:
            db.session.commit()

        # 旧版本/init.sql 留下的 pending 文档可能本来就没有任务；不自动触发模型，
        # 保持排队中，由管理员在文档页手工重建，避免重启时意外调用 Ollama。
        counts["orphan_pending"] = (
            Document.query
            .filter(Document.status == Document.STATUS_PENDING,
                    Document.id.notin_(active_doc_ids))
            .count()
        )

        try:
            counts["cleaned_versions"] = IndexVersionService.recover_incomplete_versions()
        except Exception:  # noqa: BLE001 清理失败不阻止执行器启动，残片仍被过滤隐藏
            logger.exception("启动清理未完成索引版本失败")
            db.session.rollback()
        return counts


class TaskExecution:
    """一次任务执行的租约上下文。

    该类同时被执行器线程和隔离探针使用：``set_progress`` / ``check`` /
    ``verify_publication`` 都带代次校验；``verify_publication`` 只把守卫写入
    当前事务，真正的 active 切换由 ``IndexVersionService.activate_version``
    在同一事务提交。
    """

    def __init__(self, app: Flask, task: IndexTask, *,
                 lease_seconds: int | float | None = None,
                 heartbeat_seconds: int | float | None = None) -> None:
        self.app = app
        self.task_id = int(task.id)
        self.doc_id = int(task.doc_id)
        self.generation = int(task.generation)
        self.worker_id = str(task.worker_id)
        self.attempts = int(task.attempts)
        self.max_attempts = int(task.max_attempts)
        self.lease_seconds = float(
            Config.INDEX_TASK_LEASE_SECONDS if lease_seconds is None else lease_seconds)
        heartbeat = float(
            Config.INDEX_TASK_HEARTBEAT_SECONDS
            if heartbeat_seconds is None else heartbeat_seconds)
        # 心跳不能接近租约，否则一次调度延迟就会误判过期。
        self.heartbeat_seconds = max(0.01, min(heartbeat, self.lease_seconds / 2.0))
        self._lost = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    def start(self) -> None:
        """启动后台心跳线程。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"index-heartbeat-{self.task_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._thread = None

    def _mark_lost(self) -> None:
        self._lost.set()

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            with self.app.app_context():
                try:
                    alive = IndexTaskService.heartbeat(
                        self.task_id, self.generation, self.worker_id,
                        lease_seconds=self.lease_seconds,
                    )
                except Exception:  # noqa: BLE001 数据库短暂异常不能静默继续写
                    logger.exception("任务 #%s 心跳失败，停止执行", self.task_id)
                    db.session.rollback()
                    self._mark_lost()
                    return
                finally:
                    db.session.remove()
            if not alive:
                self._mark_lost()
                return

    # ------------------------------------------------------------------
    def check(self) -> None:
        """在解析/Chroma 写入/发布前调用；旧代次必须立即停止。"""
        if self._lost.is_set():
            raise TaskOwnershipLost(f"任务 #{self.task_id} 的租约已丢失")
        if not IndexTaskService.is_owner(
                self.task_id, self.generation, self.worker_id):
            self._mark_lost()
            raise TaskOwnershipLost(
                f"任务 #{self.task_id} 已被新执行代次接管，停止写入")

    def set_progress(self, message: str) -> None:
        if self._lost.is_set():
            raise TaskOwnershipLost(f"任务 #{self.task_id} 的租约已丢失")
        try:
            IndexTaskService.update_progress(
                self.task_id, self.generation, self.worker_id,
                self.doc_id, message, lease_seconds=self.lease_seconds,
            )
        except TaskOwnershipLost:
            self._mark_lost()
            raise

    def verify_publication(self) -> None:
        """发布守卫；必须由 ``activate_version`` 在同一事务内调用。"""
        if self._lost.is_set():
            raise TaskOwnershipLost(f"任务 #{self.task_id} 的租约已丢失")
        try:
            IndexTaskService.verify_publication(
                self.task_id, self.generation, self.worker_id,
                lease_seconds=self.lease_seconds,
            )
        except TaskOwnershipLost:
            self._mark_lost()
            raise

    def mark_succeeded(self) -> bool:
        ok = IndexTaskService.mark_succeeded(
            self.task_id, self.generation, self.worker_id)
        if not ok:
            self._mark_lost()
        return ok

    def mark_failed_or_retry(self, error: object) -> str:
        result = IndexTaskService.mark_failed_or_retry(
            self.task_id, self.generation, self.worker_id, error)
        if result == "lost":
            self._mark_lost()
        return result


class _TaskWorker:
    """单线程执行器：一次只领取并执行一个任务。"""

    def __init__(self, app: Flask, lease: _ExecutorLease) -> None:
        self.app = app
        self.lease = lease
        self.worker_id = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"[:64]
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="doc-index-executor", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout=timeout)

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                if not self.lease.verify():
                    logger.error("索引任务执行器锁已失效，停止领取新任务")
                    break
                task = None
                try:
                    with self.app.app_context():
                        task = IndexTaskService.claim_next(self.worker_id)
                        if task is not None:
                            self._execute(task)
                        db.session.remove()
                except Exception:  # noqa: BLE001 执行器不能因为单次领取异常退出
                    logger.exception("索引任务执行器异常")
                    try:
                        with self.app.app_context():
                            db.session.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                if task is None:
                    self._stop.wait(max(0.05, float(Config.INDEX_TASK_POLL_SECONDS)))
        finally:
            self.lease.release()

    def _execute(self, task: IndexTask) -> None:
        execution = TaskExecution(self.app, task)
        execution.start()
        try:
            doc = db.session.get(Document, task.doc_id)
            if doc is None:
                execution.mark_failed_or_retry("任务关联的文档不存在")
                return
            if str(doc.file_type or "").lower() in INDEX_TYPES:
                try:
                    with ResourceScheduler.index_lease(task.id, doc.id):
                        result = DocumentService.index_document(doc, execution=execution)
                except ResourceUnavailable as exc:
                    # Keep the persistent task state visible; retry is bounded by attempts.
                    execution.mark_failed_or_retry(f"GPU 资源繁忙：{exc}")
                    return
            else:
                result = DocumentService.index_document(doc, execution=execution)
            if result is not None and result.status == Document.STATUS_DONE:
                if not execution.mark_succeeded():
                    logger.warning("任务 #%s 收尾时所有权已丢失，保留新执行器状态", task.id)
            else:
                error = getattr(result, "error_msg", "") or "文档处理失败"
                execution.mark_failed_or_retry(error)
        except TaskOwnershipLost:
            logger.warning("任务 #%s 已被新代次接管，旧执行器停止写入/发布", task.id)
            db.session.rollback()
        except Exception as exc:  # noqa: BLE001 兜底数据库连接等意外错误
            logger.exception("执行任务 #%s 异常", task.id)
            db.session.rollback()
            try:
                execution.mark_failed_or_retry(f"处理任务异常中断：{exc}")
            except TaskOwnershipLost:
                logger.warning("任务 #%s 失败收尾前已失去所有权", task.id)
            except Exception:  # noqa: BLE001
                logger.exception("任务 #%s 失败收尾异常", task.id)
                db.session.rollback()
        finally:
            execution.stop()
            db.session.remove()


# ----------------------------------------------------------------------
# 模块级入口：兼容原有调用方
# ----------------------------------------------------------------------
def submit(doc: Document, *, max_attempts: int | None = None) -> IndexTask:
    """把文档原子加入持久化队列，立即返回任务；同一文档不会重复入队。"""
    task, _created = IndexTaskService.enqueue(doc, max_attempts=max_attempts)
    return task


def recover_interrupted(app: Flask) -> dict:
    """兼容旧入口：恢复持久化任务并返回统计。不启动执行器。"""
    with app.app_context():
        return IndexTaskService.recover_after_restart()


def recover_and_start(app: Flask) -> bool:
    """恢复持久化任务并启动唯一执行器；已有执行器或锁被占用时返回 False。"""
    global _worker
    if not Config.INDEX_TASK_WORKER_ENABLED:
        logger.info("INDEX_TASK_WORKER_ENABLED=0，本进程不启动任务执行器")
        return False

    with _worker_guard:
        if _worker is not None and _worker.is_alive():
            logger.warning("索引任务执行器已在运行，忽略重复启动")
            return False
        lease = _ExecutorLease.acquire(app)
        if lease is None:
            logger.error("另一个索引任务执行器持有执行器锁，本进程不启动执行器")
            return False
        try:
            with app.app_context():
                counts = IndexTaskService.recover_after_restart()
            worker = _TaskWorker(app, lease)
            _worker = worker
            worker.start()
            logger.info("索引任务执行器已启动：%s", counts)
            return True
        except Exception:
            lease.release()
            raise


def stop_worker(wait: bool = True, timeout: float = 10.0) -> bool:
    """停止执行器；返回是否已完全停止。未停止时进程退出后由下次启动恢复。"""
    global _worker
    with _worker_guard:
        worker = _worker
    if worker is None:
        return True
    worker.stop()
    if wait:
        worker.join(timeout=timeout)
    stopped = not worker.is_alive()
    if stopped:
        with _worker_guard:
            if _worker is worker:
                _worker = None
    else:
        logger.warning("索引任务执行器仍在处理任务，停止信号已发出；进程退出后按租约恢复")
    return stopped
