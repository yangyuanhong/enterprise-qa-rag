"""T07a offline checks: answer citations, stream filtering and history compatibility.

The tests use an in-memory SQLite database and a fake LangChain agent. They do
not connect to MySQL, Chroma, Ollama, the real ``server/uploads`` or
``server/chroma_db``.

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t07a_citations -v
"""
from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from langchain_core.messages import AIMessageChunk

SERVER_DIR = Path(__file__).resolve().parents[1]
CLIENT_DIR = SERVER_DIR.parent / "client"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.chat import chat_bp  # noqa: E402
from extensions import db  # noqa: E402
from models import ChatMessage, ChatSession, User  # noqa: E402
from services.agent_service import (  # noqa: E402
    NOT_FOUND_TEXT,
    AgentService,
    CitationStreamFilter,
)
from services.auth_service import AuthService  # noqa: E402
from services.retrieval_service import RetrievalHit  # noqa: E402


def make_hit(chunk_id: str, file_name: str = "notes.txt",
             content: str = "原文片段", score: float | None = 0.8) -> RetrievalHit:
    return RetrievalHit(
        chunk_id=chunk_id,
        doc_id=1,
        file_name=file_name,
        section="第一章",
        content=content,
        version=1,
        score=score,
        score_type="vector" if score is not None else "keyword",
    )


def make_source(chunk_id: str, *, in_context: bool = True) -> dict:
    return {
        "file_name": f"{chunk_id}.txt",
        "content": f"正文 {chunk_id}",
        "chunk_id": chunk_id,
        "doc_id": 1,
        "section": "第一章",
        "version": 1,
        "score": 0.8,
        "score_type": "vector",
        "in_context": in_context,
        "cited": False,
    }


def parse_sse(raw_events: list[str]) -> list[dict]:
    events = []
    for raw in raw_events:
        assert raw.startswith("data: ") and raw.endswith("\n\n"), raw
        events.append(json.loads(raw[len("data: "):].strip()))
    return events


class FakeAgent:
    """Minimal stand-in for the LangGraph agent; can invoke the real search tool."""

    def __init__(self, tools, tokens, tool_queries=()):
        self.tools = tools
        self.tokens = tokens
        self.tool_queries = tool_queries

    def stream(self, inputs, stream_mode):
        for query in self.tool_queries:
            self.tools[0].invoke({"query": query})
        for token in self.tokens:
            yield AIMessageChunk(content=token), {"langgraph_node": "model"}


class T07aBase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t07a-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.app.register_blueprint(chat_bp, url_prefix="/api/chat")

        self.user = User(username="t07a_user", password=AuthService.md5("x"),
                         nickname="T07a", role="user", status=1)
        db.session.add(self.user)
        db.session.commit()
        self.token = AuthService.create_token(self.user)
        self.headers = {"Authorization": f"Bearer {self.token}"}
        self.client = self.app.test_client()

        self.session = ChatSession(user_id=self.user.id, title="新对话")
        db.session.add(self.session)
        db.session.commit()

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def run_stream(self, tokens, search_side_effect, tool_queries=()):
        """Run the real stream_answer with a fake agent and patched retrieval."""
        captured = {}

        def fake_create_agent(*, model, tools, system_prompt):
            captured["tools"] = tools
            captured["system_prompt"] = system_prompt
            return FakeAgent(tools, tokens, tool_queries)

        def fake_search(query, **kwargs):
            return search_side_effect(query, **kwargs)

        with patch.object(AgentService, "_build_llm", return_value=object()), \
                patch("services.agent_service.create_agent",
                      side_effect=fake_create_agent), \
                patch.object(AgentService, "_retrieve",
                             wraps=AgentService._retrieve):
            with patch("services.agent_service.RetrievalService.search",
                       side_effect=fake_search):
                raw = list(AgentService.stream_answer(
                    self.session.id, "本轮问题"))
        return parse_sse(raw), captured

    def persisted_assistant(self) -> ChatMessage:
        return (ChatMessage.query
                .filter_by(session_id=self.session.id, role="assistant")
                .order_by(ChatMessage.id.desc()).first())


