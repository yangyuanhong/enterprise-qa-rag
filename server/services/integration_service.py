"""T09 内部集成业务服务：复用 Web 的文档、任务、检索和问答服务。

边界：
* 身份来自集成凭据绑定用户，请求体里的 user_id/username 一律忽略；
* 所有知识库/文档/片段访问先做服务端 kb 范围检查；
* 导入只入队，不启动第二个执行器，也不等待解析完成；
* 受控上传和可信收件目录由本服务解析路径，集成调用方不直接读取任意本地文件。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from pathlib import Path

from werkzeug.datastructures import FileStorage
from sqlalchemy import func

from config import BASE_DIR, Config
from extensions import db
from models import (
    ChatSession,
    Document,
    DocumentVersion,
    IndexTask,
    IntegrationImport,
    IntegrationUpload,
    KnowledgeBase,
)
from services.agent_service import AgentService
from services.document_service import DocumentService
from services.evidence import filter_evidence, is_answer_evidence
from services.index_task import IndexTaskService
from services.index_version_service import IndexVersionService
from services.integration_auth import IntegrationPrincipal
from services.resource_scheduler import INDEX_TYPES, ResourceScheduler
from services.retrieval_service import MAX_LIMIT, RetrievalService
from services.task_errors import QueueFullError, TaskError
from services.vector_store import VectorStore

logger = logging.getLogger(__name__)

UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
CHUNK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]*$")
# Windows 盘符、UNC/设备路径、URL scheme 和父目录穿越都不允许作为 inbox 标识。
UNSAFE_INBOX_RE = re.compile(r"^(?:[A-Za-z]:|\\\\|//)|://|^\\\\\?\\")
MAX_IDEMPOTENCY_LEN = 200
MAX_QUESTION_LEN = 1000
MAX_SEARCH_QUERY_LEN = 1000
MAX_FILE_NAME_LEN = 255
# 文档摘录只用于“总结/概括”这类宽问题；输出必须保持有界，不能变成全文导出。
MAX_DOCUMENT_EXCERPTS = 8
MAX_EXCERPT_CHARS = 800


class IntegrationError(RuntimeError):
    """可映射为稳定 error_code 的业务错误。"""

    def __init__(self, message: str, error_code: str, http_status: int = 400,
                 extra: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.http_status = http_status
        self.extra = extra or {}


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _sha256_storage(storage: FileStorage) -> str:
    stream = storage.stream
    try:
        stream.seek(0)
    except Exception as exc:  # noqa: BLE001 无法回绕的流不能安全重复读取
        raise IntegrationError("无法读取上传文件", "invalid_request") from exc
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    stream.seek(0)
    return digest.hexdigest()


def _storage_size(storage: FileStorage) -> int:
    stream = storage.stream
    try:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(0)
        return int(size)
    except Exception as exc:  # noqa: BLE001
        raise IntegrationError("无法读取上传文件大小", "invalid_request") from exc


def _relative_to_server(path: Path) -> str:
    return os.path.relpath(str(path), BASE_DIR).replace("\\", "/")


def _abs_server_path(value: str) -> Path:
    path = Path(value)
    return path.resolve() if path.is_absolute() else (Path(BASE_DIR) / path).resolve()


class IntegrationService:
    """集成 API 的业务实现；API 只做参数解析和错误映射。"""

    # ------------------------------------------------------------------
    # 知识库 / 文档 / 任务
    # ------------------------------------------------------------------
    @staticmethod
    def list_knowledge(principal: IntegrationPrincipal) -> list[dict]:
        rows = (KnowledgeBase.query
                .filter(KnowledgeBase.id.in_(principal.kb_ids))
                .order_by(KnowledgeBase.id).all())
        return [kb.to_dict() for kb in rows]

    @staticmethod
    def _scope_document(principal: IntegrationPrincipal, doc_id: int) -> Document:
        doc = db.session.get(Document, doc_id)
        if doc is None:
            raise IntegrationError("文档不存在", "not_found", 404)
        if not principal.allows_kb(doc.kb_id):
            raise IntegrationError("文档不在该集成凭据授权的知识库内",
                                   "scope_denied", 403)
        return doc

    @classmethod
    def list_documents(cls, principal: IntegrationPrincipal, *, page: int = 1,
                       size: int = 10, kb_id: int | None = None,
                       keyword: str = "") -> dict:
        page = max(1, int(page or 1))
        max_size = max(1, int(Config.INTEGRATION_MAX_PAGE_SIZE or 50))
        size = min(max_size, max(1, int(size or 10)))
        if kb_id is not None:
            if isinstance(kb_id, bool) or not isinstance(kb_id, int) or kb_id <= 0:
                raise IntegrationError("知识库ID必须是正整数", "invalid_request")
            if not principal.allows_kb(kb_id):
                raise IntegrationError("知识库不在该集成凭据授权范围内",
                                       "scope_denied", 403)
            query = Document.query.filter_by(kb_id=kb_id)
        else:
            query = Document.query.filter(Document.kb_id.in_(principal.kb_ids))
        keyword = (keyword or "").strip()
        if keyword:
            if len(keyword) > 100:
                raise IntegrationError("文件名筛选不能超过 100 字", "invalid_request")
            query = query.filter(Document.file_name.like("%" + keyword + "%"))
        pagination = query.order_by(Document.id.desc()).paginate(
            page=page, per_page=size, error_out=False)
        tasks = IndexTaskService.latest_for_docs([d.id for d in pagination.items])
        return {
            "list": [d.to_dict(task=tasks.get(d.id)) for d in pagination.items],
            "total": pagination.total,
            "page": page,
            "size": size,
        }

    @classmethod
    def document_status(cls, principal: IntegrationPrincipal, doc_id: int) -> dict:
        doc = cls._scope_document(principal, doc_id)
        task = IndexTaskService.latest_for_docs([doc.id]).get(doc.id)
        return {
            "document": doc.to_dict(task=task),
            "task": task.to_dict() if task is not None else None,
            "status_name": {
                Document.STATUS_PENDING: "queued",
                Document.STATUS_DONE: "indexed",
                Document.STATUS_FAILED: "failed",
                Document.STATUS_PROCESSING: "processing",
            }.get(doc.status, str(doc.status)),
        }

    @classmethod
    def task_status(cls, principal: IntegrationPrincipal, task_id: int) -> dict:
        task = db.session.get(IndexTask, task_id)
        if task is None:
            raise IntegrationError("任务不存在", "not_found", 404)
        doc = cls._scope_document(principal, task.doc_id)
        return {
            "task": task.to_dict(),
            "document": doc.to_dict(),
            "status_name": {
                Document.STATUS_PENDING: "queued",
                Document.STATUS_DONE: "indexed",
                Document.STATUS_FAILED: "failed",
                Document.STATUS_PROCESSING: "processing",
            }.get(doc.status, str(doc.status)),
        }

    # ------------------------------------------------------------------
    # 图片 OCR 原文回读（Weixin 桥接）
    # ------------------------------------------------------------------
    @classmethod
    def document_ocr(cls, principal: IntegrationPrincipal, doc_id: int) -> dict:
        """按文档回读 OCR 原文（有界、授权、精确重建，绝不通过检索拼凑）。

        ``ocr_status`` 是稳定分类，供桥接侧映射为固定中文文案：
        ``available`` / ``empty`` / ``invalid_image`` / ``infrastructure`` /
        ``failed`` / ``pending`` / ``unavailable`` / ``not_image``。
        """
        from services import ocr_service

        doc = cls._scope_document(principal, doc_id)
        file_type = (doc.file_type or "").lower()
        if file_type not in ocr_service.IMAGE_EXTENSIONS:
            return {
                "doc_id": doc.id,
                "kb_id": doc.kb_id,
                "file_name": doc.file_name,
                "file_type": file_type,
                "document_status": doc.status,
                "ocr_status": "not_image",
                "text": "",
                "truncated": False,
            }

        if doc.status == Document.STATUS_DONE:
            raw = doc.ocr_text or ""
            stored = raw.strip()
            if stored:
                return {
                    "doc_id": doc.id,
                    "kb_id": doc.kb_id,
                    "file_name": doc.file_name,
                    "file_type": file_type,
                    "document_status": doc.status,
                    "ocr_status": "available",
                    "text": stored[:Config.OCR_TEXT_MAX_CHARS],
                    "truncated": len(raw) >= Config.OCR_TEXT_MAX_CHARS,
                }
            # 已索引但未保存 OCR 原文：旧数据（T20 之前入库），无法精确回读。
            return {
                "doc_id": doc.id,
                "kb_id": doc.kb_id,
                "file_name": doc.file_name,
                "file_type": file_type,
                "document_status": doc.status,
                "ocr_status": "unavailable",
                "text": "",
                "truncated": False,
            }

        if doc.status in Document.UNFINISHED:
            return {
                "doc_id": doc.id,
                "kb_id": doc.kb_id,
                "file_name": doc.file_name,
                "file_type": file_type,
                "document_status": doc.status,
                "ocr_status": "pending",
                "text": "",
                "truncated": False,
            }

        # 失败：按稳定文案分类，把"没有文字/图片损坏/引擎故障"区分开。
        ocr_status = ocr_service.classify_ocr_error(doc.error_msg)
        if ocr_status == ocr_service.OCR_STATUS_OTHER:
            # 对外契约只暴露 failed；未知文案不能变成桥接侧不认识的 other 而一直轮询。
            ocr_status = "failed"
        return {
            "doc_id": doc.id,
            "kb_id": doc.kb_id,
            "file_name": doc.file_name,
            "file_type": file_type,
            "document_status": doc.status,
            "ocr_status": ocr_status,
            "text": "",
            "truncated": False,
        }

    # ------------------------------------------------------------------
    # 共享 GPU/资源准入
    # ------------------------------------------------------------------
    @classmethod
    def resource_status(cls, principal: IntegrationPrincipal,
                        kb_id: int | None = None) -> dict:
        """Authorized image/PDF processing state plus the exclusive scheduler status.

        Only task metadata and progress copy leave the backend; no filenames, OCR text or
        credentials are exposed. A bridge uses this to decide whether to queue a local-model
        turn or answer truthfully while the just-uploaded document is still processing.
        """
        if kb_id is not None:
            if isinstance(kb_id, bool) or not isinstance(kb_id, int) or kb_id <= 0:
                raise IntegrationError("知识库ID必须是正整数", "invalid_request")
            if not principal.allows_kb(kb_id):
                raise IntegrationError("知识库不在该集成凭据授权范围内",
                                       "scope_denied", 403)
            kb_ids = [kb_id]
        else:
            kb_ids = list(principal.kb_ids)
        rows = (db.session.query(IndexTask, Document)
                .join(Document, Document.id == IndexTask.doc_id)
                .filter(
                    IndexTask.status.in_(IndexTask.ACTIVE_STATUSES),
                    Document.kb_id.in_(kb_ids),
                    func.lower(Document.file_type).in_(tuple(sorted(INDEX_TYPES))),
                )
                .order_by(IndexTask.id)
                .all())
        indexing = []
        for task, doc in rows:
            progress = (task.progress or doc.progress or
                        ("排队中" if task.status == IndexTask.STATUS_QUEUED else "处理中"))
            indexing.append({
                "doc_id": int(doc.id),
                "task_id": int(task.id),
                "status": str(task.status),
                "file_type": str(doc.file_type or "").lower(),
                "progress": str(progress)[:100],
            })
        return {
            "kb_id": kb_id,
            "indexing": indexing,
            "queue": {"active": len(indexing)},
            "scheduler": ResourceScheduler.status(),
        }

    # ------------------------------------------------------------------
    # 检索与片段读取
    # ------------------------------------------------------------------
    @staticmethod
    def resolve_search_scope(principal: IntegrationPrincipal, kb_id: int | None,
                             doc_ids: list[int] | None) -> tuple[int | None, list[int] | None]:
        """校验知识库/文档范围；多个知识库时要求显式 kb_id，避免隐式扩大范围。"""
        if kb_id is not None:
            if isinstance(kb_id, bool) or not isinstance(kb_id, int) or kb_id <= 0:
                raise IntegrationError("知识库ID必须是正整数", "invalid_request")
            if not principal.allows_kb(kb_id):
                raise IntegrationError("知识库不在该集成凭据授权范围内",
                                       "scope_denied", 403)
        if doc_ids is not None:
            for doc_id in doc_ids:
                doc = db.session.get(Document, doc_id)
                if doc is None:
                    raise IntegrationError(f"文档 {doc_id} 不存在", "not_found", 404)
                if not principal.allows_kb(doc.kb_id):
                    raise IntegrationError(f"文档 {doc_id} 不在授权范围内",
                                           "scope_denied", 403)
        if kb_id is None and doc_ids is None:
            if len(principal.kb_ids) == 1:
                kb_id = principal.kb_ids[0]
            else:
                raise IntegrationError(
                    "该凭据授权多个知识库，检索时必须指定 kb_id",
                    "kb_required", 400)
        return kb_id, doc_ids

    @classmethod
    def search(cls, principal: IntegrationPrincipal, query: str,
               kb_id: int | None = None, doc_ids: list[int] | None = None,
               limit: int | None = None) -> dict:
        query = (query or "").strip()
        if not query:
            raise IntegrationError("检索内容不能为空", "invalid_request")
        if len(query) > MAX_SEARCH_QUERY_LEN:
            raise IntegrationError(
                f"检索内容不能超过 {MAX_SEARCH_QUERY_LEN} 字", "invalid_request")
        try:
            normalized_doc_ids = RetrievalService.normalize_doc_ids(doc_ids)
            normalized_limit = RetrievalService.normalize_limit(limit)
        except ValueError as exc:
            raise IntegrationError(str(exc), "invalid_request") from exc
        kb_id, normalized_doc_ids = cls.resolve_search_scope(
            principal, kb_id, normalized_doc_ids)
        hits = RetrievalService.search(
            query, kb_id=kb_id, doc_ids=normalized_doc_ids,
            limit=normalized_limit)
        # Integration callers use these rows as answer evidence.  A TOC/heading
        # chunk is not evidence even when it scores well, so drop it after scoped
        # retrieval and before the result limit is applied by the caller.
        evidence_hits = [
            hit for hit in hits
            if is_answer_evidence(hit.content, hit.section)
        ]
        return {
            "query": query,
            "kb_id": kb_id,
            "doc_ids": normalized_doc_ids or [],
            "limit": normalized_limit,
            "max_limit": MAX_LIMIT,
            "rerank_enabled": RetrievalService.rerank_enabled(),
            "results": [hit.to_dict() for hit in evidence_hits],
        }

    @classmethod
    def chunk_get(cls, principal: IntegrationPrincipal, chunk_id: str) -> dict:
        chunk_id = (chunk_id or "").strip()
        if not chunk_id or len(chunk_id) > 200 or not CHUNK_ID_RE.match(chunk_id):
            raise IntegrationError("片段ID格式不合法", "invalid_request")
        row = VectorStore.get_chunk(chunk_id)
        if row is None:
            raise IntegrationError("片段不存在", "not_found", 404)
        metadata = row.get("metadata") or {}
        raw_doc_id = metadata.get("doc_id")
        raw_kb_id = metadata.get("kb_id")
        try:
            doc_id = int(raw_doc_id)
            kb_id = int(raw_kb_id)
        except (TypeError, ValueError) as exc:
            raise IntegrationError("片段缺少有效归属信息", "not_found", 404) from exc
        if not principal.allows_kb(kb_id):
            raise IntegrationError("片段不在该集成凭据授权的知识库内",
                                   "scope_denied", 403)
        doc = db.session.get(Document, doc_id)
        if doc is None or doc.kb_id != kb_id:
            raise IntegrationError("片段对应文档不存在", "not_found", 404)
        version_row = (db.session.get(DocumentVersion, doc.active_version_id)
                       if doc.active_version_id else None)
        raw_version = metadata.get("version")
        try:
            version_no = int(raw_version)
        except (TypeError, ValueError):
            version_no = None
        if (version_row is None or not version_row.is_complete
                or version_row.version_no != version_no
                or metadata.get("ver_key") != version_row.ver_key):
            # 非 active/失效版本的残片不通过 chunk_get 暴露。
            raise IntegrationError("片段不是当前有效索引版本", "not_found", 404)
        result = {
            "chunk_id": chunk_id,
            "doc_id": doc_id,
            "kb_id": kb_id,
            "file_name": metadata.get("file_name") or doc.file_name,
            "section": metadata.get("section") or "",
            "content": row.get("content") or "",
            "version": version_no,
            "active_version": version_row.version_no,
            "score": None,
            "score_type": "stored",
        }
        page = metadata.get("page", metadata.get("page_number"))
        if page not in (None, ""):
            result["page"] = page
        return result

    # ------------------------------------------------------------------
    # 宽问题的文档级摘录（不经过相似度阈值）
    # ------------------------------------------------------------------
    @staticmethod
    def _sample_seq_indices(total: int, limit: int) -> list[int]:
        """在完整版本内均匀取样，保证摘要能覆盖开头、中段和结尾。"""
        total = int(total)
        limit = max(1, int(limit))
        if total <= 0:
            return []
        if limit >= total:
            return list(range(total))
        if limit == 1:
            return [0]
        step = (total - 1) / (limit - 1)
        indices: list[int] = []
        for position in range(limit):
            index = int(round(position * step))
            if index not in indices:
                indices.append(index)
        return indices

    @classmethod
    def document_excerpts(cls, principal: IntegrationPrincipal, doc_id: int,
                          limit: int = 6) -> dict:
        """读取一个已授权文档当前有效版本的有界摘录。

        宽泛的“总结一下这份简历”通常无法通过 rerank 阈值，即使文档有完整片段也会
        返回空结果。这里不做相似度猜测，只在调用方明确请求文档级摘录时，从同一个
        doc_id 的 active 版本按 seq 均匀取样；每个片段都再次校验 doc_id/ver_key，
        因此不可能读到别的文档。分页/长度均有上限。
        """
        if isinstance(limit, bool) or not isinstance(limit, int):
            limit = 6
        limit = max(1, min(MAX_DOCUMENT_EXCERPTS, limit))
        doc = cls._scope_document(principal, doc_id)
        status_name = {
            Document.STATUS_PENDING: "queued",
            Document.STATUS_DONE: "indexed",
            Document.STATUS_FAILED: "failed",
            Document.STATUS_PROCESSING: "processing",
        }.get(doc.status, str(doc.status))
        base = {
            "doc_id": int(doc.id),
            "kb_id": int(doc.kb_id),
            "file_name": doc.file_name,
            "document_status": doc.status,
            "status_name": status_name,
            "active_version": None,
            "chunk_count": 0,
            "excerpts": [],
            "truncated": False,
        }
        if doc.status != Document.STATUS_DONE or not doc.active_version_id:
            return base
        version = db.session.get(DocumentVersion, doc.active_version_id)
        if version is None or not version.is_complete:
            return base
        version_no = int(version.version_no)
        total = int(version.expected_chunk_count or 0)
        seqs = cls._sample_seq_indices(total, limit)
        chunk_ids = [
            IndexVersionService.stable_chunk_id(int(doc.id), version_no, seq)
            for seq in seqs
        ]
        rows = VectorStore.get_chunks(chunk_ids)
        excerpts: list[dict] = []
        for seq, chunk_id in zip(seqs, chunk_ids):
            row = rows.get(chunk_id) or {}
            metadata = row.get("metadata") or {}
            try:
                row_doc_id = int(metadata.get("doc_id"))
            except (TypeError, ValueError):
                continue
            if row_doc_id != int(doc.id):
                continue
            if metadata.get("ver_key") != version.ver_key:
                continue
            if str(metadata.get("chunk_id") or "") != chunk_id:
                continue
            content = str(row.get("content") or "")[:MAX_EXCERPT_CHARS]
            if not content.strip():
                continue
            item = {
                "chunk_id": chunk_id,
                "doc_id": int(doc.id),
                "section": str(metadata.get("section") or "")[:200],
                "content": content,
                "seq": seq,
            }
            page = metadata.get("page", metadata.get("page_number"))
            if page not in (None, ""):
                item["page"] = page
            excerpts.append(item)

        # A sampled TOC/heading row is not source text for a summary.  Filter after
        # the same-document/version checks so this can never widen the scope.
        excerpts = filter_evidence(excerpts)

        # 读取期间 active 指针可能已切换；旧版本片段不能冒充当前文档的原文。
        try:
            db.session.refresh(doc)
            db.session.refresh(version)
        except Exception:  # noqa: BLE001 - 版本被删除/连接中断时宁可返回空摘录
            db.session.rollback()
            return base
        if doc.active_version_id != version.id or not version.is_complete:
            return base
        base.update({
            "active_version": version_no,
            "chunk_count": total,
            "excerpts": excerpts,
            "truncated": len(seqs) < total,
        })
        return base

    @classmethod
    def _document_chunk_rows(cls, principal, doc_id, *, limit=2048, chunk_ids=None):
        """Read a bounded active-version snapshot and validate every returned row."""
        doc = cls._scope_document(principal, doc_id)
        if doc.status != Document.STATUS_DONE or not doc.active_version_id:
            return []
        version = db.session.get(DocumentVersion, doc.active_version_id)
        if version is None or not version.is_complete:
            return []
        total = int(version.expected_chunk_count or 0)
        if chunk_ids is None:
            count = min(total, max(1, min(int(limit), 2048)))
            ids = [IndexVersionService.stable_chunk_id(doc_id, version.version_no, seq)
                   for seq in range(count)]
            rows = {key: {"metadata": value}
                    for key, value in VectorStore.get_chunk_metadata(ids).items()}
        else:
            if not isinstance(chunk_ids, (list, tuple)) or len(chunk_ids) > 8:
                raise IntegrationError("片段数量不能超过8", "invalid_request")
            ids = list(dict.fromkeys(chunk_ids))
            for key in ids:
                match = re.fullmatch(rf"{doc_id}:v{version.version_no}:c(\d+)", str(key))
                if not match or int(match[1]) >= total:
                    raise IntegrationError("片段不在当前文档版本内", "scope_denied", 403)
            rows = VectorStore.get_chunks(ids)
        validated = []
        for key in ids:
            row = rows.get(key) or {}
            meta = row.get("metadata") or {}
            if (str(meta.get("doc_id")) != str(doc_id) or meta.get("ver_key") != version.ver_key
                    or meta.get("chunk_id") != key):
                continue
            item = {"chunk_id": key, "seq": int(key.rsplit(":c", 1)[1]),
                    "section": str(meta.get("section") or "")[:200],
                    "page": meta.get("page", meta.get("page_number", ""))}
            if chunk_ids is not None:
                item.update(doc_id=doc_id, content=str(row.get("content") or "")[:400])
            validated.append(item)
        try:
            db.session.refresh(doc)
            db.session.refresh(version)
        except Exception:
            db.session.rollback()
            return []
        if (doc.active_version_id != version.id or not version.is_complete
                or doc.status != Document.STATUS_DONE or not principal.allows_kb(doc.kb_id)):
            return []
        return validated

    @classmethod
    def document_chunk_index(cls, principal, doc_id: int, limit: int = 2048) -> list[dict]:
        """Authorized metadata-only index of the active document version."""
        return cls._document_chunk_rows(principal, doc_id, limit=limit)

    @classmethod
    def document_chunk_contents(cls, principal, doc_id: int, chunk_ids: list[str]) -> list[dict]:
        """Read content for at most eight explicitly selected active-version chunks."""
        return cls._document_chunk_rows(principal, doc_id, chunk_ids=chunk_ids)

    # ------------------------------------------------------------------
    # 导入 / 受控上传 / 可信收件目录
    # ------------------------------------------------------------------
    @staticmethod
    def _normalized_idempotency(explicit: str | None, source: str | None,
                                source_message_id: str | None) -> tuple[str | None, str]:
        explicit = (explicit or "").strip()
        source = (source or "").strip()
        message_id = (source_message_id or "").strip()
        if explicit:
            key, origin = explicit, "explicit"
        elif source or message_id:
            if not (source and message_id):
                raise IntegrationError(
                    "source 和 source_message_id 必须同时提供",
                    "invalid_request")
            key, origin = f"{source}:{message_id}", "source_message"
        else:
            return None, "none"
        if len(key) > MAX_IDEMPOTENCY_LEN:
            raise IntegrationError(
                f"idempotency_key 不能超过 {MAX_IDEMPOTENCY_LEN} 字",
                "invalid_request")
        return key, origin

    @staticmethod
    def _dedupe_response(existing: IntegrationImport, file_hash: str) -> dict:
        doc = db.session.get(Document, existing.doc_id) if existing.doc_id else None
        if doc is None:
            # 文档已被删除时不复活旧文档，也不静默新建；调用方应换键或明确重传。
            raise IntegrationError(
                "该幂等键对应的文档已被删除，请使用新的幂等键重新导入",
                "previous_import_deleted", 409)
        task = db.session.get(IndexTask, existing.task_id) if existing.task_id else None
        warnings = []
        if existing.file_hash and file_hash and existing.file_hash != file_hash:
            warnings.append(
                "idempotency_key_reused_with_different_content: "
                "同一幂等键收到不同内容，已保留首次导入，未创建新文档")
        return {
            "doc_id": doc.id,
            "task_id": task.id if task is not None else existing.task_id,
            "status": task.status if task is not None else "unknown",
            "document_status": doc.status,
            "file_name": doc.file_name,
            "file_type": doc.file_type,
            "file_size": int(doc.file_size or 0),
            "kb_id": doc.kb_id,
            "deduplicated": True,
            "idempotency_key": existing.idempotency_key,
            "idempotency_source": "idempotency_key",
            "warnings": warnings,
            "content_sha256": existing.file_hash or file_hash,
            "same_content_document_ids": [],
        }

    @classmethod
    def _same_content_docs(cls, principal: IntegrationPrincipal, file_hash: str,
                           exclude_doc_id: int | None = None) -> list[int]:
        """只返回曾经导入过相同内容的文档 ID，作为提示，不用于自动去重。"""
        query = (db.session.query(IntegrationImport.doc_id)
                 .filter(IntegrationImport.client_name == principal.name,
                         IntegrationImport.file_hash == file_hash,
                         IntegrationImport.doc_id.isnot(None)))
        if exclude_doc_id:
            query = query.filter(IntegrationImport.doc_id != exclude_doc_id)
        return sorted({row[0] for row in query.all() if row[0] is not None})

    @classmethod
    def _content_dedupe_response(cls, doc_id: int, file_hash: str,
                                 key: str | None,
                                 same_content: list[int]) -> dict:
        """复用同知识库相同内容已有文档后的响应，标记去重来源为 content_sha256。"""
        doc = db.session.get(Document, doc_id)
        task = IndexTaskService.latest_for_docs([doc_id]).get(doc_id)
        return {
            "doc_id": doc.id,
            "task_id": task.id if task is not None else None,
            "status": task.status if task is not None else "unknown",
            "document_status": doc.status,
            "file_name": doc.file_name,
            "file_type": doc.file_type,
            "file_size": int(doc.file_size or 0),
            "kb_id": doc.kb_id,
            "deduplicated": True,
            "idempotency_key": key,
            "idempotency_source": "content_sha256",
            "warnings": [],
            "content_sha256": file_hash,
            "same_content_document_ids": same_content,
        }

    @classmethod
    def _dedupe_by_content(cls, principal: IntegrationPrincipal, doc: Document,
                           file_hash: str, key: str | None, *, upload_id: str,
                           source: str | None,
                           source_message_id: str | None) -> dict:
        """复用同知识库内相同内容的已有文档，并补记一条幂等记录。

        补记失败（唯一键竞争）时回滚并返回赢家的幂等响应，不留下重复文档。
        """
        doc_id = int(doc.id)
        task = IndexTaskService.latest_for_docs([doc_id]).get(doc_id)
        record = IntegrationImport(
            client_name=principal.name,
            idempotency_key=key,
            source=(source or "")[:32],
            source_message_id=(source_message_id or "")[:128],
            upload_id=upload_id or "",
            doc_id=doc_id,
            task_id=task.id if task is not None else None,
            file_hash=file_hash,
        )
        try:
            db.session.add(record)
            db.session.commit()
        except Exception:
            db.session.rollback()
            existing = None
            if key:
                existing = (IntegrationImport.query
                            .filter_by(client_name=principal.name,
                                       idempotency_key=key)
                            .first())
            if existing is not None:
                return cls._dedupe_response(existing, file_hash)
            raise
        return cls._content_dedupe_response(
            doc_id, file_hash, key,
            cls._same_content_docs(principal, file_hash, exclude_doc_id=doc_id))

    @classmethod
    def import_document(cls, principal: IntegrationPrincipal, kb_id: int,
                        file_storage: FileStorage, *, upload_id: str = "",
                        idempotency_key: str | None = None,
                        source: str | None = None,
                        source_message_id: str | None = None) -> dict:
        if not principal.allows_kb(kb_id):
            raise IntegrationError("知识库不在该集成凭据授权范围内",
                                   "scope_denied", 403)
        if (db.session.get(KnowledgeBase, kb_id) is None):
            raise IntegrationError("知识库不存在", "not_found", 404)
        if Config.MAINTENANCE_MODE:
            raise IntegrationError("系统维护中，暂停导入", "maintenance", 503)
        name = os.path.basename(file_storage.filename or "")
        if not name or len(name) > MAX_FILE_NAME_LEN:
            raise IntegrationError("文件名不合法", "invalid_request")
        if not DocumentService.allowed_file(name):
            raise IntegrationError(DocumentService.unsupported_type_message(),
                                   "unsupported_type")
        file_hash = _sha256_storage(file_storage)
        key, key_origin = cls._normalized_idempotency(
            idempotency_key, source, source_message_id)
        if key:
            existing = (IntegrationImport.query
                        .filter_by(client_name=principal.name, idempotency_key=key)
                        .first())
            if existing is not None:
                return cls._dedupe_response(existing, file_hash)

        # 同一知识库内字节级去重：命中已成功索引（或排队/处理中）的文档时直接复用，
        # 不保存文件、不新建文档、不入队，避免重复 OCR/索引。
        doc, created = DocumentService.dedup_or_save(
            file_storage, kb_id, principal.user_id, content_sha256=file_hash)
        if not created:
            return cls._dedupe_by_content(
                principal, doc, file_hash, key, upload_id=upload_id,
                source=source, source_message_id=source_message_id)

        try:
            task, _created = IndexTaskService.enqueue(doc)
        except QueueFullError as exc:
            IndexTaskService.mark_enqueue_failed(doc, str(exc))
            raise IntegrationError(str(exc), "queue_full", 503,
                                   {"doc_id": doc.id}) from exc
        except TaskError as exc:
            IndexTaskService.mark_enqueue_failed(doc, str(exc))
            raise IntegrationError(str(exc), "enqueue_failed", 500,
                                   {"doc_id": doc.id}) from exc

        record = IntegrationImport(
            client_name=principal.name,
            idempotency_key=key,
            source=(source or "")[:32],
            source_message_id=(source_message_id or "")[:128],
            upload_id=upload_id or "",
            doc_id=doc.id,
            task_id=task.id,
            file_hash=file_hash,
        )
        try:
            db.session.add(record)
            db.session.commit()
        except Exception:
            # 唯一键竞争：另一请求已用同一幂等键完成导入。回滚本次记录并尽量
            # 删除刚创建的文档/任务，避免留下重复文档。
            db.session.rollback()
            existing = None
            if key:
                existing = (IntegrationImport.query
                            .filter_by(client_name=principal.name,
                                       idempotency_key=key).first())
            if existing is not None:
                try:
                    DocumentService.delete_document(doc)
                except Exception:  # noqa: BLE001 清理失败保留记录供排查
                    db.session.rollback()
                    logger.exception("幂等竞争后清理重复文档失败：doc_id=%s", doc.id)
                return cls._dedupe_response(existing, file_hash)
            raise

        warnings: list[str] = []
        if key is None:
            warnings.append(
                "no_stable_idempotency_key: 未提供来源消息ID，重复投递可能重复入库，"
                "请调用方确认后重试")
        return {
            "doc_id": doc.id,
            "task_id": task.id,
            "status": task.status,
            "document_status": doc.status,
            "file_name": doc.file_name,
            "file_type": doc.file_type,
            "file_size": int(doc.file_size or 0),
            "kb_id": doc.kb_id,
            "deduplicated": False,
            "idempotency_key": key,
            "idempotency_source": key_origin,
            "warnings": warnings,
            "content_sha256": file_hash,
            "same_content_document_ids": cls._same_content_docs(
                principal, file_hash, exclude_doc_id=doc.id),
        }

    @classmethod
    def save_intake_upload(cls, principal: IntegrationPrincipal,
                           file_storage: FileStorage) -> dict:
        """受控上传：先落到隔离暂存区，返回 upload_id；导入时才创建文档。"""
        name = os.path.basename(file_storage.filename or "")
        if not name or len(name) > MAX_FILE_NAME_LEN:
            raise IntegrationError("文件名不合法", "invalid_request")
        if not DocumentService.allowed_file(name):
            raise IntegrationError(DocumentService.unsupported_type_message(),
                                   "unsupported_type")
        size = _storage_size(file_storage)
        if size <= 0:
            raise IntegrationError("文件内容为空", "empty_file")
        if size > Config.INTEGRATION_MAX_UPLOAD_BYTES:
            limit_mb = Config.INTEGRATION_MAX_UPLOAD_BYTES / (1024 * 1024)
            raise IntegrationError(
                f"文件大小超过限制：最大 {limit_mb:g}MB", "file_too_large")
        ext = name.rsplit(".", 1)[1].lower()
        upload_id = uuid.uuid4().hex
        staging_dir = Path(Config.INTEGRATION_UPLOAD_DIR)
        staging_dir.mkdir(parents=True, exist_ok=True)
        path = (staging_dir / f"{upload_id}.{ext}").resolve()
        if not path.is_relative_to(staging_dir.resolve()):
            raise IntegrationError("上传暂存路径非法", "invalid_request")
        file_storage.save(str(path))
        file_hash = _sha256_path(path)
        record = IntegrationUpload(
            id=upload_id,
            client_name=principal.name,
            user_id=principal.user_id,
            file_name=name,
            file_path=_relative_to_server(path),
            file_type=ext,
            file_size=size,
            content_sha256=file_hash,
        )
        try:
            db.session.add(record)
            db.session.commit()
        except Exception:
            db.session.rollback()
            path.unlink(missing_ok=True)
            raise
        data = record.to_dict()
        data["content_sha256"] = file_hash
        return data

    @classmethod
    def import_upload(cls, principal: IntegrationPrincipal, upload_id: str, *,
                      kb_id: int, idempotency_key: str | None = None,
                      source: str | None = None,
                      source_message_id: str | None = None) -> dict:
        upload_id = (upload_id or "").strip()
        if not UPLOAD_ID_RE.match(upload_id):
            raise IntegrationError("upload_id 无效", "invalid_request")
        record = IntegrationUpload.query.filter_by(
            id=upload_id, client_name=principal.name).first()
        if record is None:
            raise IntegrationError("upload_id 不存在", "upload_not_found", 404)
        if record.consumed_doc_id is not None:
            raise IntegrationError("upload_id 已被使用", "upload_consumed", 409)
        path = _abs_server_path(record.file_path)
        staging_root = Path(Config.INTEGRATION_UPLOAD_DIR).resolve()
        if not path.is_relative_to(staging_root) or not path.is_file():
            raise IntegrationError("upload_id 对应的暂存文件不存在",
                                   "upload_not_found", 404)
        with path.open("rb") as handle:
            storage = FileStorage(stream=handle, filename=record.file_name)
            try:
                result = cls.import_document(
                    principal, kb_id, storage, upload_id=upload_id,
                    idempotency_key=idempotency_key, source=source,
                    source_message_id=source_message_id)
            finally:
                handle.close()
        record.consumed_doc_id = int(result["doc_id"])
        db.session.commit()
        path.unlink(missing_ok=True)
        return result

    @staticmethod
    def resolve_inbox_path(identifier: str) -> Path:
        """把可信收件目录内的相对标识解析成真实路径；拒绝目录外/网络/链接逃逸。"""
        raw_root = (Config.INTEGRATION_INBOX_DIR or "").strip()
        if not raw_root:
            raise IntegrationError("未配置可信收件目录", "inbox_not_configured", 503)
        identifier = (identifier or "").strip()
        if (not identifier or "\x00" in identifier
                or UNSAFE_INBOX_RE.search(identifier)
                or any(part == ".." for part in re.split(r"[\\/]+", identifier))):
            raise IntegrationError("收件文件标识不合法", "invalid_request")
        root = _abs_server_path(raw_root)
        if not root.is_dir():
            raise IntegrationError("可信收件目录不存在", "inbox_not_configured", 503)
        candidate = (root / identifier).resolve()
        if candidate == root or not candidate.is_relative_to(root):
            raise IntegrationError("收件文件不在可信目录内", "invalid_request")
        if not candidate.is_file():
            raise IntegrationError("收件文件不存在", "not_found", 404)
        if not DocumentService.allowed_file(candidate.name):
            raise IntegrationError(DocumentService.unsupported_type_message(),
                                   "unsupported_type")
        if candidate.stat().st_size > Config.INTEGRATION_MAX_UPLOAD_BYTES:
            limit_mb = Config.INTEGRATION_MAX_UPLOAD_BYTES / (1024 * 1024)
            raise IntegrationError(
                f"文件大小超过限制：最大 {limit_mb:g}MB", "file_too_large")
        return candidate

    @classmethod
    def import_inbox(cls, principal: IntegrationPrincipal, identifier: str, *,
                     kb_id: int, idempotency_key: str | None = None,
                     source: str | None = None,
                     source_message_id: str | None = None) -> dict:
        path = cls.resolve_inbox_path(identifier)
        with path.open("rb") as handle:
            storage = FileStorage(stream=handle, filename=path.name)
            try:
                return cls.import_document(
                    principal, kb_id, storage,
                    idempotency_key=idempotency_key, source=source,
                    source_message_id=source_message_id)
            finally:
                handle.close()

    # ------------------------------------------------------------------
    # 可选问答
    # ------------------------------------------------------------------
    @classmethod
    def ask(cls, principal: IntegrationPrincipal, question: str,
            kb_id: int | None = None, session_id: int | None = None) -> dict:
        question = (question or "").strip()
        if not question:
            raise IntegrationError("问题不能为空", "invalid_request")
        if len(question) > MAX_QUESTION_LEN:
            raise IntegrationError(
                f"问题不能超过 {MAX_QUESTION_LEN} 字", "invalid_request")
        kb_id, _doc_ids = cls.resolve_search_scope(principal, kb_id, None)
        if session_id is not None:
            session = ChatSession.query.filter_by(
                id=session_id, user_id=principal.user_id).first()
            if session is None:
                raise IntegrationError("会话不存在", "not_found", 404)
        else:
            session = ChatSession(user_id=principal.user_id, title="新对话")
            db.session.add(session)
            db.session.commit()

        answer_parts: list[str] = []
        final_answer = ""
        sources: list = []
        done: dict | None = None
        error_message = ""
        retrieval_query = question
        query_rewrite = None
        for raw in AgentService.stream_answer(session.id, question, kb_id):
            for line in (raw or "").splitlines():
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                event_type = event.get("type")
                if event_type == "token":
                    answer_parts.append(event.get("content") or "")
                elif event_type == "sources":
                    final_answer = event.get("answer") or ""
                    sources = event.get("sources") or []
                    retrieval_query = event.get("retrieval_query") or question
                    query_rewrite = event.get("query_rewrite")
                elif event_type == "error":
                    error_message = event.get("msg") or "问答失败"
                elif event_type == "done":
                    done = event
        status = (done or {}).get("status")
        if status != "completed":
            code = "conflict" if "正在生成" in error_message else "ask_failed"
            http_status = 409 if code == "conflict" else 502
            raise IntegrationError(
                error_message or "问答未完成", code, http_status,
                {"session_id": session.id,
                 "message_id": (done or {}).get("message_id"),
                 "status": status})
        return {
            "session_id": session.id,
            "message_id": (done or {}).get("message_id"),
            "answer": final_answer or "".join(answer_parts),
            "sources": sources,
            "status": status,
            "retrieval_query": retrieval_query,
            "query_rewrite": query_rewrite,
        }
