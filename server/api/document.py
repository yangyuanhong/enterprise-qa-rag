"""
文档管理接口（仅管理员）：分页查询、上传并向量化、删除、重建索引。
"""
from flask import Blueprint, g, request
from flask_sqlalchemy import pagination

from config import Config
from extensions import db
from models import Document, KnowledgeBase
from services.document_service import DocumentService
from services.index_task import IndexTaskService
from services.task_errors import QueueFullError, TaskError
from utils.decorators import admin_required
from utils.response import clamp_page, error, escape_like, page_data, success

document_bp = Blueprint('document', __name__)

_MAINTENANCE_MESSAGE = "系统维护中，暂停上传、删除和重建，请稍后再试"


def _maintenance_block():
    """维护模式下阻止新的写入操作；停机备份时由部署层设置 MAINTENANCE_MODE。"""
    if Config.MAINTENANCE_MODE:
        return error(_MAINTENANCE_MESSAGE, code=503, http_status=503)
    return None


@document_bp.get("")
@admin_required
def list_documents():
    """
    分页查询文档。

    查询参数：page、size、kb_id（按知识库筛选）、keyword（按文件名搜索）
    """

    page = request.args.get("page", 1, type=int)
    size = request.args.get("size", 10, type=int)
    kb_id = request.args.get("kb_id", type=int)
    keyword = (request.args.get("keyword") or "").strip()

    page, size = clamp_page(page, size, default_size=10,
                            max_size=Config.LIST_MAX_PAGE_SIZE)

    query = Document.query
    if kb_id:
        query = query.filter_by(kb_id=kb_id)
    if keyword:
        # %、_ 转义后再模糊匹配，避免通配符被当作查询语义扩大结果集。
        query = query.filter(
            Document.file_name.like(f"%{escape_like(keyword)}%", escape="\\"))
    pagination = query.order_by(Document.id.desc()).paginate(page=page, per_page=size, error_out=False)
    # 最近任务与文档列表一起返回，Web 可直接显示任务状态、尝试次数和失败原因。
    tasks = IndexTaskService.latest_for_docs([doc.id for doc in pagination.items])
    return success(page_data(
        [doc.to_dict(task=tasks.get(doc.id)) for doc in pagination.items],
        pagination.total, page, size))


@document_bp.post("/upload")
@admin_required
def upload_document():
    """
    上传文档：保存文件后加入后台处理队列并立即返回，解析和向量化在后台执行。

    表单字段：file 文件，kb_id 知识库ID
    """
    blocked = _maintenance_block()
    if blocked:
        return blocked
    file = request.files.get("file")
    kb_id = request.form.get("kb_id", type=int)
    if file is None or not file.filename:
        return error("请选择文件")
    if not DocumentService.allowed_file(file.filename):
        return error(DocumentService.unsupported_type_message())
    if not kb_id or db.session.get(KnowledgeBase, kb_id) is None:
        return error("请选择正确的知识库")
    try:
        doc, created = DocumentService.dedup_or_save(file, kb_id, g.current_user.id)
    except TaskError as exc:
        return error(str(exc))
    if not created:
        # 相同内容已在同一知识库内（已索引或排队/处理中）：复用已有文档，不重复 OCR。
        task = IndexTaskService.latest_for_docs([doc.id]).get(doc.id)
        data = doc.to_dict(task=task)
        data["deduplicated"] = True
        return success(data, f"检测到相同内容的文档，已复用已有文档（#{doc.id}），未重复入库")
    try:
        task, _created = IndexTaskService.enqueue(doc)
    except QueueFullError as exc:
        # 文件已保存，保留文档和明确失败原因，用户可在队列空闲后重试。
        IndexTaskService.mark_enqueue_failed(doc, str(exc))
        return error(str(exc))
    except TaskError as exc:
        # 入队锁超时等业务错误：同样保留文档并给出可重试原因。
        IndexTaskService.mark_enqueue_failed(doc, str(exc))
        return error(str(exc))
    data = doc.to_dict(task=task)
    data["deduplicated"] = False
    return success(data,
                   f"上传成功，已加入处理队列（任务 #{task.id}），可在列表中查看进度")


@document_bp.post("/<int:doc_id>/reindex")
@admin_required
def reindex_document(doc_id):
    """重新向量化文档（例如更换嵌入模型或调整切分参数后），加入后台队列后立即返回。"""
    blocked = _maintenance_block()
    if blocked:
        return blocked
    doc = db.session.get(Document, doc_id)
    if doc is None:
        return error("文档不存在")
    # 只有持久化任务才算“正在处理”。init.sql/旧数据里可能有 pending 但没有任务的
    # 文档，必须允许手工重建，否则全新初始化后示例文档永远无法入库。
    existing = IndexTaskService.active_for_doc(doc.id)
    if existing is not None:
        return error(f"文档正在处理中（任务 #{existing.id}），请等待处理完成")
    try:
        task, _created = IndexTaskService.enqueue(doc)
    except QueueFullError as exc:
        return error(str(exc))
    except TaskError as exc:
        return error(str(exc))
    return success(doc.to_dict(task=task),
                   f"已加入处理队列（任务 #{task.id}），可查看尝试次数和进度")


@document_bp.delete("/<int:doc_id>")
@admin_required
def delete_document(doc_id):
    """删除文档及其向量。"""
    blocked = _maintenance_block()
    if blocked:
        return blocked
    doc = db.session.get(Document, doc_id)
    if doc is None:
        return error("文档不存在")
    # 处理中删除会和执行器冲突：任务可能在删除后又把向量写回向量库。
    # 只有活动任务会阻止删除；没有任务的 pending/processing 文档可以清理。
    existing = IndexTaskService.active_for_doc(doc.id)
    if existing is not None:
        return error(f"文档有未完成任务 #{existing.id}，请等待处理完成后再删除")
    DocumentService.delete_document(doc)
    return success(msg="删除成功")