class T07aContextTests(T07aBase):
    def test_retrieval_context_exposes_stable_chunk_id_and_source_flags(self) -> None:
        hit = make_hit("1:v1:c0", content="番茄钟包含 25 分钟专注。")
        sources: list = []
        with patch("services.agent_service.RetrievalService.search",
                   return_value=[hit]):
            context = AgentService._retrieve("番茄钟", None, sources)

        self.assertIn("来源：notes.txt", context)
        self.assertIn("片段ID：1:v1:c0", context)
        self.assertIn("番茄钟包含 25 分钟专注。", context)
        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertEqual(source["chunk_id"], "1:v1:c0")
        self.assertEqual(source["file_name"], "notes.txt")
        self.assertEqual(source["content"], "番茄钟包含 25 分钟专注。")
        self.assertEqual(source["score"], 0.8)
        self.assertIs(source["in_context"], True)
        self.assertIs(source["cited"], False)
        self.assertNotIn("citation_index", source)

    def test_history_strips_display_links_before_sending_to_model(self) -> None:
        db.session.add(ChatMessage(
            session_id=self.session.id, role="assistant",
            content="上一轮答案[1](#cite-1:v1:c0)。",
            sources=[make_source("1:v1:c0", in_context=True)]))
        db.session.commit()

        history = AgentService._load_history(self.session.id)
        self.assertEqual(history[-1].content, "上一轮答案。")

    def test_duplicate_chunk_is_not_added_twice_but_stays_in_context(self) -> None:
        hit = make_hit("1:v1:c0")
        sources: list = []
        with patch("services.agent_service.RetrievalService.search",
                   return_value=[hit]):
            AgentService._retrieve("第一次", None, sources)
            AgentService._retrieve("第二次", None, sources)
        self.assertEqual(len(sources), 1)
        self.assertIs(sources[0]["in_context"], True)

    def test_retrieval_context_preserves_merged_source_provenance(self) -> None:
        hit = replace(
            make_hit("1:v1:c0", content="完全相同的正文"),
            duplicate_chunk_ids=("2:v1:c0",),
            duplicate_sources=({"chunk_id": "2:v1:c0", "doc_id": 2,
                                "file_name": "copy.txt", "section": "副本章节",
                                "version": 1},),
        )
        sources: list = []
        with patch("services.agent_service.RetrievalService.search",
                   return_value=[hit]):
            context = AgentService._retrieve("重复正文", None, sources)

        self.assertIn("片段ID：1:v1:c0", context)
        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertEqual(source["chunk_id"], "1:v1:c0")
        self.assertEqual(source["file_name"], "notes.txt")
        self.assertEqual(source["duplicate_chunk_ids"], ["2:v1:c0"])
        self.assertEqual(source["duplicate_sources"][0]["file_name"], "copy.txt")
        self.assertEqual(source["duplicate_sources"][0]["doc_id"], 2)

    def test_tool_result_using_an_alias_merges_into_existing_source(self) -> None:
        representative = replace(
            make_hit("1:v1:c0", content="完全相同的正文"),
            duplicate_chunk_ids=("2:v1:c0",),
            duplicate_sources=({"chunk_id": "2:v1:c0", "doc_id": 2,
                                "file_name": "copy.txt", "section": "副本章节",
                                "version": 1},),
        )
        alias_hit = make_hit("2:v1:c0", file_name="copy.txt",
                             content="完全相同的正文")
        sources: list = []
        with patch("services.agent_service.RetrievalService.search",
                   side_effect=[[representative], [alias_hit]]):
            AgentService._retrieve("第一次", None, sources)
            AgentService._retrieve("第二次", None, sources)

        # 第二次检索可能因为排序变化把别名当成代表；不能再新增一条来源。
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["chunk_id"], "1:v1:c0")
        self.assertIn("2:v1:c0", sources[0]["duplicate_chunk_ids"])


