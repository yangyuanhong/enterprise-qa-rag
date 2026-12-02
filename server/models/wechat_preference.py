"""T22：微信持久偏好（仅显式结构化偏好，不保存聊天或附件内容）。

设计边界：
* 一行只保存一个允许的偏好键（名字/回复语言/回复格式）和有界值；
* 不保存发送者、群、聊天原文、附件、文档片段或任何模型历史；
* ``subject_key`` 是服务端根据“集成安装/绑定账号 + WeChat bot 账号 + 发送者 + 会话范围”
  计算出的 SHA-256，数据库里没有可反查的微信身份明文；
* ``client_name`` 只用于把不同集成安装的偏好隔离开。
"""
from datetime import datetime

from extensions import BaseModel, db


class WechatPreference(BaseModel):
    """一个微信发送者在某个会话范围内的一个允许偏好。"""

    __tablename__ = "t_wechat_preference"

    id = db.Column(db.Integer, primary_key=True, comment="主键")
    client_name = db.Column(db.String(64), nullable=False, comment="集成凭据名称（安装隔离）")
    subject_key = db.Column(db.String(64), nullable=False,
                            comment="安装/账号 + WeChat bot 账号 + 发送者 + 会话范围的 SHA-256")
    pref_key = db.Column(db.String(32), nullable=False,
                         comment="允许的偏好键：name/reply_language/reply_format")
    pref_value = db.Column(db.String(64), nullable=False,
                           comment="已校验、有界的偏好值")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now,
                           comment="创建时间")
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now,
                           onupdate=datetime.now, comment="更新时间")

    __table_args__ = (
        db.UniqueConstraint("client_name", "subject_key", "pref_key",
                            name="uk_wechat_pref_subject_key"),
        db.Index("idx_wechat_pref_subject", "client_name", "subject_key"),
    )

    def to_dict(self) -> dict:
        """只返回偏好本身；不回传 subject_key、客户端名或内部主键。"""
        return {
            "key": self.pref_key,
            "value": self.pref_value,
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S")
            if self.created_at else None,
            "updated_at": self.updated_at.strftime("%Y-%m-%d %H:%M:%S")
            if self.updated_at else None,
        }
