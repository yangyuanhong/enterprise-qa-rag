"""
统一检索服务：Web 检索 API、聊天问答和未来 MCP 共用的唯一检索入口。

规则：
* 一轮召回只读取一次有效版本快照，向量路径和关键词路径共用同一组 ver_key；
* 知识库过滤和文档过滤都在 Chroma 候选阶段执行，空有效集合/空文档集合直接返回 []；
* 候选池先按稳定 chunk_id 去重；排序完成、套用返回数量上限之前，再对完全相同的
  正文做精确去重（去掉切片器添加的章节前缀，保留正文中的大小写和空白）；
* 精确正文重复时保留排序最靠前的片段作为代表，其稳定 chunk_id 不变；其余重复片段的
  chunk_id 和归属写入 ``duplicate_chunk_ids`` / ``duplicate_sources``，供 Web/MCP 展示
  和引用校验继续承认被合并来源；
* 返回文件名、章节、原文、索引版本和分数类型，页码只在 metadata 确实提供时返回；
* 关闭 rerank 时仍执行编号/专有名词补召回：先保留命中的编号片段，再用阈值内的向量结果
  补足返回数量。编号片段没有向量分数，分数类型标为 keyword，避免把补召回分数当成
  答案可信度。
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from langchain_core.documents import Document as LCDocument

from config import Config
from services.bm25 import BM25, tokenize
from services.index_version_service import IndexVersionService, VersionSnapshot
from services.rerank_service import RerankService
from services.vector_store import VectorStore

# 分数类型：前端/接口只能把它解释为检索排序方式，不能称为答案可信度。
SCORE_VECTOR = "vector"
SCORE_RERANK = "rerank"
SCORE_KEYWORD = "keyword"
SCORE_HYBRID = "hybrid"

# 问题中的专有名词和编号：英文名（jQuery、X-Request-Id、CR-14）以及带分隔符的编号/日期
# （10005、2026-03-05、1.2.3）。单独的两三位普通数字不当作关键词，避免过度召回。
KEYWORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.+-]*[A-Za-z0-9]|\d{3,}(?:[-_.]\d+)*")

# 单次检索最多返回的片段数，API 层和未来 MCP 工具共用这个上限。
MAX_LIMIT = 20


def _as_int(value: Any) -> int | None:
    """把 metadata 里的标量转成 int；bool 不是合法数字。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _page_value(metadata: dict) -> int | str | None:
    """读取页码。解析器没有提供 page/page_number 时返回 None，结果中不出现该字段。"""
    for key in ("page", "page_number"):
        value = metadata.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            value = value.strip()
        if value == "":
            continue
        number = _as_int(value)
        return number if number is not None else value
    return None


@dataclass(frozen=True)
class RetrievalHit:
    """一条可核对的检索原文。字段与未来 MCP 的 knowledge_search 结果保持一致。"""

    chunk_id: str
    doc_id: int | None
    file_name: str
    section: str
    content: str
    version: int | None
    score: float | None
    score_type: str
    page: int | str | None = None
    # 精确正文重复时被合并的其他片段。代表片段仍使用原来的主字段，旧调用方不受影响。
    duplicate_chunk_ids: tuple[str, ...] = ()
    duplicate_sources: tuple[dict, ...] = ()

    def provenance(self) -> dict:
        """返回本片的归属信息，用于记录被合并片段的来源。"""
        data = {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "file_name": self.file_name,
            "section": self.section,
            "version": self.version,
        }
        if self.page is not None:
            data["page"] = self.page
        return data

    def to_dict(self) -> dict:
        """序列化为接口结构；页码只在存在时输出，重复来源只在合并时输出。"""
        data = {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "file_name": self.file_name,
            "section": self.section,
            "content": self.content,
            "version": self.version,
            "score": round(float(self.score), 4) if self.score is not None else None,
            "score_type": self.score_type,
        }
        if self.page is not None:
            data["page"] = self.page
        if self.duplicate_chunk_ids:
            data["duplicate_chunk_ids"] = list(self.duplicate_chunk_ids)
        if self.duplicate_sources:
            data["duplicate_sources"] = [dict(source) for source in self.duplicate_sources]
        return data