class T07aFilterTests(unittest.TestCase):
    def test_marker_split_across_tokens_is_reassembled_and_rewritten(self) -> None:
        sources = [make_source("1:v1:c0"), make_source("2:v1:c0")]
        stream = CitationStreamFilter(sources)
        pieces = [
            "答案一[[ci",
            "te:1:v1:c0]]；答案二[[cite:",
            "2:v1:c0]]。",
        ]
        rendered = "".join(stream.feed(piece) for piece in pieces) + stream.flush()

        self.assertEqual(
            rendered,
            "答案一[1](#cite-1:v1:c0)；答案二[2](#cite-2:v1:c0)。",
        )
        self.assertNotIn("[[cite:", rendered)
        self.assertEqual(stream.cited_ids, ["1:v1:c0", "2:v1:c0"])
        self.assertEqual(stream.invalid_ids, [])

        stream.mark_sources()
        self.assertEqual(sources[0]["citation_index"], 1)
        self.assertEqual(sources[1]["citation_index"], 2)
        self.assertIs(sources[0]["cited"], True)
        self.assertIs(sources[1]["cited"], True)

    def test_forged_out_of_context_and_uncitable_ids_are_dropped(self) -> None:
        sources = [
            make_source("1:v1:c0"),
            make_source("2:v1:c0", in_context=False),
        ]
        stream = CitationStreamFilter(sources)
        rendered = stream.feed(
            "有效[[cite:1:v1:c0]] 伪造[[cite:9:v9:c9]] "
            "未进入上下文[[cite:2:v1:c0]] 非法[[cite:../etc/passwd]]"
        ) + stream.flush()

        self.assertEqual(rendered, "有效[1](#cite-1:v1:c0) 伪造 未进入上下文 非法")
        self.assertEqual(stream.cited_ids, ["1:v1:c0"])
        self.assertEqual(
            stream.invalid_ids, ["9:v9:c9", "2:v1:c0", "../etc/passwd"])

        stream.mark_sources()
        self.assertIs(sources[0]["cited"], True)
        self.assertIs(sources[1]["cited"], False)
        self.assertNotIn("citation_index", sources[1])

    def test_duplicate_marker_reuses_index_and_incomplete_marker_is_not_shown(self) -> None:
        sources = [make_source("1:v1:c0")]
        stream = CitationStreamFilter(sources)
        self.assertEqual(
            stream.feed("引用[[cite:1:v1:c0]]再次[[cite:1:v1:c0]]"),
            "引用[1](#cite-1:v1:c0)再次[1](#cite-1:v1:c0)",
        )
        # 未闭合标记在流结束时丢弃，绝不当作有效引用或原样展示。
        self.assertEqual(stream.feed("未闭合[[cite:1:v9:c9"), "未闭合")
        self.assertEqual(stream.flush(), "")
        self.assertEqual(stream.invalid_ids, ["1:v9:c9"])

    def test_uppercase_and_whitespace_inside_marker_are_accepted(self) -> None:
        sources = [make_source("1:v1:c0")]
        stream = CitationStreamFilter(sources)
        self.assertEqual(
            stream.feed("答案[[CITE: 1:v1:c0 ]]"),
            "答案[1](#cite-1:v1:c0)",
        )
        stream.mark_sources()
        self.assertIs(sources[0]["cited"], True)

    def test_alias_citation_resolves_to_stable_representative(self) -> None:
        source = make_source("1:v1:c0")
        source["duplicate_chunk_ids"] = ["2:v1:c0"]
        source["duplicate_sources"] = [{
            "chunk_id": "2:v1:c0", "doc_id": 2, "file_name": "copy.txt",
            "section": "副本章节", "version": 1,
        }]
        stream = CitationStreamFilter([source])
        rendered = stream.feed("答案[[cite:2:v1:c0]]。") + stream.flush()

        # 模型引用了被合并的别名；链接仍写回稳定代表 ID，避免同文多链接。
        self.assertEqual(rendered, "答案[1](#cite-1:v1:c0)。")
        self.assertEqual(stream.cited_ids, ["1:v1:c0"])
        self.assertEqual(stream.invalid_ids, [])

        stream.mark_sources()
        self.assertIs(source["cited"], True)
        self.assertEqual(source["citation_index"], 1)

    def test_unknown_id_is_still_invalid_after_alias_support(self) -> None:
        source = make_source("1:v1:c0")
        source["duplicate_chunk_ids"] = ["2:v1:c0"]
        stream = CitationStreamFilter([source])
        rendered = stream.feed("伪造[[cite:9:v9:c9]]") + stream.flush()

        self.assertEqual(rendered, "伪造")
        self.assertEqual(stream.cited_ids, [])
        self.assertEqual(stream.invalid_ids, ["9:v9:c9"])
        stream.mark_sources()
        self.assertIs(source["cited"], False)
        self.assertNotIn("citation_index", source)

    def test_mark_sources_never_upgrades_reference_only_or_legacy_source(self) -> None:
        sources = [
            make_source("1:v1:c0"),
            {"file_name": "old.txt", "content": "旧记录", "score": 0.5},
        ]
        stream = CitationStreamFilter(sources)
        stream.feed("没有引用")
        stream.mark_sources()
        self.assertIs(sources[0]["cited"], False)
        self.assertNotIn("citation_index", sources[0])
        # 旧来源没有 in_context，过滤器不会改写它，也不会把它当成引用。
        self.assertNotIn("cited", sources[1])


