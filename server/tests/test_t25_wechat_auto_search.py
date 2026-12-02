"""T25 offline checks: automatic WeChat local-KB probe with grounded evidence.

Synthetic in-memory SQLite and mocked retrieval/Ollama only.  No MySQL, Chroma,
Ollama, real upload directory, live WeChat message or gateway is touched.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from . import test_t09_integration as fixtures
else:  # pragma: no cover - direct execution fallback
    import test_t09_integration as fixtures

from services import local_summary as summary
from services.evidence import (
    filter_evidence,
    has_reliable_evidence,
    is_answer_evidence,
)
from services.integration_service import IntegrationService
from services.retrieval_service import RetrievalHit, RetrievalService
from services.vector_store import VectorStore

BODY = "员工每年享有 5 天年假，入职满一年后生效。"
TOC = "目录\n一、总则 ...... 3\n二、年假 ...... 5"
SECRET = "另一份同名文档的机密内容不应出现。"


def _hit(row: dict) -> RetrievalHit:
    return RetrievalHit(
        chunk_id=row.get("chunk_id", "1:v1:c0"),
        doc_id=row.get("doc_id"),
        file_name=row.get("file_name", "员工手册.pdf"),
        section=row.get("section", ""),
        content=row.get("content", ""),
        version=1, score=0.9, score_type="rerank",
    )


class EvidenceGuardTests(fixtures.T09AppBase):
    def test_toc_and_bare_headings_are_not_evidence(self):
        rows = [
            {"content": TOC, "section": "员工手册.pdf > 目录"},
            {"content": "年假", "section": "员工手册.pdf > 年假"},
            {"content": "## 年假", "section": "员工手册.pdf > 年假"},
            {"content": "1.2 年假", "section": "员工手册.pdf"},
        ]
        for row in rows:
            with self.subTest(row=row):
                self.assertFalse(is_answer_evidence(row["content"], row["section"]))
        self.assertEqual(filter_evidence(rows), [])

    def test_toc_without_dot_leaders_is_still_rejected_but_data_is_kept(self):
        self.assertFalse(is_answer_evidence("一、总则 3\n二、年假 5", "员工手册"))
        self.assertFalse(is_answer_evidence("1.2 年假 5\n1.3 病假 7", "员工手册"))
        self.assertTrue(is_answer_evidence(
            "2024 年营收 100\n2025 年营收 200", "财务"))

    def test_real_body_and_short_fact_are_evidence(self):
        for content, section in (
            (BODY, "员工手册.pdf > 年假"),
            ("年假：5 天", "员工手册.pdf > 年假"),
            ("| 项目 | 天数 |\n| --- | --- |\n| 年假 | 5 |",
             "员工手册.pdf > 假期表"),
        ):
            with self.subTest(content=content):
                self.assertTrue(is_answer_evidence(content, section))

    def test_reliable_evidence_requires_body_text(self):
        self.assertFalse(has_reliable_evidence(
            [{"content": "目录", "section": "目录"}]))
        self.assertFalse(has_reliable_evidence(
            [{"content": "5天", "section": "年假"}]))
        self.assertTrue(has_reliable_evidence(
            [{"content": BODY, "section": "年假"}]))


class AutoProbeApiTests(fixtures.T09AppBase):
    def post_summarize(self, question: str = "年假怎么规定？", **extra):
        return self.client.post(
            "/api/integration/summarize",
            json={"question": question, "kb_id": self.kb1.id, **extra},
            headers=self.int_headers(),
        )

    def test_auto_probe_busy_skips_retrieval_and_model(self):
        with (
            patch.object(summary.ResourceScheduler, "status",
                         return_value={"busy": True}),
            patch.object(IntegrationService, "search") as search,
            patch.object(summary, "ChatOllama") as model,
        ):
            data = self.post_summarize(auto_probe=True).get_json()["data"]
        self.assertEqual(data, {
            "status": "busy", "answer": "", "sources": [], "excerpts": [],
        })
        search.assert_not_called()
        model.assert_not_called()

    def test_auto_probe_flag_must_be_boolean(self):
        response = self.post_summarize(auto_probe="yes")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["data"]["error_code"], "invalid_request")

    def test_auto_probe_filters_toc_and_answers_from_body(self):
        toc = {"chunk_id": f"{self.doc1.id}:v1:c0", "doc_id": self.doc1.id,
               "file_name": "员工手册.pdf", "section": "员工手册.pdf > 目录",
               "content": TOC}
        body = {"chunk_id": f"{self.doc1.id}:v1:c1", "doc_id": self.doc1.id,
                "file_name": "员工手册.pdf", "section": "员工手册.pdf > 年假",
                "content": BODY}
        with (
            patch.object(summary.ResourceScheduler, "status",
                         return_value={"busy": False}),
            patch.object(summary.ResourceScheduler, "acquire",
                         return_value=SimpleNamespace(
                             lease_id="synthetic", owner="integration:local-summary")),
            patch.object(summary.ResourceScheduler, "release"),
            patch.object(summary.IntegrationService, "search",
                         return_value={"results": [toc, body]}) as search,
            patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
            patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
            patch.object(summary, "ChatOllama") as factory,
        ):
            factory.return_value.invoke.return_value.content = "员工每年享有 5 天年假。"
            data = self.post_summarize(auto_probe=True).get_json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertEqual([row["content"] for row in data["excerpts"]], [BODY])
        search.assert_called_once()
        self.assertEqual(search.call_args.kwargs["kb_id"], self.kb1.id)
        self.assertEqual(search.call_args.kwargs["limit"], 6)
        self.assertIsNone(search.call_args.kwargs["doc_ids"])
        prompt = factory.return_value.invoke.call_args.args[0][1][1]
        self.assertIn(BODY, prompt)
        self.assertNotIn(TOC, prompt)
        factory.return_value.invoke.assert_called_once()

    def test_toc_only_probe_returns_no_match_without_model(self):
        toc = {"chunk_id": f"{self.doc1.id}:v1:c0", "doc_id": self.doc1.id,
               "file_name": "员工手册.pdf", "section": "员工手册.pdf > 目录",
               "content": TOC}
        with (
            patch.object(summary.ResourceScheduler, "status",
                         return_value={"busy": False}),
            patch.object(summary.ResourceScheduler, "acquire") as acquire,
            patch.object(summary.IntegrationService, "search",
                         return_value={"results": [toc]}),
            patch.object(summary, "ChatOllama") as model,
        ):
            data = self.post_summarize(auto_probe=True).get_json()["data"]
        self.assertEqual(data["status"], "no_match")
        self.assertEqual(data["excerpts"], [])
        acquire.assert_not_called()
        model.assert_not_called()

    def test_same_name_document_in_other_scope_is_excluded(self):
        same = fixtures.Document(
            kb_id=self.kb2.id, file_name="allowed.txt",
            file_path="tests/.runtime/t09/allowed-other.txt",
            file_type="txt", file_size=10, chunk_count=1,
            status=fixtures.Document.STATUS_DONE, uploaded_by=self.user.id)
        fixtures.db.session.add(same)
        fixtures.db.session.commit()
        allowed = {"chunk_id": f"{self.doc1.id}:v1:c0", "doc_id": self.doc1.id,
                   "file_name": "allowed.txt", "section": "制度", "content": BODY}
        other = {"chunk_id": f"{same.id}:v1:c0", "doc_id": same.id,
                 "file_name": "allowed.txt", "section": "制度", "content": SECRET}
        with (
            patch.object(summary.ResourceScheduler, "status",
                         return_value={"busy": False}),
            patch.object(summary.ResourceScheduler, "acquire",
                         return_value=SimpleNamespace(
                             lease_id="synthetic", owner="integration:local-summary")),
            patch.object(summary.ResourceScheduler, "release"),
            patch.object(summary.IntegrationService, "document_excerpts",
                         return_value={"status_name": "indexed",
                                       "active_version": 1, "excerpts": []}),
            patch.object(summary.IntegrationService, "search",
                         return_value={"results": [allowed, other]}),
            patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
            patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
            patch.object(summary, "ChatOllama") as factory,
        ):
            factory.return_value.invoke.return_value.content = "员工每年享有 5 天年假。"
            data = self.post_summarize(doc_id=self.doc1.id).get_json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertEqual([row["content"] for row in data["excerpts"]], [BODY])
        self.assertNotIn(SECRET, str(data))
        prompt = factory.return_value.invoke.call_args.args[0][1][1]
        self.assertIn(BODY, prompt)
        self.assertNotIn(SECRET, prompt)

    def test_search_filters_toc_and_bare_heading(self):
        body = _hit({"chunk_id": f"{self.doc1.id}:v1:c0", "doc_id": self.doc1.id,
                     "file_name": "allowed.txt", "section": "制度", "content": BODY})
        toc = _hit({"chunk_id": f"{self.doc1.id}:v1:c1", "doc_id": self.doc1.id,
                    "file_name": "allowed.txt", "section": "目录", "content": TOC})
        heading = _hit({"chunk_id": f"{self.doc1.id}:v1:c2", "doc_id": self.doc1.id,
                        "file_name": "allowed.txt", "section": "制度",
                        "content": "制度"})
        with patch.object(RetrievalService, "search",
                          return_value=[body, toc, heading]):
            response = self.client.post(
                "/api/integration/search",
                json={"query": "年假", "kb_id": self.kb1.id, "limit": 5},
                headers=self.int_headers(),
            )
        self.assertEqual(response.status_code, 200)
        results = response.get_json()["data"]["results"]
        self.assertEqual([row["content"] for row in results], [BODY])

    def test_document_excerpts_filter_toc_and_bare_heading(self):
        self.version1.expected_chunk_count = 3
        self.version1.chunk_count = 3
        self.doc1.chunk_count = 3
        fixtures.db.session.commit()
        ver_key = f"{self.doc1.id}:v1"
        rows = {}
        for seq, content, section in (
            (0, TOC, "目录"),
            (1, BODY, "员工手册 > 年假"),
            (2, "年假", "员工手册 > 年假"),
        ):
            chunk_id = f"{self.doc1.id}:v1:c{seq}"
            rows[chunk_id] = {
                "id": chunk_id, "content": content,
                "metadata": {"doc_id": self.doc1.id, "kb_id": self.kb1.id,
                             "version": 1, "ver_key": ver_key,
                             "chunk_id": chunk_id, "seq": seq,
                             "section": section, "page": seq + 1},
            }
        with patch.object(VectorStore, "get_chunks", return_value=rows):
            response = self.client.get(
                f"/api/integration/documents/{self.doc1.id}/excerpts?limit=3",
                headers=self.int_headers())
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual([row["seq"] for row in data["excerpts"]], [1])
        self.assertEqual(data["excerpts"][0]["content"], BODY)
