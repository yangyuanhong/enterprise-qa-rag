"""持久化文档索引任务模型，对应 ``t_index_task``。

设计要点：

* ``active_slot`` 只有未完成任务才写 1，任务结束后写 NULL；
  ``UNIQUE(doc_id, active_slot)`` 利用 MySQL/SQLite 允许多个 NULL 的规则，
  在数据库层保证同一文档最多只有一个 queued/running 任务。
* ``generation`` 是执行代次，每次领取（包括租约过期后的接管）加 1。
  worker 只能带着自己的 ``worker_id + generation`` 更新状态；旧代次被拒绝。
* ``lease_expires_at`` 是租约到期时间，心跳会续租；到期后其他执行器可以接管。
* ``attempts`` 是已经领取执行的次数，``max_attempts`` 是自动尝试上限；
  超过上限后任务进入 failed，保留错误供 Web 查看，手工重试会创建新任务。
"""
from datetime import datetime

from extensions import BaseModel, db


class IndexTask(BaseModel):
    """MySQL 中的持久化索引任务。"""

    __tablename__ = "t_index_task"

    STATUS_QUEUED = "queued"
    STATUS_RUNNING = "running"
    STATUS_SUCCEEDED = "succeeded"
    STATUS_FAILED = "failed"

    ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING)
    TERMINAL_STATUSES = (STATUS_SUCCEEDED, STATUS_FAILED)

    id = db.Column(db.Integer, primary_key=True, comment="主键")
    doc_id = db.Column(
        db.Integer,
        db.ForeignKey("t_document.id", ondelete="CASCADE"),
        nullable=False,
        comment="文档ID",
    )
    # 冗余保存知识库ID，方便按任务直接展示；知识库删除仍由文档外键级联。
    kb_id = db.Column(db.Integer, nullable=False, comment="知识库ID")
    status = db.Column(
        db.String(16),
        nullable=False,
        default=STATUS_QUEUED,
        comment="queued / running / succeeded / failed",
    )
    # 未完成任务写 1，结束写 NULL；唯一键保证同文档只有一个活动任务。
    active_slot = db.Column(
        db.SmallInteger,
        nullable=True,
        comment="活动任务槽：1=未完成，NULL=已结束",
    )
    attempts = db.Column(db.Integer, nullable=False, default=0, comment="已领取执行次数")
    max_attempts = db.Column(db.Integer, nullable=False, default=3, comment="自动尝试上限")
    generation = db.Column(db.Integer, nullable=False, default=0, comment="执行代次")
    worker_id = db.Column(db.String(64), nullable=False, default="", comment="当前执行器标识")
    progress = db.Column(db.String(100), nullable=False, default="", comment="当前阶段")
    error_msg = db.Column(db.String(500), nullable=False, default="", comment="最近失败原因")
    queued_at = db.Column(db.DateTime, nullable=False, default=datetime.now, comment="入队时间")
    started_at = db.Column(db.DateTime, nullable=True, comment="首次开始时间")
    finished_at = db.Column(db.DateTime, nullable=True, comment="结束时间")
    lease_expires_at = db.Column(db.DateTime, nullable=True, comment="租约到期时间")
    heartbeat_at = db.Column(db.DateTime, nullable=True, comment="最近心跳时间")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now, comment="创建时间")
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.now,
        onupdate=datetime.now,
        comment="更新时间",
    )

    __table_args__ = (
        db.UniqueConstraint("doc_id", "active_slot", name="uk_doc_active_task"),
        db.CheckConstraint("active_slot IS NULL OR active_slot = 1",
                           name="ck_task_active_slot"),
        db.Index("idx_task_status_lease", "status", "lease_expires_at"),
        db.Index("idx_task_doc_id", "doc_id", "id"),
    )

    @property
    def is_active(self) -> bool:
        """queued/running 才算未完成；终态任务的 active_slot 必须为 NULL。"""
        return self.status in self.ACTIVE_STATUSES

    @property
    def remaining_attempts(self) -> int:
        """还能自动尝试几次（用于 Web 展示，不做调度判断）。"""
        return max(0, int(self.max_attempts or 0) - int(self.attempts or 0))

    @staticmethod
    def _fmt(value: datetime | None) -> str | None:
        return value.strftime("%Y-%m-%d %H:%M:%S") if value else None

    def to_dict(self) -> dict:
        """返回 Web/集成层可直接序列化的任务信息，不包含任何连接凭据。"""
        return {
            "id": self.id,
            "doc_id": self.doc_id,
            "kb_id": self.kb_id,
            "status": self.status,
            "is_active": self.is_active,
            "attempts": int(self.attempts or 0),
            "max_attempts": int(self.max_attempts or 0),
            "remaining_attempts": self.remaining_attempts,
            "generation": int(self.generation or 0),
            "worker_id": self.worker_id or "",
            "progress": self.progress or "",
            "error_msg": self.error_msg or "",
            "queued_at": self._fmt(self.queued_at),
            "started_at": self._fmt(self.started_at),
            "finished_at": self._fmt(self.finished_at),
            "lease_expires_at": self._fmt(self.lease_expires_at),
            "heartbeat_at": self._fmt(self.heartbeat_at),
        }
