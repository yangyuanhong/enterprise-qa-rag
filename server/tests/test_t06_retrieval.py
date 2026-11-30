"""T06 offline checks: shared retrieval, filters, dedupe and search API.

The tests use an in-memory SQLite database and patched vector/keyword results.
They do not connect to MySQL, Chroma, Ollama, the real ``server/uploads`` or
``server/chroma_db``.

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t06_retrieval -v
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

from api.search import search_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import Document, DocumentVersion, KnowledgeBase, User  # noqa: E402
from services.agent_service import AgentService  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.index_version_service import IndexVersionService  # noqa: E402
from services.rerank_service import RerankService  # noqa: E402
from services.retrieval_service import (  # noqa: E402
    KEYWORD_RE,
    RetrievalHit,
    RetrievalService,
)
from services.vector_store import VectorStore  # noqa: E402


class T06Base(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t06-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.app.register_blueprint(search_bp, url_prefix="/api/search")

        self.kb = KnowledgeBase(name="T06 合成知识库", description="")
        self.user = User(username="t06_user", password=AuthService.md5("x"),
                         nickname="T06", role="user", status=1)
        db.session.add_all([self.kb, self.user])
        db.session.commit()
        self.token = AuthService.create_token(self.user)
        self.headers = {"Authorization": f"Bearer {self.token}"}
        self.client = self.app.test_client()

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make_doc(self, name: str = "t06.txt", kb_id: int | None = None) -> Document:
        doc = Document(
            kb_id=kb_id or self.kb.id,
            file_name=name,
            file_path=f"uploads/{name}",
            file_type="txt",
            file_size=10,
            status=Document.STATUS_DONE,
        )
        db.session.add(doc)
        db.session.commit()
        return doc

    def make_version(self, doc: Document, version_no: int = 1, *,
                     status: str = DocumentVersion.STATUS_READY,
                     chunk_count: int = 2, expected: int = 2,
                     active: bool = True) -> DocumentVersion:
        version = DocumentVersion(
            doc_id=doc.id,
            version_no=version_no,
            status=status,
            chunk_count=chunk_count,
            expected_chunk_count=expected,
        )
        db.session.add(version)
        db.session.flush()
        if active:
            doc.active_version_id = version.id
            doc.chunk_count = chunk_count
        db.session.commit()
        return version

    def make_chunk(self, doc: Document, content: str, *, version_no: int = 1,
                   seq: int = 0, section: str = "第一章", page=None,
                   file_name: str | None = None) -> LCDocument:
        metadata = {
            "kb_id": doc.kb_id,
            "doc_id": doc.id,
            "file_name": file_name or doc.file_name,
            "version": version_no,
            "ver_key": IndexVersionService.ver_key(doc.id, version_no),
            "chunk_id": IndexVersionService.stable_chunk_id(doc.id, version_no, seq),
            "seq": seq,
            "section": section,
        }
        if page is not None:
            metadata["page"] = page
        return LCDocument(page_content=content, metadata=metadata)

    @staticmethod
    def fake_search(docs):
        return [(doc, score) for doc, score in docs]


class T06RetrievalTests(T06Base):
    def test_chinese_result_contains_required_fields_and_optional_page(self) -> None:
        doc = self.make_doc("读书笔记.txt")
        self.make_version(doc)
        with_page = self.make_chunk(doc, "番茄钟包含 25 分钟专注和 5 分钟休息。", page="7")
        without_page = self.make_chunk(
            doc, "作者建议每天最多完成 8 个番茄钟。", seq=1, section="第二章")

        with patch.object(VectorStore, "search",
                          return_value=[(with_page, 0.91), (without_page, 0.77)]), \
                patch.object(VectorStore, "keyword_search", return_value=[]) as keyword, \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("番茄工作法讲了什么？", limit=5)

        self.assertEqual(keyword.call_count, 0)
        self.assertEqual(len(hits), 2)
        first = hits[0].to_dict()
        self.assertEqual(first["chunk_id"], with_page.metadata["chunk_id"])
        self.assertEqual(first["doc_id"], doc.id)
        self.assertEqual(first["file_name"], "读书笔记.txt")
        self.assertEqual(first["section"], "第一章")
        self.assertEqual(first["content"], with_page.page_content)
        self.assertEqual(first["version"], 1)
        self.assertEqual(first["score_type"], "vector")
        self.assertEqual(first["page"], 7)
        self.assertNotIn("page", hits[1].to_dict())
        self.assertEqual(hits[1].score_type, "vector")

    def test_exact_same_body_is_deduped_and_keeps_both_provenances(self) -> None:
        doc_a = self.make_doc("a.txt")
        doc_b = self.make_doc("b.txt")
        self.make_version(doc_a)
        self.make_version(doc_b)
        shared = "共同正文：设备 EQ-204 由李明负责。"
        chunk_a = self.make_chunk(doc_a, shared)
        chunk_b = self.make_chunk(doc_b, shared)

        with patch.object(VectorStore, "search",
                          return_value=[(chunk_a, 0.8)]), \
                patch.object(VectorStore, "keyword_search",
                            return_value=[chunk_a, chunk_b]), \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("EQ-204 的负责人是谁？", limit=5)

        # 完全相同的正文只返回一条，节省 RAG 上下文和返回名额。
        self.assertEqual(len(hits), 1)
        representative = hits[0]
        self.assertEqual(representative.chunk_id, chunk_a.metadata["chunk_id"])
        self.assertEqual(representative.doc_id, doc_a.id)
        self.assertEqual(representative.file_name, "a.txt")
        self.assertEqual(representative.content, shared)
        # 但另一条授权来源没有被丢掉：它的稳定 ID 和归属仍可追溯/引用。
        self.assertEqual(representative.duplicate_chunk_ids,
                         (chunk_b.metadata["chunk_id"],))
        self.assertEqual(len(representative.duplicate_sources), 1)
        duplicate = representative.duplicate_sources[0]
        self.assertEqual(duplicate["chunk_id"], chunk_b.metadata["chunk_id"])
        self.assertEqual(duplicate["doc_id"], doc_b.id)
        self.assertEqual(duplicate["file_name"], "b.txt")
        self.assertEqual(duplicate["section"], "第一章")
        self.assertEqual(duplicate["version"], 1)
        self.assertEqual(
            representative.to_dict()["duplicate_chunk_ids"],
            [chunk_b.metadata["chunk_id"]],
        )
        # 向量和关键词都命中 chunk_a，只能保留一条。
        self.assertEqual(sum(1 for hit in hits
                             if hit.chunk_id == chunk_a.metadata["chunk_id"]), 1)

    def test_duplicate_body_does_not_consume_limit_after_rerank(self) -> None:
        doc = self.make_doc()
        self.make_version(doc)
        duplicate_a = self.make_chunk(doc, "完全相同的正文。", seq=0)
        duplicate_b = self.make_chunk(doc, "完全相同的正文。", seq=1)
        unique = self.make_chunk(doc, "不同的正文。", seq=2)
        ranked = [(duplicate_a, 0.9), (duplicate_b, 0.8), (unique, 0.7)]

        with patch.object(VectorStore, "search",
                          return_value=[(d, s) for d, s in ranked]), \
                patch.object(VectorStore, "keyword_search", return_value=[]), \
                patch.object(RerankService, "enabled", return_value=True), \
                patch.object(RerankService, "rerank", return_value=ranked):
            hits = RetrievalService.search("正文问题", limit=2)

        # 去重发生在排序之后、limit 之前：重复片段不能占掉第二个名额。
        self.assertEqual([hit.chunk_id for hit in hits],
                         [duplicate_a.metadata["chunk_id"],
                          unique.metadata["chunk_id"]])
        self.assertEqual(hits[0].duplicate_chunk_ids,
                         (duplicate_b.metadata["chunk_id"],))

    def test_same_text_with_different_context_prefix_keeps_both_sources(self) -> None:
        doc = self.make_doc()
        self.make_version(doc)
        first = self.make_chunk(doc, "第一章 > 总则\n相同正文。", seq=0,
                                section="第一章 > 总则")
        second = self.make_chunk(doc, "第二章 > 总则\n相同正文。", seq=1,
                                 section="第二章 > 总则")

        with patch.object(VectorStore, "search",
                          return_value=[(first, 0.9), (second, 0.8)]), \
                patch.object(VectorStore, "keyword_search", return_value=[]), \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("总则讲什么？", limit=5)

        self.assertEqual([hit.chunk_id for hit in hits], [first.metadata["chunk_id"]])
        self.assertEqual(hits[0].duplicate_chunk_ids, (second.metadata["chunk_id"],))
        self.assertEqual(hits[0].duplicate_sources[0]["section"], "第二章 > 总则")

    def test_exact_body_dedupe_does_not_normalize_text(self) -> None:
        doc = self.make_doc()
        self.make_version(doc)
        exact = self.make_chunk(doc, "Alpha 正文。", seq=0)
        lower = self.make_chunk(doc, "alpha 正文。", seq=1)
        spaced = self.make_chunk(doc, "Alpha  正文。", seq=2)

        with patch.object(VectorStore, "search",
                          return_value=[(exact, 0.9), (lower, 0.8), (spaced, 0.7)]), \
                patch.object(VectorStore, "keyword_search", return_value=[]), \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("正文", limit=5)

        # 不做大小写折叠、空白归一化或模糊匹配。
        self.assertEqual(len(hits), 3)
        self.assertTrue(all(hit.duplicate_chunk_ids == () for hit in hits))

    def test_duplicate_chunk_id_is_deduped(self) -> None:
        doc = self.make_doc()
        self.make_version(doc)
        chunk = self.make_chunk(doc, "同一片段", seq=3)
        with patch.object(VectorStore, "search",
                          return_value=[(chunk, 0.9), (chunk, 0.8)]), \
                patch.object(VectorStore, "keyword_search", return_value=[chunk]), \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("同一片段 10005", limit=5)

        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].chunk_id, chunk.metadata["chunk_id"])

    def test_rerank_disabled_numbered_recall_is_guaranteed_within_limit(self) -> None:
        doc = self.make_doc()
        self.make_version(doc)
        numbered = self.make_chunk(doc, "设备 EQ-204 的负责人是李明。")
        vector_only = self.make_chunk(doc, "与问题无关但向量分数较高。", seq=1)

        with patch.object(VectorStore, "search",
                          return_value=[(vector_only, 0.95)]), \
                patch.object(VectorStore, "keyword_search",
                            return_value=[numbered]) as keyword, \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("EQ-204 的负责人是谁？", limit=1)

        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].chunk_id, numbered.metadata["chunk_id"])
        self.assertEqual(hits[0].score_type, "keyword")
        self.assertIsNone(hits[0].score)
        keyword.assert_called_once()
        self.assertEqual(keyword.call_args.args[0], "EQ-204")
        self.assertEqual(keyword.call_args.kwargs["limit"], Config.KEYWORD_MAX_HITS + 1)

    def test_rerank_disabled_common_keyword_is_ignored(self) -> None:
        doc = self.make_doc()
        self.make_version(doc)
        vector_hit = self.make_chunk(doc, "向量命中的正文。")
        common = [self.make_chunk(doc, f"Python {i}", seq=i) for i in range(1, 5)]

        with patch.object(VectorStore, "search",
                          return_value=[(vector_hit, 0.8)]), \
                patch.object(VectorStore, "keyword_search",
                            return_value=common), \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("Python 是什么？", limit=5)

        self.assertEqual([hit.chunk_id for hit in hits],
                         [vector_hit.metadata["chunk_id"]])

    def test_rerank_enabled_keeps_numbered_hit_below_threshold(self) -> None:
        doc = self.make_doc()
        self.make_version(doc)
        numbered = self.make_chunk(doc, "编号 CR-14 的审批流程。")
        other = self.make_chunk(doc, "普通候选。", seq=1)

        with patch.object(VectorStore, "search",
                          return_value=[(other, 0.9)]), \
                patch.object(VectorStore, "keyword_search",
                            return_value=[numbered]), \
                patch.object(RerankService, "enabled", return_value=True), \
                patch.object(RerankService, "rerank",
                             return_value=[(other, 0.9), (numbered, 0.01)]):
            hits = RetrievalService.search("CR-14 怎么审批？", limit=5)

        self.assertEqual([hit.chunk_id for hit in hits],
                         [other.metadata["chunk_id"], numbered.metadata["chunk_id"]])
        self.assertTrue(all(hit.score_type == "rerank" for hit in hits))


class T06FilterTests(T06Base):
    def test_limited_knowledge_base_and_document_filters_reach_both_paths(self) -> None:
        other_kb = KnowledgeBase(name="另一个知识库", description="")
        db.session.add(other_kb)
        db.session.commit()
        doc = self.make_doc("限定文档.txt")
        other_doc = self.make_doc("其他文档.txt")
        self.make_version(doc)
        self.make_version(other_doc)
        self.make_version(self.make_doc("其他库.txt", kb_id=other_kb.id))
        chunk = self.make_chunk(doc, "限定文档正文")

        with patch.object(VectorStore, "search", return_value=[(chunk, 0.8)]) as vector, \
                patch.object(VectorStore, "keyword_search", return_value=[chunk]) as keyword, \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search(
                "限定文档 10005", kb_id=self.kb.id, doc_ids=[doc.id], limit=3)

        self.assertEqual([hit.doc_id for hit in hits], [doc.id])
        for call in (vector.call_args, keyword.call_args):
            self.assertEqual(call.kwargs["kb_id"], self.kb.id)
            self.assertEqual(call.kwargs["doc_ids"], [doc.id])
            self.assertEqual(call.kwargs["version_keys"],
                             (IndexVersionService.ver_key(doc.id, 1),))

        expected_filter = {"$and": [
            {"kb_id": self.kb.id},
            {"ver_key": {"$in": [IndexVersionService.ver_key(doc.id, 1)]}},
            {"doc_id": {"$in": [doc.id]}},
        ]}
        self.assertEqual(
            VectorStore.build_candidate_filter(self.kb.id, (f"{doc.id}:v1",), [doc.id]),
            expected_filter,
        )

    def test_empty_snapshot_and_empty_doc_filter_short_circuit_chroma(self) -> None:
        doc = self.make_doc()
        # active 指向 writing 版本：不是有效版本，快照必须为空。
        self.make_version(doc, status=DocumentVersion.STATUS_WRITING)

        with patch.object(VectorStore, "search") as vector, \
                patch.object(VectorStore, "keyword_search") as keyword:
            self.assertEqual(RetrievalService.search("10005", limit=3), [])
            self.assertEqual(RetrievalService.search("10005", doc_ids=[]), [])
        vector.assert_not_called()
        keyword.assert_not_called()

    def test_invalid_versions_are_hidden_from_snapshot_and_results(self) -> None:
        valid = self.make_doc("valid.txt")
        self.make_version(valid, version_no=1, chunk_count=2, expected=2)
        writing = self.make_doc("writing.txt")
        self.make_version(writing, version_no=1, status=DocumentVersion.STATUS_WRITING)
        failed = self.make_doc("failed.txt")
        self.make_version(failed, version_no=1, status=DocumentVersion.STATUS_FAILED)
        retired = self.make_doc("retired.txt")
        self.make_version(retired, version_no=1, status=DocumentVersion.STATUS_RETIRED)
        mismatch = self.make_doc("mismatch.txt")
        self.make_version(mismatch, version_no=1, chunk_count=1, expected=2)

        snapshot = IndexVersionService.capture_snapshot(self.kb.id)
        self.assertEqual(snapshot.version_keys,
                         (IndexVersionService.ver_key(valid.id, 1),))
        self.assertEqual(snapshot.active_versions, {valid.id: 1})

        chunk = self.make_chunk(valid, "有效版本正文")
        with patch.object(VectorStore, "search", return_value=[(chunk, 0.8)]), \
                patch.object(VectorStore, "keyword_search", return_value=[]), \
                patch.object(RerankService, "enabled", return_value=False):
            hits = RetrievalService.search("有效版本讲了什么", limit=3)
        self.assertEqual([hit.doc_id for hit in hits], [valid.id])

    def test_keyword_extraction_keeps_codes_and_dates(self) -> None:
        self.assertEqual(
            RetrievalService.extract_keyword_terms(
                "EQ-204 在 2026-03-05 的记录，编号 10005，引用 jQuery"),
            ["EQ-204", "2026-03-05", "10005", "jQuery"],
        )
        self.assertEqual(RetrievalService.extract_keyword_terms("只有中文问题"), [])
        self.assertTrue(KEYWORD_RE.search("CR-14"))


class T06AgentCompatibilityTests(T06Base):
    def test_agent_sources_keep_old_fields_and_do_not_merge_same_text(self) -> None:
        hit_a = RetrievalHit(
            chunk_id="1:v1:c0", doc_id=1, file_name="a.txt", section="章节 A",
            content="同一段正文", version=1, score=0.81234, score_type="vector")
        hit_b = RetrievalHit(
            chunk_id="2:v1:c0", doc_id=2, file_name="b.txt", section="章节 B",
            content="同一段正文", version=1, score=0.5, score_type="vector")
        sources: list = []

        with patch("services.agent_service.RetrievalService.search",
                   return_value=[hit_a, hit_b]):
            context = AgentService._retrieve("同一段正文", None, sources)

        self.assertIn("a.txt", context)
        self.assertIn("b.txt", context)
        self.assertEqual(len(sources), 2)
        for source in sources:
            self.assertIn("file_name", source)
            self.assertIn("content", source)
            self.assertIn("score", source)
            self.assertIn("chunk_id", source)
            self.assertIn("doc_id", source)
            self.assertIn("section", source)
            self.assertIn("version", source)
            self.assertIn("score_type", source)
            self.assertNotIn("page", source)
        self.assertEqual(sources[0]["score"], 0.812)

        # 同一 chunk_id 再次进入上下文时不重复追加来源。
        with patch("services.agent_service.RetrievalService.search",
                   return_value=[hit_a, hit_b]):
            AgentService._retrieve("同一段正文", None, sources)
        self.assertEqual(len(sources), 2)

    def test_sse_sources_event_shape_is_unchanged(self) -> None:
        event = AgentService._sse({"type": "sources", "sources": [
            {"file_name": "old.txt", "content": "旧记录", "score": 0.61},
            {"file_name": "new.txt", "content": "新记录", "score": 0.5,
             "chunk_id": "1:v1:c0", "doc_id": 1, "section": "章节",
             "version": 1, "score_type": "vector"},
        ]})
        self.assertTrue(event.startswith("data: "))
        self.assertTrue(event.endswith("\n\n"))
        self.assertIn('"type": "sources"', event)
        self.assertIn('"file_name": "old.txt"', event)


class T06SearchApiTests(T06Base):
    def _hit(self) -> RetrievalHit:
        return RetrievalHit(
            chunk_id="9:v2:c1", doc_id=9, file_name="api.txt", section="接口章节",
            content="接口返回的真实原文", version=2, score=0.7777,
            score_type="vector", page=3)

    def test_login_is_required(self) -> None:
        response = self.client.post("/api/search", json={"query": "10005"})
        self.assertEqual(response.status_code, 401)
        self.assertNotEqual(response.get_json()["code"], 0)

    def test_logged_in_user_can_search_with_filters_and_limit(self) -> None:
        hit = self._hit()
        with patch.object(RetrievalService, "search", return_value=[hit]) as service, \
                patch.object(RetrievalService, "rerank_enabled", return_value=False):
            response = self.client.post(
                "/api/search",
                json={"query": "接口问题", "kb_id": self.kb.id,
                      "doc_ids": [9, 9], "limit": 3},
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        data = body["data"]
        self.assertFalse(data["rerank_enabled"])
        self.assertEqual(data["doc_ids"], [9])
        self.assertEqual(data["limit"], 3)
        self.assertEqual(data["results"][0]["chunk_id"], "9:v2:c1")
        self.assertEqual(data["results"][0]["page"], 3)
        service.assert_called_once_with(
            "接口问题", kb_id=self.kb.id, doc_ids=[9], limit=3)

    def test_invalid_inputs_are_rejected(self) -> None:
        cases = [
            {"query": "   "},
            {"query": "10005", "limit": 0},
            {"query": "10005", "limit": 21},
            {"query": "10005", "limit": True},
            {"query": "10005", "doc_ids": "9"},
            {"query": "10005", "doc_ids": [0]},
            {"query": "10005", "kb_id": 999999},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                response = self.client.post(
                    "/api/search", json=payload, headers=self.headers)
                body = response.get_json()
                self.assertEqual(body["code"], 1, body)
                self.assertIsNone(body["data"])

    def test_page_is_absent_when_parser_did_not_provide_it(self) -> None:
        hit = RetrievalHit(
            chunk_id="9:v2:c2", doc_id=9, file_name="api.txt", section="",
            content="没有页码", version=2, score=None, score_type="keyword")
        result = hit.to_dict()
        self.assertNotIn("page", result)
        self.assertIsNone(result["score"])
        self.assertEqual(result["score_type"], "keyword")
        # 没有合并任何重复片段时，旧结构保持不变，不输出空的新字段。
        self.assertNotIn("duplicate_chunk_ids", result)
        self.assertNotIn("duplicate_sources", result)

    def test_exact_body_duplicate_provenance_reaches_search_api(self) -> None:
        hit = RetrievalHit(
            chunk_id="9:v2:c1", doc_id=9, file_name="api.txt", section="接口章节",
            content="接口返回的真实原文", version=2, score=0.7777,
            score_type="vector", page=3,
            duplicate_chunk_ids=("10:v1:c0",),
            duplicate_sources=({"chunk_id": "10:v1:c0", "doc_id": 10,
                                "file_name": "copy.txt", "section": "副本章节",
                                "version": 1},),
        )
        with patch.object(RetrievalService, "search", return_value=[hit]), \
                patch.object(RetrievalService, "rerank_enabled", return_value=False):
            response = self.client.post(
                "/api/search", json={"query": "接口问题", "limit": 3},
                headers=self.headers)

        self.assertEqual(response.status_code, 200)
        result = response.get_json()["data"]["results"][0]
        # 主字段仍是代表片段，旧调用方读取方式不变。
        self.assertEqual(result["chunk_id"], "9:v2:c1")
        self.assertEqual(result["doc_id"], 9)
        self.assertEqual(result["file_name"], "api.txt")
        self.assertEqual(result["content"], "接口返回的真实原文")
        self.assertEqual(result["page"], 3)
        # 被合并来源的稳定 ID 和归属保留在新增字段里。
        self.assertEqual(result["duplicate_chunk_ids"], ["10:v1:c0"])
        self.assertEqual(result["duplicate_sources"][0]["file_name"], "copy.txt")
        self.assertEqual(result["duplicate_sources"][0]["doc_id"], 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
