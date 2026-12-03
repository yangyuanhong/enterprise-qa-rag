"""T27 AICodeWith 生图任务的持久化状态。

只保存服务端需要的任务状态、上游任务编号、已验证的官方结果 URL、聊天范围哈希和
安全错误码；**不保存提示词、聊天原文、微信身份或结果图片字节**。同一集成凭据下，
同一稳定消息幂等键最多一行，重复请求命中同一行，不会再次创建付费上游任务。
"""
from datetime import datetime

from extensions import BaseModel, db


class IntegrationImageTask(BaseModel):
    """一次私有生图任务；重启后仍可按上游任务编号继续轮询。"""

    __tablename__ = "t_integration_image_task"

    STATUS_SUBMITTING = "submitting"
    STATUS_QUEUED = "queued"
    STATUS_PROCESSING = "processing"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_UNCERTAIN = "uncertain"
    TERMINAL_STATUSES = frozenset({STATUS_COMPLETED, STATUS_FAILED, STATUS_UNCERTAIN})

    id = db.Column(db.Integer, primary_key=True, comment="内部任务ID")
    client_name = db.Column(db.String(64), nullable=False,
                            comment="集成凭据名称（安装隔离）")
    idempotency_key = db.Column(db.String(128), nullable=False,
                                comment="稳定消息幂等键；不含聊天原文")
    chat_scope = db.Column(db.String(64), nullable=False, default="",
                           comment="授权私聊 key 的 SHA-256；任务同聊天绑定")
    recipient_key = db.Column(db.String(160), nullable=False, default="",
                              comment="原始授权私聊 key；只用于同聊天自动投递")
    account_id = db.Column(db.String(64), nullable=False, default="",
                           comment="readerAccountId：完整 reader 账号目录路径的 SHA-256")
    status = db.Column(db.String(20), nullable=False, default=STATUS_SUBMITTING,
                       comment="submitting/queued/processing/completed/failed/uncertain")
    upstream_task_id = db.Column(db.String(128), nullable=False, default="",
                                 comment="AICodeWith 任务编号；不返回给模型")
    result_url = db.Column(db.String(2048), nullable=False, default="",
                           comment="已校验/重写的官方 HTTPS 结果 URL")
    error_code = db.Column(db.String(64), nullable=False, default="",
                           comment="稳定、脱敏的错误码")
    delivery_state = db.Column(db.String(20), nullable=False, default="pending",
                               comment="pending/checking/sending/accepted/unconfirmed/rejected/skipped")
    delivery_id = db.Column(db.String(80), nullable=False, default="",
                            comment="持久投递操作ID；重试不重复提交")
    delivery_error = db.Column(db.String(64), nullable=False, default="",
                               comment="稳定、脱敏的投递结果码")
    delivery_attempted_at = db.Column(db.DateTime, nullable=True,
                                      comment="提交原生发送前的时间")
    delivery_finished_at = db.Column(db.DateTime, nullable=True,
                                     comment="投递终态时间")
    image_state = db.Column(db.String(20), nullable=False, default="pending",
                            comment="pending/preparing/sending/confirmed/unconfirmed/failed/disabled/skipped")
    image_error = db.Column(db.String(64), nullable=False, default="",
                            comment="稳定脱敏图片投递结果码")
    image_path = db.Column(db.String(500), nullable=False, default="",
                           comment="outgoing-images 下的绝对 PNG 路径")
    image_md5 = db.Column(db.String(32), nullable=False, default="",
                          comment="本地 PNG MD5，用于 type-3 回执识别")
    image_size = db.Column(db.Integer, nullable=False, default=0,
                           comment="本地 PNG 字节数")
    image_attempted_at = db.Column(db.DateTime, nullable=True,
                                   comment="SendImgMsg 提交前时间")
    image_finished_at = db.Column(db.DateTime, nullable=True,
                                  comment="图片投递终态时间")
    poll_count = db.Column(db.Integer, nullable=False, default=0,
                           comment="已执行的上游轮询次数")
    last_poll_at = db.Column(db.DateTime, nullable=True, comment="最近上游轮询时间")
    next_poll_at = db.Column(db.DateTime, nullable=False, default=datetime.now,
                             comment="后台下一次轮询时间")
    deadline_at = db.Column(db.DateTime, nullable=False, comment="任务总期限")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now,
                           comment="创建时间")
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now,
                           onupdate=datetime.now, comment="更新时间")
    finished_at = db.Column(db.DateTime, nullable=True, comment="终态时间")

    __table_args__ = (
        db.UniqueConstraint("client_name", "idempotency_key",
                            name="uk_integration_image_idem"),
        db.Index("idx_integration_image_status_next", "status", "next_poll_at"),
        db.Index("idx_integration_image_delivery", "delivery_state"),
        db.Index("idx_integration_image_state", "image_state"),
    )

    def is_terminal(self) -> bool:
        return self.status in self.TERMINAL_STATUSES
