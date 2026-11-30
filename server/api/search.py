"""
检索接口：登录用户查看知识库真实检索原文。

这个接口与聊天问答共用 ``RetrievalService``，因此知识库/文档过滤、有效版本过滤、
稳定 chunk_id 去重、精确正文去重和 rerank 关闭策略完全一致。它只返回检索结果，
不生成答案，也不做 T07 的“答案引用校验”。精确正文重复时返回排序最靠前的代表片段，
其余片段的稳定 ID 和归属通过 duplicate_chunk_ids/duplicate_sources 保留。
"""
from flask import Blueprint, request

from config import Config
from extensions import db
from models import KnowledgeBase
from services.retrieval_service import MAX_LIMIT, RetrievalService
from utils.decorators import login_required
from utils.response import error, success

search_bp = Blueprint("search", __name__)

MAX_QUERY_LENGTH = 1000
MAX_DOC_FILTERS = 50


@search_bp.post("")
@login_required
def search():
    """
    检索知识库原文。

    请求体：
        {"query": "问题或关键词", "kb_id": 可选, "doc_ids": [可选],
         "limit": 可选 1-20，默认 Config.TOP_K}

    返回每条结果的 chunk_id、doc_id、file_name、section、content、version、
    score、score_type；解析器提供页码时才带 page。
    """
    body = request.get_json(silent=True) or {}
    query = (body.get("query") or body.get("q") or "").strip()
    if not query:
        return error("检索内容不能为空")
    if len(query) > MAX_QUERY_LENGTH:
        return error(f"检索内容不能超过 {MAX_QUERY_LENGTH} 字")

    kb_id = body.get("kb_id")
    if kb_id is not None:
        if isinstance(kb_id, bool) or not isinstance(kb_id, int) or kb_id <= 0:
            return error("知识库ID必须是正整数")
        if db.session.get(KnowledgeBase, kb_id) is None:
            return error("知识库不存在")

    raw_doc_ids = body.get("doc_ids")
    if raw_doc_ids is None and body.get("doc_id") is not None:
        raw_doc_ids = [body.get("doc_id")]
    try:
        doc_ids = RetrievalService.normalize_doc_ids(raw_doc_ids)
    except ValueError as exc:
        return error(str(exc))
    if doc_ids is not None and len(doc_ids) > MAX_DOC_FILTERS:
        return error(f"最多只能限定 {MAX_DOC_FILTERS} 个文档")

    raw_limit = body.get("limit", Config.TOP_K)
    try:
        limit = RetrievalService.normalize_limit(raw_limit)
    except ValueError as exc:
        return error(str(exc))

    try:
        hits = RetrievalService.search(
            query, kb_id=kb_id, doc_ids=doc_ids, limit=limit)
    except ValueError as exc:
        return error(str(exc))

    return success({
        "query": query,
        "kb_id": kb_id,
        "doc_ids": doc_ids or [],
        "limit": limit,
        "max_limit": MAX_LIMIT,
        "rerank_enabled": RetrievalService.rerank_enabled(),
        "results": [hit.to_dict() for hit in hits],
    })
