"""T09/T11 集成接口的持久化记录。

* ``IntegrationUpload``：受控上传接口的暂存文件，返回给 MCP 的 upload_id。
  导入成功后写 consumed_doc_id 并删除暂存文件；MCP 不直接接触本地路径。
* ``IntegrationImport``：导入幂等键与文档/任务的映射。客户端的稳定来源消息 ID
  由 MCP 组合成 idempotency_key，重复投递命中同一行时不再创建文档。
  ``file_hash`` 只用于提示“曾导入过相同内容”，不能单独作为去重依据。

两张表都不保存明文 token；token 只存在于集成凭据文件（且只存 SHA-256）。
"""
from datetime import datetime

from extensions import BaseModel, db


class IntegrationUpload(BaseModel):
    """受控上传暂存记录，主键是随机 UUID，不含本地绝对路径。"""

    __tablename__ = "t_integration_upload"

    id = db.Column(db.String(32), primary_key=True, comment="upload_id（UUID hex）")
    client_name = db.Column(db.String(64), nullable=False, comment="集成凭据名称")
    user_id = db.Column(db.Integer, nullable=False, comment="绑定的用户ID")
    file_name = db.Column(db.String(255), nullable=False, comment="原始文件名")
    file_path = db.Column(db.String(500), nullable=False,
                          comment="暂存路径（相对 server 目录）")
    file_type = db.Column(db.String(20), nullable=False, comment="扩展名")
    file_size = db.Column(db.Integer, nullable=False, default=0, comment="字节数")
    content_sha256 = db.Column(db.String(64), nullable=False, default="",
                               comment="内容 SHA-256，仅作提示")
    consumed_doc_id = db.Column(db.Integer, nullable=True,
                                comment="已导入生成的文档ID；NULL 表示未消费")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now,
                           comment="创建时间")

    def to_dict(self) -> dict:
        """返回给集成调用方的字段，不包含 file_path。"""
        return {
            "upload_id": self.id,
            "file_name": self.file_name,
            "file_type": self.file_type,
            "file_size": int(self.file_size or 0),
            "content_sha256": self.content_sha256,
            "consumed": self.consumed_doc_id is not None,
            "doc_id": self.consumed_doc_id,
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S")
            if self.created_at else None,
        }


class IntegrationImport(BaseModel):
    """一次集成导入的幂等记录。"""

    __tablename__ = "t_integration_import"

    id = db.Column(db.Integer, primary_key=True, comment="主键")
    client_name = db.Column(db.String(64), nullable=False, comment="集成凭据名称")
    idempotency_key = db.Column(db.String(200), nullable=True,
                                comment="稳定幂等键；NULL 表示调用方未提供")
    source = db.Column(db.String(32), nullable=False, default="",
                       comment="来源标识，如 hermes")
    source_message_id = db.Column(db.String(128), nullable=False, default="",
                                  comment="来源消息ID")
    upload_id = db.Column(db.String(32), nullable=False, default="",
                          comment="受控上传 upload_id；inbox 导入为空")
    doc_id = db.Column(db.Integer, nullable=True, comment="生成的文档ID")
    task_id = db.Column(db.Integer, nullable=True, comment="生成的索引任务ID")
    file_hash = db.Column(db.String(64), nullable=False, default="",
                          comment="文件内容 SHA-256，仅作相同内容提示")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now,
                           comment="创建时间")

    __table_args__ = (
        db.UniqueConstraint("client_name", "idempotency_key",
                            name="uk_integration_client_idem"),
        db.Index("idx_integration_file_hash", "file_hash"),
        db.Index("idx_integration_doc_id", "doc_id"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "client_name": self.client_name,
            "idempotency_key": self.idempotency_key,
            "source": self.source,
            "source_message_id": self.source_message_id,
            "upload_id": self.upload_id,
            "doc_id": self.doc_id,
            "task_id": self.task_id,
            "file_hash": self.file_hash,
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S")
            if self.created_at else None,
        }