class RetrievalService:
    """知识库检索的唯一实现，聊天和 Web 检索 API 都调用这里。"""

    # ------------------------------------------------------------------
    # 结果构造与去重
    # ------------------------------------------------------------------
    @classmethod
    def chunk_id_for(cls, doc: LCDocument) -> str:
        """
        取稳定 chunk_id。T04b 写入/迁移的片段都带 metadata.chunk_id；缺失时用
        doc_id + version + seq 重建；极旧的非法数据再用正文摘要兜底，保证同一次
        检索内去重稳定。
        """
        metadata = doc.metadata or {}
        chunk_id = metadata.get("chunk_id")
        if chunk_id:
            return str(chunk_id)
        doc_id = _as_int(metadata.get("doc_id"))
        version = _as_int(metadata.get("version"))
        seq = _as_int(metadata.get("seq"))
        if doc_id is not None and version is not None and seq is not None:
            return IndexVersionService.stable_chunk_id(doc_id, version, seq)
        digest = hashlib.sha1(doc.page_content.encode("utf-8")).hexdigest()[:16]
        return f"legacy:{doc_id}:{metadata.get('ver_key', '')}:{digest}"

    @classmethod
    def hit_from_document(cls, doc: LCDocument, score: float | None,
                          score_type: str) -> RetrievalHit:
        """把 LangChain Document 转成带归属信息的检索结果。"""
        metadata = doc.metadata or {}
        return RetrievalHit(
            chunk_id=cls.chunk_id_for(doc),
            doc_id=_as_int(metadata.get("doc_id")),
            file_name=str(metadata.get("file_name") or "未知文件"),
            section=str(metadata.get("section") or ""),
            content=doc.page_content,
            version=_as_int(metadata.get("version")),
            score=score,
            score_type=score_type,
            page=_page_value(metadata),
        )

    @classmethod
    def dedupe_documents(cls, docs: Sequence[LCDocument]) -> list[LCDocument]:
        """按稳定 chunk_id 去重，保留候选池里的每条不同片段。

        正文精确去重必须发生在排序之后（见 ``dedupe_hits``），否则会改变 rerank
        的候选和同一正文不同归属片段的代表选择。
        """
        seen: set[str] = set()
        unique: list[LCDocument] = []
        for doc in docs:
            chunk_id = cls.chunk_id_for(doc)
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            unique.append(doc)
        return unique

    @staticmethod
    def body_key(content: str, section: str) -> str:
        """Remove the section header inserted by the splitter before comparing text."""
        return content.removeprefix(f"{section}\n") if section else content

    @classmethod
    def dedupe_ranked_documents(
            cls, ranked: Sequence[tuple[LCDocument, float]],
            limit: int | None = None) -> list[tuple[LCDocument, float]]:
        """在已排序的（片段, 分数）列表上按精确正文去重，保留最靠前的片段。"""
        if limit is not None and limit <= 0:
            return []
        unique: list[tuple[LCDocument, float]] = []
        seen_ids: set[str] = set()
        seen_bodies: set[str] = set()
        for doc, score in ranked:
            chunk_id = cls.chunk_id_for(doc)
            if chunk_id in seen_ids:
                continue
            seen_ids.add(chunk_id)
            body = cls.body_key(doc.page_content, doc.metadata.get("section") or "")
            if body in seen_bodies:
                continue
            seen_bodies.add(body)
            unique.append((doc, score))
            if limit is not None and len(unique) >= limit:
                break
        return unique

    @classmethod
    def dedupe_hits(cls, hits: Sequence[RetrievalHit],
                    limit: int | None = None) -> list[RetrievalHit]:
        """按精确正文合并已排序的检索结果，再套用返回数量上限。

        代表片段是排序最靠前的那个，保留它原有的 chunk_id、doc_id、file_name、
        section、version、score 等主字段。后续正文完全相同的片段只把 chunk_id
        和归属追加到代表片段的 ``duplicate_chunk_ids`` / ``duplicate_sources``，
        不新增结果条数；这样既减少 RAG 上下文重复，又不丢失授权来源的引用信息。
        """
        unique: list[RetrievalHit] = []
        index_by_body: dict[str, int] = {}
        seen_ids: set[str] = set()
        for hit in hits:
            if hit.chunk_id in seen_ids:
                continue
            seen_ids.add(hit.chunk_id)
            body = cls.body_key(hit.content, hit.section)
            index = index_by_body.get(body)
            if index is None:
                index_by_body[body] = len(unique)
                unique.append(hit)
                continue

            representative = unique[index]
            alias_ids = list(representative.duplicate_chunk_ids)
            alias_sources = [dict(source) for source in representative.duplicate_sources]
            for alias_id in (hit.chunk_id, *hit.duplicate_chunk_ids):
                if alias_id != representative.chunk_id and alias_id not in alias_ids:
                    alias_ids.append(alias_id)
            for source in (hit.provenance(), *hit.duplicate_sources):
                if not isinstance(source, dict):
                    continue
                source_id = source.get("chunk_id")
                if not source_id or source_id == representative.chunk_id:
                    continue
                if any(existing.get("chunk_id") == source_id
                       for existing in alias_sources):
                    continue
                alias_sources.append(dict(source))
            unique[index] = replace(
                representative,
                duplicate_chunk_ids=tuple(alias_ids),
                duplicate_sources=tuple(alias_sources),
            )

        if limit is not None:
            return unique[:max(0, limit)]
        return unique

    # ------------------------------------------------------------------
    # 关键词补召回
    # ------------------------------------------------------------------
    @staticmethod
    def extract_keyword_terms(query: str) -> list[str]:
        """提取问题里的英文专有名词和编号，保持首次出现顺序。"""
        return list(dict.fromkeys(KEYWORD_RE.findall(query or "")))

    @classmethod
    def keyword_hits(cls, query: str, kb_id: int | None, doc_ids: Sequence[int] | None,
                     snapshot: VersionSnapshot) -> list[LCDocument]:
        """
        返回原文包含问题中专有名词/编号的片段。

        只保留“专一”的词：命中片段数超过 KEYWORD_MAX_HITS 的词（如 Python、API）
        在知识库里很常见，不能代表用户想找的那一段，直接忽略。结果按 chunk_id 去重。
        """
        hits: list[LCDocument] = []
        seen: set[str] = set()
        for term in cls.extract_keyword_terms(query):
            docs = VectorStore.keyword_search(
                term,
                limit=Config.KEYWORD_MAX_HITS + 1,
                kb_id=kb_id,
                version_keys=snapshot.version_keys,
                doc_ids=doc_ids,
            )
            if len(docs) > Config.KEYWORD_MAX_HITS:
                continue
            for doc in docs:
                chunk_id = cls.chunk_id_for(doc)
                if chunk_id in seen:
                    continue
                seen.add(chunk_id)
                hits.append(doc)
        return hits

    # ------------------------------------------------------------------
    # 召回
    # ------------------------------------------------------------------
    @classmethod
    def recall(cls, query: str, kb_id: int | None, doc_ids: Sequence[int] | None,
               snapshot: VersionSnapshot, limit: int) -> list[RetrievalHit]:
        """使用同一份有效版本快照执行召回。

        默认走旧策略（向量 + 编号关键词补召回，关键词片段绕过 rerank 阈值）；
        开启 ``Config.CHINESE_BM25_ENABLED`` 后走中文分词 + BM25 + RRF 融合。
        """
        if Config.CHINESE_BM25_ENABLED:
            return cls._recall_with_bm25(query, kb_id, doc_ids, snapshot, limit)
        return cls._recall_legacy(query, kb_id, doc_ids, snapshot, limit)

    @classmethod
    def _recall_legacy(cls, query: str, kb_id: int | None,
                       doc_ids: Sequence[int] | None, snapshot: VersionSnapshot,
                       limit: int) -> list[RetrievalHit]:
        """
        旧检索策略（默认）。

        rerank 开启：向量多召回 RERANK_CANDIDATES 条，加上编号片段后重排；
        原文包含问题编号的片段即使低于 rerank 阈值也保留（与 T02 行为一致）。
        ``KEYWORD_QUOTA`` 大于 0 时，低于阈值的关键词片段最多保留该数量，其余
        按 rerank 分数参与排序（否则完全绕过阈值）。

        rerank 关闭：向量结果按 SCORE_THRESHOLD 过滤，编号片段一定进入结果并排在
        向量-only 结果之前，再用向量结果补足 limit。编号片段没有可比较的向量分数，
        score=None、score_type=keyword；向量结果 score_type=vector。
        """
        if RerankService.enabled():
            candidates = [
                doc for doc, _score in VectorStore.search(
                    query,
                    k=max(Config.RERANK_CANDIDATES, limit),
                    kb_id=kb_id,
                    version_keys=snapshot.version_keys,
                    doc_ids=doc_ids,
                )
            ]
            pinned = cls.keyword_hits(query, kb_id, doc_ids, snapshot)
            pool = cls.dedupe_documents(candidates + pinned)
            ranked = RerankService.rerank(query, pool)
            pinned_ids = {cls.chunk_id_for(doc) for doc in pinned}
            quota = Config.KEYWORD_QUOTA
            kept_keyword = 0
            ranked_hits: list[RetrievalHit] = []
            for doc, score in ranked:
                chunk_id = cls.chunk_id_for(doc)
                if score >= Config.RERANK_THRESHOLD:
                    ranked_hits.append(cls.hit_from_document(doc, score, SCORE_RERANK))
                elif chunk_id in pinned_ids:
                    # 关键词片段：默认（quota<=0）完全绕过阈值；quota>0 时最多强制保留 quota 条。
                    if quota <= 0 or kept_keyword < quota:
                        ranked_hits.append(
                            cls.hit_from_document(doc, score, SCORE_RERANK))
                        kept_keyword += 1
            # 先保留完整排序结果，再做正文精确去重，最后才套用 limit；否则重复片段
            # 会提前占满名额，导致结果条数不足。
            return cls.dedupe_hits(ranked_hits, limit)

        vector_hits: dict[str, RetrievalHit] = {}
        for doc, score in VectorStore.search(
                query, k=limit, kb_id=kb_id,
                version_keys=snapshot.version_keys, doc_ids=doc_ids):
            if score < Config.SCORE_THRESHOLD:
                continue
            chunk_id = cls.chunk_id_for(doc)
            vector_hits.setdefault(
                chunk_id, cls.hit_from_document(doc, score, SCORE_VECTOR))

        pinned = cls.keyword_hits(query, kb_id, doc_ids, snapshot)
        ordered: list[RetrievalHit] = []
        seen: set[str] = set()
        # 编号片段优先占位，保证在 limit 内不会被向量结果挤掉。
        for doc in pinned:
            chunk_id = cls.chunk_id_for(doc)
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            # 同一片段同时被两条路径命中时保留向量分数和 vector 类型。
            ordered.append(vector_hits.get(chunk_id)
                           or cls.hit_from_document(doc, None, SCORE_KEYWORD))
        for chunk_id, hit in vector_hits.items():
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            ordered.append(hit)
        # 正文重复不占返回名额：先去重，再截断到 limit。
        return cls.dedupe_hits(ordered, limit)

    @classmethod
    def bm25_terms(cls, query: str) -> list[str]:
        """查询的 BM25 检索词：中文分词 + 英文编号，用于关键词候选召回。"""
        return tokenize(query)

    @staticmethod
    def _rrf_fuse(vector_ranked: list[tuple[LCDocument, float]],
                   bm25_ranked: list[tuple[LCDocument, float]],
                   limit: int | None, k: int = 60) -> list[tuple[LCDocument, float]]:
        """把两个已排序列表按 RRF 融合：同一片段在不同列表中的秩得分相加。

        ``limit=None`` 时返回完整融合列表，供调用方生成带重复来源信息的 hit 后
        再做精确正文去重；传入 limit 时在融合排序后先按精确正文去重再截断。
        """
        rrf: dict[str, float] = {}
        order: list[LCDocument] = []
        index: dict[str, LCDocument] = {}

        def add(doc: LCDocument, rank: int) -> None:
            chunk_id = RetrievalService.chunk_id_for(doc)
            rrf[chunk_id] = rrf.get(chunk_id, 0.0) + 1.0 / (k + rank)
            if chunk_id not in index:
                index[chunk_id] = doc
                order.append(doc)

        for i, (doc, _score) in enumerate(vector_ranked):
            add(doc, i + 1)
        for i, (doc, _score) in enumerate(bm25_ranked):
            add(doc, i + 1)
        fused = [(doc, rrf[RetrievalService.chunk_id_for(doc)]) for doc in order]
        fused.sort(key=lambda x: x[1], reverse=True)
        if limit is None:
            return fused
        return RetrievalService.dedupe_ranked_documents(fused, limit)

    @classmethod
    def _recall_with_bm25(cls, query: str, kb_id: int | None,
                          doc_ids: Sequence[int] | None, snapshot: VersionSnapshot,
                          limit: int) -> list[RetrievalHit]:
        """中文关键词召回：jieba 分词 + BM25，与向量结果做 RRF 融合。"""
        vector_k = max(limit * 3, Config.RERANK_CANDIDATES)
        vector_ranked = VectorStore.search(
            query, k=vector_k, kb_id=kb_id,
            version_keys=snapshot.version_keys, doc_ids=doc_ids)

        kw_docs: list[LCDocument] = []
        for term in cls.bm25_terms(query):
            kw_docs.extend(VectorStore.keyword_search(
                term,
                limit=max(limit * 2, Config.KEYWORD_MAX_HITS + 1),
                kb_id=kb_id,
                version_keys=snapshot.version_keys,
                doc_ids=doc_ids,
            ))
        kw_docs = cls.dedupe_documents(kw_docs)

        bm25_ranked: list[tuple[LCDocument, float]] = []
        if kw_docs:
            bm25 = BM25([doc.page_content for doc in kw_docs])
            scores = bm25.score(query)
            bm25_ranked = sorted(zip(kw_docs, scores),
                                 key=lambda x: x[1], reverse=True)

        # 完整融合结果用于保留重复片段的归属，精确去重和 limit 在 hit 层完成。
        fused = cls._rrf_fuse(vector_ranked, bm25_ranked, None,
                              k=Config.RRF_RANK_CONSTANT)
        hits = [cls.hit_from_document(doc, score, SCORE_HYBRID)
                for doc, score in fused]
        return cls.dedupe_hits(hits, limit)

    # ------------------------------------------------------------------
    # 公开入口
    # ------------------------------------------------------------------
    @staticmethod
    def normalize_limit(limit: int | None) -> int:
        """校验返回数量；None 使用 TOP_K，允许范围 1..MAX_LIMIT。"""
        if limit is None:
            limit = Config.TOP_K
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("返回数量必须是整数")
        if limit < 1 or limit > MAX_LIMIT:
            raise ValueError(f"返回数量必须在 1-{MAX_LIMIT} 之间")
        return limit

    @staticmethod
    def normalize_doc_ids(doc_ids: Sequence[int] | None) -> list[int] | None:
        """规范化文档过滤；None 表示不过滤，显式空列表保持为空以触发空集短路。"""
        if doc_ids is None:
            return None
        if isinstance(doc_ids, (str, bytes)) or not isinstance(doc_ids, Sequence):
            raise ValueError("doc_ids 必须是文档ID数组")
        normalized: list[int] = []
        for value in doc_ids:
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("doc_ids 只能包含正整数")
            if value not in normalized:
                normalized.append(value)
        return normalized

    @classmethod
    def search(cls, query: str, kb_id: int | None = None,
               doc_ids: Sequence[int] | None = None,
               limit: int | None = None) -> list[RetrievalHit]:
        """
        执行一次统一检索。

        :param query: 检索问题/关键词
        :param kb_id: 限定知识库，None 表示全部
        :param doc_ids: 限定文档，None 表示不限；空列表直接返回 []
        :param limit: 返回条数，None 使用 Config.TOP_K
        :return: 按召回策略排序的 RetrievalHit 列表
        """
        query = (query or "").strip()
        if not query:
            raise ValueError("检索内容不能为空")
        if kb_id is not None and (isinstance(kb_id, bool) or not isinstance(kb_id, int) or kb_id <= 0):
            raise ValueError("kb_id 必须是正整数")
        limit = cls.normalize_limit(limit)
        doc_ids = cls.normalize_doc_ids(doc_ids)

        snapshot = IndexVersionService.capture_snapshot(kb_id, doc_ids=doc_ids)
        if snapshot.empty:
            return []
        hits = cls.recall(query, kb_id, doc_ids, snapshot, limit)

        # 本轮检索期间可能发生版本切换；用新快照重试一次，避免把旧版本当成新结果。
        if IndexVersionService.snapshot_is_stale(snapshot):
            snapshot = IndexVersionService.capture_snapshot(kb_id, doc_ids=doc_ids)
            if snapshot.empty:
                return []
            hits = cls.recall(query, kb_id, doc_ids, snapshot, limit)
        # 统一入口再兜底一次：任何召回分支都不能把正文完全相同的片段重复返回。
        return cls.dedupe_hits(hits, limit)

    @staticmethod
    def rerank_enabled() -> bool:
        """供 API 告诉前端当前分数类型。"""
        return RerankService.enabled()
