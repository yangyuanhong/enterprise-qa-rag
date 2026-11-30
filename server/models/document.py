"""
文档模型：对应 t_document 表，以及索引版本表 t_document_version。

一个文档可以有多个索引版本，但同一时刻只有一个 active_version_id 对检索可见。
Chroma 中的片段使用稳定的 ver_key（"{doc_id}:v{version_no}"）在候选阶段过滤，
因此新版本写坏或切换失败时，旧版本仍然可以检索。
"""
from datetime import datetime

from extensions import db, BaseModel


class DocumentVersion(BaseModel):
    """一次索引写入的版本记录，是 MySQL 侧的有效版本映射。"""

    __tablename__ = "t_document_version"

    STATUS_WRITING = "writing"  # 正在写入 Chroma，绝不可检索
    STATUS_READY = "ready"  # 片段完整且已校验，可被切换为 active
    STATUS_FAILED = "failed"  # 写入/校验失败，等待按 ver_key 清理残片
    STATUS_RETIRED = "retired"  # 曾是 active，切换后保留，供在途查询和回滚使用

    id = db.Column(db.Integer, primary_key=True, comment="主键")
    doc_id = db.Column(db.Integer, db.ForeignKey("t_document.id", ondelete="CASCADE"),
                       nullable=False, comment="所属文档ID")
    version_no = db.Column(db.Integer, nullable=False, comment="文档内递增版本号，从 1 开始")
    status = db.Column(db.String(16), nullable=False, default=STATUS_WRITING,
                       comment="writing / ready / failed / retired")
    chunk_count = db.Column(db.Integer, nullable=False, default=0,
                            comment="已校验写入 Chroma 的片段数")
    expected_chunk_count = db.Column(db.Integer, nullable=False, default=0,
                                     comment="本版本应写入的片段数")
    error_msg = db.Column(db.String(500), nullable=False, default="", comment="失败原因")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now, comment="创建时间")
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now,
                           onupdate=datetime.now, comment="更新时间")

    __table_args__ = (
        db.UniqueConstraint("doc_id", "version_no", name="uk_doc_version"),
    )

    @property
    def ver_key(self) -> str:
        """Chroma 中的标量复合版本键，格式与 T04a 实测一致。"""
        return f"{self.doc_id}:v{self.version_no}"

    @property
    def is_complete(self) -> bool:
        """只有 ready 且计数相等才算完整；writing/failed 永远不可见。"""
        return (self.status == self.STATUS_READY
                and self.expected_chunk_count > 0
                and self.chunk_count == self.expected_chunk_count)


class Document(BaseModel):
    """文档模型，记录上传文件信息和向量化状态。"""

    __tablename__ = "t_document"

    # 状态常量，便于代码中引用
    STATUS_PENDING = 0  # 排队中，等待后台任务处理
    STATUS_DONE = 1  # 已向量化
    STATUS_FAILED = 2  # 失败
    STATUS_PROCESSING = 3  # 处理中，progress 字段记录当前阶段
    # 未完成的状态，前端据此判断是否需要轮询刷新
    UNFINISHED = (STATUS_PENDING, STATUS_PROCESSING)

    id = db.Column(db.Integer, primary_key=True, comment="主键")
    kb_id = db.Column(db.Integer, db.ForeignKey("t_knowledge_base.id", ondelete="CASCADE"),
                      nullable=False, comment="所属知识库ID")
    file_name = db.Column(db.String(255), nullable=False, comment="原始文件名")
    file_path = db.Column(db.String(500), nullable=False, comment="存储路径（相对 server 目录）")
    file_type = db.Column(db.String(20), nullable=False, comment="文件类型")
    file_size = db.Column(db.Integer, nullable=False, default=0, comment="文件大小（字节）")
    chunk_count = db.Column(db.Integer, nullable=False, default=0, comment="当前有效片段数量")
    status = db.Column(db.SmallInteger, nullable=False, default=0, comment="0 排队中 1 已向量化 2 失败 3 处理中")
    progress = db.Column(db.String(100), nullable=False, default="", comment="处理进度，如“识别图片 3/5”")
    error_msg = db.Column(db.String(500), nullable=False, default="", comment="失败原因")
    uploaded_by = db.Column(db.Integer, nullable=True, comment="上传人ID")
    # 指向 t_document_version.id；不建外键，避免 t_document 与版本表互相引用导致迁移和删除顺序复杂。
    active_version_id = db.Column(db.Integer, nullable=True, comment="当前有效索引版本ID")
    index_generation = db.Column(db.Integer, nullable=False, default=0,
                                 comment="每次成功切换递增，用于读路径复检")
    # 原始文件字节的 SHA-256，用于同一知识库内字节级去重；旧数据留空，不参与去重。
    content_sha256 = db.Column(db.String(64), nullable=False, default="",
                               comment="内容 SHA-256（同一知识库内去重）")
    # 图片文档的 OCR 原始文本（逐行换行），仅在成功索引图片时写入；用于 Weixin 桥接
    # 把识别原文回读给用户（精确重建，绝不通过检索拼凑）。旧数据为 NULL，不参与回读。
    ocr_text = db.Column(db.Text, nullable=True,
                         comment="图片 OCR 原文（仅图片文档写入；旧数据为 NULL）")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now, comment="上传时间")

    __table_args__ = (
        db.Index("idx_document_kb_hash", "kb_id", "content_sha256"),
    )

    versions = db.relationship(
        "DocumentVersion",
        backref=db.backref("document", lazy="joined"),
        cascade="all, delete-orphan",
        order_by="DocumentVersion.version_no",
        lazy="selectin",
    )

    def to_dict(self, task=None):
        """转换为字典，附带知识库名称和可选的最近任务信息。

        :param task: ``IndexTask`` 或 ``None``；传入时把任务状态、尝试次数、
                     进度和失败原因一起返回，避免前端再发一次请求。
        """
        return {
            "id": self.id,
            "kb_id": self.kb_id,
            "kb_name": self.knowledge_base.name if self.knowledge_base else "",
            "file_name": self.file_name,
            "file_type": self.file_type,
            "file_size": self.file_size,
            "chunk_count": self.chunk_count,
            "status": self.status,
            "progress": self.progress,
            "error_msg": self.error_msg,
            "active_version_id": self.active_version_id,
            "index_generation": self.index_generation,
            "content_sha256": self.content_sha256 or "",
            "task": task.to_dict() if task is not None else None,
            "task_id": task.id if task is not None else None,
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else None,
        }
