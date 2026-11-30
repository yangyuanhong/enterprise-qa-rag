"""T17 检索质量离线检查：中文 BM25+RRF 融合与关键词配额，默认保持旧策略。

Covers:
* jieba 分词 + 英文编号 token 提取；
* BM25 给相关片段打更高分；
* RRF 融合把向量与 BM25 两条有序列表合并；
* 默认开关关闭（旧策略）：rerank 开/关两条路径行为不变；
* 开启 BM25 后，中文关键词命中的片段通过融合进入结果，分数类型为 hybrid；
* ``KEYWORD_QUOTA`` 大于 0 时，rerank 阈值以下的关键词片段最多保留配额条数。

全部使用内存 SQLite 与 mock 的向量/关键词结果，不连接 MySQL、Chroma、Ollama。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t17_retrieval -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from langchain_core.documents import Document as LCDocument

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import Document, DocumentVersion, KnowledgeBase  # noqa: E402
from services.bm25 import BM25, tokenize  # noqa: E402
from services.index_version_service import IndexVersionService  # noqa: E402
from services.rerank_service import RerankService  # noqa: E402
from services.retrieval_service import (  # noqa: E402
    SCORE_HYBRID,
    RetrievalService,
)
from services.vector_store import VectorStore  # noqa: E402


class BM25UnitTests(unittest.TestCase):
    def test_tokenize_extracts_chinese_words_and_codes(self) -> None:
        tokens = tokenize("EQ-204 的负责人是谁")
        self.assertIn("负责人", tokens)
        self.assertIn("EQ-204", tokens)
        self.assertNotIn("的", tokens)

    def test_bm25_scores_relevant_doc_higher(self) -> None:
        bm25 = BM25(["设备 EQ-204 由李明负责", "番茄钟包含 25 分钟专注"])
        scores = bm25.score("EQ-204 的负责人是谁")
        self.assertGreater(scores[0], scores[1])

    def test_rrf_fusion_merges_two_ranked_lists(self) -> None:
        def doc(cid: str) -> LCDocument:
            return LCDocument(page_content=cid, metadata={"chunk_id": cid})

        a, b, c = doc("a"), doc("b"), doc("c")
        vector = [(a, 0.9), (b, 0.8)]
        bm25 = [(c, 5.0), (a, 3.0)]
        fused = RetrievalService._rrf_fuse(vector, bm25, limit=3, k=60)
        # a 出现在两条列表，融合后应排第一。
        self.assertEqual(fused[0][0].page_content, "a")
        self.assertEqual({d.page_content for d, _ in fused}, {"a", "b", "c"})

    def test_rrf_fusion_dedupes_exact_body_before_limit(self) -> None:
        def doc(cid: str, body: str) -> LCDocument:
            return LCDocument(page_content=body, metadata={"chunk_id": cid})

        duplicate_a = doc("a", "完全相同的正文")
        duplicate_b = doc("b", "完全相同的正文")
        unique = doc("c", "不同正文")
        fused = RetrievalService._rrf_fuse(
            [(duplicate_a, 0.9), (duplicate_b, 0.8), (unique, 0.7)],
            [], limit=2, k=60)
        self.assertEqual([doc.metadata["chunk_id"] for doc, _ in fused],
                         ["a", "c"])


class T17RecallBase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.kb = KnowledgeBase(name="T17 合成知识库", description="")
        db.session.add(self.kb)
        db.session.commit()

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make_doc(self, name: str = "t17.txt") -> Document:
        doc = Document(kb_id=self.kb.id, file_name=name, file_path=f"uploads/{name}",
                       file_type="txt", file_size=10, status=Document.STATUS_DONE)
        db.session.add(doc)
        db.session.commit()
        version = DocumentVersion(
            doc_id=doc.id, version_no=1, status=DocumentVersion.STATUS_READY,
            chunk_count=1, expected_chunk_count=1)
        db.session.add(version)
        db.session.commit()
        doc.active_version_id = version.id
        db.session.commit()
        return doc

    def make_chunk(self, doc: Document, content: str, *, seq: int = 0) -> LCDocument:
        metadata = {
            "kb_id": doc.kb_id, "doc_id": doc.id, "file_name": doc.file_name,
            "version": 1, "ver_key": IndexVersionService.ver_key(doc.id, 1),
            "chunk_id": IndexVersionService.stable_chunk_id(doc.id, 1, seq),
            "seq": seq, "section": "第一章",
        }
        return LCDocument(page_content=content, metadata=metadata)


class T17LegacyDefaultsTests(T17RecallBase):
    def test_switches_default_to_old_strategy(self) -> None:
        self.assertFalse(Config.CHINESE_BM25_ENABLED)
        self.assertEqual(Config.KEYWORD_QUOTA, 0)

    def test_rerank_disabled_keyword_bypass_unchanged(self) -> None:
        doc = self.make_doc()
        numbered = self.make_chunk(doc, "设备 EQ-204 的负责人是李明。")
        vector_only = self.make_chunk(doc, "与问题无关但向量分数较高。", seq=1)
        with patch.object(VectorStore, "search", return_value=[(vector_only, 0.95)]), \
                patch.object(VectorStore, "keyword_search", return_value=[numbered]), \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("EQ-204 的负责人是谁？", limit=1)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].chunk_id, numbered.metadata["chunk_id"])
        self.assertEqual(hits[0].score_type, "keyword")


class T17BM25EnabledTests(T17RecallBase):
    def test_chinese_keyword_fusion_returns_hybrid_hits(self) -> None:
        doc = self.make_doc()
        chinese_hit = self.make_chunk(doc, "远程办公补贴标准为每人每月 500 元。")
        vector_hit = self.make_chunk(doc, "与问题无关的向量结果。", seq=1)

        with patch.object(Config, "CHINESE_BM25_ENABLED", True), \
                patch.object(VectorStore, "search",
                             return_value=[(vector_hit, 0.7)]), \
                patch.object(VectorStore, "keyword_search",
                             return_value=[chinese_hit]):
            hits = RetrievalService.search("远程办公补贴是多少", limit=5)

        self.assertGreaterEqual(len(hits), 1)
        self.assertTrue(all(hit.score_type == SCORE_HYBRID for hit in hits))
        self.assertIn(chinese_hit.metadata["chunk_id"],
                      {hit.chunk_id for hit in hits})

    def test_bm25_disabled_keeps_old_score_types(self) -> None:
        doc = self.make_doc()
        vector_hit = self.make_chunk(doc, "普通向量正文。")
        with patch.object(Config, "CHINESE_BM25_ENABLED", False), \
                patch.object(VectorStore, "search", return_value=[(vector_hit, 0.8)]), \
                patch.object(VectorStore, "keyword_search", return_value=[]), \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("普通正文", limit=5)
        self.assertEqual([hit.score_type for hit in hits], ["vector"])

    def test_bm25_fusion_dedupes_exact_body_and_keeps_alias(self) -> None:
        doc = self.make_doc()
        duplicate_a = self.make_chunk(doc, "完全相同的中文正文。", seq=0)
        duplicate_b = self.make_chunk(doc, "完全相同的中文正文。", seq=1)
        unique = self.make_chunk(doc, "不同的中文正文。", seq=2)
        ranked_docs = [duplicate_a, duplicate_b, unique]

        with patch.object(Config, "CHINESE_BM25_ENABLED", True), \
                patch.object(VectorStore, "search",
                             return_value=[(d, 0.9) for d in ranked_docs]), \
                patch.object(VectorStore, "keyword_search",
                             return_value=ranked_docs):
            hits = RetrievalService.search("中文正文", limit=2)

        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0].chunk_id, duplicate_a.metadata["chunk_id"])
        self.assertEqual(hits[0].duplicate_chunk_ids,
                         (duplicate_b.metadata["chunk_id"],))
        self.assertTrue(all(hit.score_type == SCORE_HYBRID for hit in hits))


class T17KeywordQuotaTests(T17RecallBase):
    def test_quota_caps_keyword_fragments_below_threshold(self) -> None:
        doc = self.make_doc()
        kw1 = self.make_chunk(doc, "编号 CR-14 的审批流程。")
        kw2 = self.make_chunk(doc, "编号 CR-15 的审批流程。", seq=1)
        other = self.make_chunk(doc, "普通候选。", seq=2)

        # rerank 把两个关键词片段都打到阈值以下。
        ranked = [(other, 0.9), (kw1, 0.01), (kw2, 0.005)]
        with patch.object(Config, "KEYWORD_QUOTA", 1), \
                patch.object(VectorStore, "search", return_value=[(other, 0.9)]), \
                patch.object(VectorStore, "keyword_search", return_value=[kw1, kw2]), \
                patch.object(RerankService, "enabled", return_value=True), \
                patch.object(RerankService, "rerank", return_value=ranked):
            hits = RetrievalService.search("CR-14 怎么审批？", limit=5)

        keyword_kept = [hit for hit in hits if hit.chunk_id in {
            kw1.metadata["chunk_id"], kw2.metadata["chunk_id"]}]
        # 配额 1：只强制保留一个关键词片段。
        self.assertEqual(len(keyword_kept), 1)

    def test_quota_zero_keeps_all_keyword_fragments(self) -> None:
        doc = self.make_doc()
        kw1 = self.make_chunk(doc, "编号 CR-14 的审批流程。")
        kw2 = self.make_chunk(doc, "编号 CR-15 的审批流程。", seq=1)
        other = self.make_chunk(doc, "普通候选。", seq=2)
        ranked = [(other, 0.9), (kw1, 0.01), (kw2, 0.005)]
        with patch.object(Config, "KEYWORD_QUOTA", 0), \
                patch.object(VectorStore, "search", return_value=[(other, 0.9)]), \
                patch.object(VectorStore, "keyword_search", return_value=[kw1, kw2]), \
                patch.object(RerankService, "enabled", return_value=True), \
                patch.object(RerankService, "rerank", return_value=ranked):
            hits = RetrievalService.search("CR-14 怎么审批？", limit=5)
        keyword_kept = [hit for hit in hits if hit.chunk_id in {
            kw1.metadata["chunk_id"], kw2.metadata["chunk_id"]}]
        self.assertEqual(len(keyword_kept), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
