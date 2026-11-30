"""
会话与消息模型：对应 t_chat_session、t_chat_message 表。
"""
from datetime import datetime

from extensions import BaseModel, db


class ChatSession(BaseModel):
    """会话模型，一个用户可以有多个会话，每个会话包含多条消息。"""

    __tablename__ = "t_chat_session"

    id = db.Column(db.Integer, primary_key=True, comment="主键")
    user_id = db.Column(db.Integer, db.ForeignKey("t_user.id", ondelete="CASCADE"),
                        nullable=False, comment="所属用户ID")
    title = db.Column(db.String(100), nullable=False, default="新对话", comment="会话标题")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now, comment="创建时间")
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now,
                           onupdate=datetime.now, comment="最后活跃时间")

    messages = db.relationship("ChatMessage", backref="session", lazy="dynamic",
                               passive_deletes=True, order_by="ChatMessage.id")

    def to_dict(self):
        """转换为字典。"""
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else None,
            "updated_at": self.updated_at.strftime("%Y-%m-%d %H:%M:%S") if self.updated_at else None,
        }


class ChatMessage(BaseModel):
    """消息模型，role 为 user（提问）或 assistant（回答），sources 存放引用片段。

    T07c 起 assistant 消息带有 ``status``：generating 生成中 / completed 完成 /
    failed 失败 / cancelled 取消。旧记录迁移时统一回填为 completed。
    """

    __tablename__ = "t_chat_message"

    STATUS_GENERATING = "generating"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"

    # 只有 completed 的 assistant 回答才是有效答案，可进入下一轮上下文。
    TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED)

    id = db.Column(db.Integer, primary_key=True, comment="主键")
    session_id = db.Column(db.Integer, db.ForeignKey("t_chat_session.id", ondelete="CASCADE"),
                           nullable=False, comment="所属会话ID")
    role = db.Column(db.String(20), nullable=False, comment="user / assistant")
    content = db.Column(db.Text, nullable=False, comment="消息内容")
    sources = db.Column(db.JSON, nullable=True, comment="引用片段")
    status = db.Column(db.String(16), nullable=False, default=STATUS_COMPLETED,
                       comment="generating / completed / failed / cancelled")
    error_msg = db.Column(db.String(500), nullable=False, default="",
                          comment="失败或中断原因，仅 failed / cancelled 使用")
    # T21：语音消息。audio_path 是相对 VOICE_DIR 的文件名（后端生成，不含用户输入），
    # 仅语音轮次的消息非空；audio_mime / audio_duration_ms 供前端播放器展示。
    audio_path = db.Column(db.String(500), nullable=True,
                           comment="语音文件相对 VOICE_DIR 的路径；空表示非语音消息")
    audio_mime = db.Column(db.String(64), nullable=False, default="",
                           comment="语音 MIME 类型，如 audio/wav、audio/mpeg")
    audio_duration_ms = db.Column(db.Integer, nullable=False, default=0,
                                  comment="语音时长（毫秒），0 表示未知")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now, comment="创建时间")

    def to_dict(self):
        """转换为字典。"""
        audio = None
        if self.audio_path:
            audio = {
                # 前端不能直接给 <audio> 带 Authorization 头，播放时用登录态拉取
                # blob（见前端 utils/audio.ts），url 仅作展示与定位。
                "url": f"/api/voice/audio/{self.id}",
                "mime": self.audio_mime or "audio/wav",
                "duration_ms": int(self.audio_duration_ms or 0),
            }
        return {
            "id": self.id,
            "role": self.role,
            "content": self.content,
            "sources": self.sources or [],
            "status": self.status or self.STATUS_COMPLETED,
            "error_msg": self.error_msg or "",
            "audio": audio,
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else None,
        }