class T07aStreamAnswerTests(T07aBase):
    def test_pre_retrieval_and_tool_result_ids_become_valid_citations(self) -> None:
        pre = make_hit("1:v1:c0", file_name="notes.txt", content="番茄钟 25 分钟")
        reference = make_hit("2:v1:c0", file_name="other.txt", content="无关参考")
        tool = make_hit("3:v1:c0", file_name="tool.txt", content="工具检索到的原文")

        def search(query, **kwargs):
            if query == "工具补充":
                return [tool]
            return [pre, reference]

        tokens = [
            "答案一[[cite:1:v1:c0]]。",
            "答案二[[cite:",
            "3:v1:c0]]。",
            "伪造[[cite:9:v9:c9]]。",
        ]
        events, captured = self.run_stream(
            tokens, search, tool_queries=("工具补充",))

        token_text = "".join(
            event["content"] for event in events if event["type"] == "token")
        self.assertNotIn("[[cite:", token_text)
        self.assertIn("[1](#cite-1:v1:c0)", token_text)
        self.assertIn("[2](#cite-3:v1:c0)", token_text)
        self.assertNotIn("9:v9:c9", token_text)

        sources_events = [event for event in events if event["type"] == "sources"]
        self.assertEqual(len(sources_events), 1)
        final_event = sources_events[0]
        self.assertEqual(final_event["answer"], token_text)
        sources = final_event["sources"]
        self.assertEqual([s["chunk_id"] for s in sources],
                         ["1:v1:c0", "2:v1:c0", "3:v1:c0"])
        self.assertTrue(all(s["in_context"] is True for s in sources))
        self.assertEqual(
            [(s["chunk_id"], s["cited"], s.get("citation_index")) for s in sources],
            [
                ("1:v1:c0", True, 1),
                ("2:v1:c0", False, None),
                ("3:v1:c0", True, 2),
            ],
        )
        # 旧字段保持兼容。
        for source in sources:
            self.assertIn("file_name", source)
            self.assertIn("content", source)
            self.assertIn("score", source)

        persisted = self.persisted_assistant()
        self.assertEqual(persisted.content, token_text)
        persisted_sources = persisted.sources or []
        self.assertEqual(
            [(s["chunk_id"], s["cited"], s.get("citation_index"))
             for s in persisted_sources],
            [
                ("1:v1:c0", True, 1),
                ("2:v1:c0", False, None),
                ("3:v1:c0", True, 2),
            ],
        )

        # 刷新历史时拿到同一份内容和引用状态。
        response = self.client.get(
            f"/api/chat/sessions/{self.session.id}/messages", headers=self.headers)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        assistant = [m for m in body["data"]["list"] if m["role"] == "assistant"][-1]
        self.assertEqual(assistant["content"], token_text)
        self.assertEqual(
            [(s["chunk_id"], s["cited"]) for s in assistant["sources"]],
            [("1:v1:c0", True), ("2:v1:c0", False), ("3:v1:c0", True)],
        )
        self.assertEqual(len([e for e in events if e["type"] == "done"]), 1)

    def test_no_valid_citation_never_pretends_reference_is_cited(self) -> None:
        hit = make_hit("1:v1:c0")
        events, _ = self.run_stream(
            ["只给了结论，没有标注引用。"],
            lambda query, **kwargs: [hit],
        )
        sources = next(e for e in events if e["type"] == "sources")["sources"]
        self.assertEqual(len(sources), 1)
        self.assertIs(sources[0]["in_context"], True)
        self.assertIs(sources[0]["cited"], False)
        self.assertNotIn("citation_index", sources[0])
        self.assertNotIn("#cite-", self.persisted_assistant().content)

    def test_only_forged_marker_is_removed_from_answer_and_not_cited(self) -> None:
        hit = make_hit("1:v1:c0")
        events, _ = self.run_stream(
            ["结论[[cite:99:v9:c9]]。"],
            lambda query, **kwargs: [hit],
        )
        final_event = next(e for e in events if e["type"] == "sources")
        self.assertEqual(final_event["answer"], "结论。")
        self.assertNotIn("99:v9:c9", final_event["answer"])
        self.assertNotIn("#cite-", final_event["answer"])
        self.assertIs(final_event["sources"][0]["cited"], False)
        self.assertEqual(self.persisted_assistant().content, "结论。")

    def test_not_found_answer_clears_sources_and_citation_links(self) -> None:
        hit = make_hit("1:v1:c0")
        events, _ = self.run_stream(
            [f"{NOT_FOUND_TEXT}[[cite:1:v1:c0]]"],
            lambda query, **kwargs: [hit],
        )
        final_event = next(e for e in events if e["type"] == "sources")
        self.assertEqual(final_event["sources"], [])
        self.assertEqual(final_event["answer"], NOT_FOUND_TEXT)
        self.assertNotIn("#cite-", final_event["answer"])
        persisted = self.persisted_assistant()
        self.assertEqual(persisted.sources, [])
        self.assertEqual(persisted.content, NOT_FOUND_TEXT)


class T07aFrontendContractTests(unittest.TestCase):
    """Source-level wiring checks; real browser interaction is reported separately."""

    def test_message_item_and_chat_wire_up_validated_citations(self) -> None:
        message = (CLIENT_DIR / "src" / "components" / "MessageItem.vue").read_text(
            encoding="utf-8")
        chat = (CLIENT_DIR / "src" / "views" / "chat" / "Chat.vue").read_text(
            encoding="utf-8")
        citations = (CLIENT_DIR / "src" / "utils" / "citations.ts").read_text(
            encoding="utf-8")

        for text in ("onMarkdownClick", "findCitedSource", "#cite-",
                     "答案引用", "检索参考", "旧记录", "citation_index"):
            self.assertIn(text, message, text)
        self.assertIn("event.answer", chat)
        for text in ("isCitedSource", "source.in_context === true",
                     "findCitedSource", "orderedSources"):
            self.assertIn(text, citations, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
