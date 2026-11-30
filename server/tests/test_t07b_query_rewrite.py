"""T07b offline checks: multi-turn retrieval rewrite.

Covers:
* first-turn and standalone questions skip the rewrite model;
* follow-up pronouns/ellipsis are rewritten using only same-session history;
* empty/timeout/error/invalid outputs fall back to the original question;
* ``stream_answer`` uses the rewritten query for retrieval while keeping the
  original question for the answer prompt, persistence and display;
* citations and the existing SSE event contract still work;
* two sessions never share history in the rewrite prompt.

The tests use an in-memory SQLite database and a fake LangChain agent. They do
not connect to MySQL, Chroma, Ollama, the real ``server/uploads`` or
``server/chroma_db``.

Run from the server directory:
    .\\venv\\Scripts\\python.exe -m unittest tests.test_t07b_query_rewrite -v
"""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from langchain_core.messages import AIMessageChunk

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import ChatMessage, ChatSession, User  # noqa: E402
from services.agent_service import AgentService  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.query_rewrite_service import (  # noqa: E402
    QueryRewriteService,
    RewriteResult,
)
from services.retrieval_service import RetrievalHit  # noqa: E402

HISTORY = [
    ("user", "杭州之行的出行日期是哪几天？"),
    ("assistant", "杭州之行安排在 2026 年 4 月 12 日至 4 月 14 日。"),
]


def make_hit(chunk_id: str = "1:v1:c0", file_name: str = "notes.txt",
             content: str = "杭州旅行预算总额 3200 元") -> RetrievalHit:
    return RetrievalHit(
        chunk_id=chunk_id,
        doc_id=1,
        file_name=file_name,
        section="预算",
        content=content,
        version=1,
        score=0.8,
        score_type="vector",
    )


def parse_sse(raw_events: list[str]) -> list[dict]:
    events = []
    for raw in raw_events:
        assert raw.startswith("data: ") and raw.endswith("\n\n"), raw
        events.append(json.loads(raw[len("data: "):].strip()))
    return events


class FakeAgent:
    """Streams the given tokens and records the prompt sent to the model."""

    def __init__(self, tokens: list[str], captured: dict):
        self.tokens = tokens
        self.captured = captured

    def stream(self, inputs, stream_mode):
        self.captured["inputs"] = inputs
        for token in self.tokens:
            yield AIMessageChunk(content=token), {"langgraph_node": "model"}


class T07bRewriteServiceTests(unittest.TestCase):
    def test_first_turn_and_standalone_question_skip_model_call(self) -> None:
        with patch.object(Config, "QUERY_REWRITE_ENABLED", True), \
                patch.object(QueryRewriteService, "_invoke_model") as invoke:
            first = QueryRewriteService.rewrite("一个番茄钟包含多长时间？", [])
            standalone = QueryRewriteService.rewrite(
                "设备 EQ-204 的负责人是谁？", HISTORY)

        self.assertEqual(first.query, "一个番茄钟包含多长时间？")
        self.assertFalse(first.rewritten)
        self.assertEqual(first.reason, "first_turn")
        self.assertEqual(standalone.query, "设备 EQ-204 的负责人是谁？")
        self.assertFalse(standalone.rewritten)
        self.assertEqual(standalone.reason, "standalone")
        invoke.assert_not_called()

    def test_follow_up_detection_covers_pronoun_and_ellipsis(self) -> None:
        for question in ("那上海呢", "那预算是多少？", "它存放在哪里？",
                         "为什么？", "还有呢？", "该设备的风险有哪些？"):
            with self.subTest(question=question):
                self.assertTrue(QueryRewriteService.looks_like_follow_up(question))

        for question in ("设备 EQ-204 的负责人是谁？",
                         "杭州之行的出行日期是哪几天？",
                         "一个番茄钟包含多长时间的专注和休息？",
                         "你好"):
            with self.subTest(question=question):
                self.assertFalse(QueryRewriteService.looks_like_follow_up(question))

    def test_rewrite_uses_history_and_keeps_original_question(self) -> None:
        question = "那预算是多少？"
        captured = {}

        def fake_invoke(prompt: str) -> str:
            captured["prompt"] = prompt
            return "杭州旅行的预算总额是多少？"

        with patch.object(Config, "QUERY_REWRITE_ENABLED", True), \
                patch.object(QueryRewriteService, "_invoke_model",
                             side_effect=fake_invoke):
            result = QueryRewriteService.rewrite(question, HISTORY)

        self.assertTrue(result.rewritten)
        self.assertEqual(result.reason, "rewritten")
        self.assertEqual(result.query, "杭州旅行的预算总额是多少？")
        self.assertEqual(question, "那预算是多少？")
        self.assertEqual(result.history_messages, 2)
        self.assertIn("杭州之行的出行日期是哪几天？", captured["prompt"])
        self.assertIn("当前问题", captured["prompt"])
        self.assertIn("那预算是多少？", captured["prompt"])
        # 改写器只看到调用方给的本会话历史，提示词不含任何其他会话标识。
        self.assertNotIn("another-session", captured["prompt"])

    def test_clean_output_removes_labels_thinking_and_fences(self) -> None:
        self.assertEqual(
            QueryRewriteService.clean_output("独立查询：杭州旅行的预算是多少？"),
            "杭州旅行的预算是多少？")
        self.assertEqual(
            QueryRewriteService.clean_output("```text\n杭州旅行的预算是多少？\n```"),
            "杭州旅行的预算是多少？")
        self.assertEqual(
            QueryRewriteService.clean_output(
                "<think>先想一想</think>\n检索词：杭州旅行预算"),
            "杭州旅行预算")
        # 承接词和句尾语气词不是检索内容；保留“那个/那些”等可能承载指代的词。
        self.assertEqual(
            QueryRewriteService.clean_output("那杭州旅行的预算是多少？"),
            "杭州旅行的预算是多少？")
        self.assertEqual(QueryRewriteService.clean_output("那上海呢？"), "上海")
        self.assertEqual(
            QueryRewriteService.clean_output("那个设备 EQ-204 在哪里？"),
            "那个设备 EQ-204 在哪里？")

    def test_empty_output_falls_back_to_original(self) -> None:
        with patch.object(Config, "QUERY_REWRITE_ENABLED", True), \
                patch.object(QueryRewriteService, "_invoke_model",
                             return_value="  \n  "):
            result = QueryRewriteService.rewrite("那预算是多少？", HISTORY)

        self.assertEqual(result.query, "那预算是多少？")
        self.assertFalse(result.rewritten)
        self.assertEqual(result.reason, "empty")

    def test_unchanged_output_is_not_marked_as_rewritten(self) -> None:
        with patch.object(Config, "QUERY_REWRITE_ENABLED", True), \
                patch.object(QueryRewriteService, "_invoke_model",
                             return_value="它存放在哪里？"):
            result = QueryRewriteService.rewrite("它存放在哪里？", HISTORY)

        self.assertEqual(result.query, "它存放在哪里？")
        self.assertFalse(result.rewritten)
        self.assertEqual(result.reason, "unchanged")

    def test_too_long_and_refusal_outputs_fall_back(self) -> None:
        with patch.object(Config, "QUERY_REWRITE_ENABLED", True), \
                patch.object(Config, "QUERY_REWRITE_MAX_CHARS", 5), \
                patch.object(QueryRewriteService, "_invoke_model",
                             return_value="这是一个明显超过长度上限的改写查询"):
            too_long = QueryRewriteService.rewrite("那预算是多少？", HISTORY)

        with patch.object(Config, "QUERY_REWRITE_ENABLED", True), \
                patch.object(QueryRewriteService, "_invoke_model",
                             return_value="无法确定指代，保持原问题"):
            invalid = QueryRewriteService.rewrite("那预算是多少？", HISTORY)

        with patch.object(Config, "QUERY_REWRITE_ENABLED", True), \
                patch.object(QueryRewriteService, "_invoke_model",
                             return_value="？"):
            punctuation = QueryRewriteService.rewrite("那预算是多少？", HISTORY)

        self.assertEqual(too_long.reason, "too_long")
        self.assertEqual(too_long.query, "那预算是多少？")
        self.assertEqual(invalid.reason, "invalid")
        self.assertEqual(invalid.query, "那预算是多少？")
        self.assertEqual(punctuation.reason, "invalid")
        self.assertEqual(punctuation.query, "那预算是多少？")

    def test_exception_falls_back_to_original(self) -> None:
        with patch.object(Config, "QUERY_REWRITE_ENABLED", True), \
                patch.object(QueryRewriteService, "_invoke_model",
                             side_effect=RuntimeError("ollama down")):
            result = QueryRewriteService.rewrite("那预算是多少？", HISTORY)

        self.assertEqual(result.query, "那预算是多少？")
        self.assertFalse(result.rewritten)
        self.assertEqual(result.reason, "error")
        self.assertIn("RuntimeError", result.error or "")

    def test_timeout_falls_back_without_waiting_for_slow_model(self) -> None:
        def slow_invoke(_prompt: str) -> str:
            time.sleep(0.4)
            return "迟到的改写"

        started = time.monotonic()
        with patch.object(Config, "QUERY_REWRITE_ENABLED", True), \
                patch.object(Config, "QUERY_REWRITE_TIMEOUT_SECONDS", 0.05), \
                patch.object(QueryRewriteService, "_invoke_model",
                             side_effect=slow_invoke):
            result = QueryRewriteService.rewrite("那预算是多少？", HISTORY)
        elapsed = time.monotonic() - started

        self.assertEqual(result.query, "那预算是多少？")
        self.assertFalse(result.rewritten)
        self.assertEqual(result.reason, "timeout")
        self.assertLess(elapsed, 0.3)
        self.assertIn("timeout", result.error or "")

    def test_malformed_history_falls_back_to_original(self) -> None:
        with patch.object(Config, "QUERY_REWRITE_ENABLED", True):
            result = QueryRewriteService.rewrite("那上海呢？", [None])  # type: ignore[list-item]

        self.assertEqual(result.query, "那上海呢？")
        self.assertFalse(result.rewritten)
        self.assertEqual(result.reason, "error")
        self.assertIn("TypeError", result.error or "")

    def test_disabled_rewrite_returns_original_without_model_call(self) -> None:
        with patch.object(Config, "QUERY_REWRITE_ENABLED", False), \
                patch.object(QueryRewriteService, "_invoke_model") as invoke:
            result = QueryRewriteService.rewrite("那预算是多少？", HISTORY)

        self.assertEqual(result.query, "那预算是多少？")
        self.assertFalse(result.rewritten)
        self.assertEqual(result.reason, "disabled")
        invoke.assert_not_called()


class T07bAgentBase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t07b-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()

        self.user = User(username="t07b_user", password=AuthService.md5("x"),
                         nickname="T07b", role="user", status=1)
        db.session.add(self.user)
        db.session.commit()
        self.session = ChatSession(user_id=self.user.id, title="新对话")
        db.session.add(self.session)
        db.session.commit()

        self.config_patches = [
            patch.object(Config, "QUERY_REWRITE_ENABLED", True),
            patch.object(Config, "QUERY_REWRITE_TIMEOUT_SECONDS", 2.0),
            patch.object(Config, "QUERY_REWRITE_MAX_CHARS", 200),
        ]
        for item in self.config_patches:
            item.start()
            self.addCleanup(item.stop)

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def seed(self, session: ChatSession, pairs) -> None:
        for role, content in pairs:
            db.session.add(ChatMessage(
                session_id=session.id, role=role, content=content))
        db.session.commit()

    def run_stream(self, question: str, tokens: list[str],
                   search_queries: list[str] | None = None,
                   rewrite=None) -> tuple[list[dict], dict]:
        captured: dict = {}
        calls = search_queries if search_queries is not None else []

        def fake_search(query, **kwargs):
            calls.append(query)
            return [make_hit()]

        def fake_create_agent(*, model, tools, system_prompt):
            return FakeAgent(tokens, captured)

        patches = [
            patch.object(AgentService, "_build_llm", return_value=object()),
            patch("services.agent_service.create_agent",
                  side_effect=fake_create_agent),
            patch("services.agent_service.RetrievalService.search",
                  side_effect=fake_search),
        ]
        if rewrite is not None:
            patches.append(patch.object(QueryRewriteService, "rewrite",
                                        side_effect=rewrite))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        raw = list(AgentService.stream_answer(self.session.id, question))
        return parse_sse(raw), captured

    def persisted_messages(self) -> list[ChatMessage]:
        return (ChatMessage.query.filter_by(session_id=self.session.id)
                .order_by(ChatMessage.id).all())


class T07bAgentIntegrationTests(T07bAgentBase):
    def test_follow_up_rewrite_is_used_for_retrieval_but_original_is_kept(self) -> None:
        self.seed(self.session, HISTORY)
        rewrite_call = {}

        def fake_rewrite(question, history):
            rewrite_call["question"] = question
            rewrite_call["history"] = list(history)
            return RewriteResult(
                query="杭州旅行的预算总额是多少？", rewritten=True,
                reason="rewritten", history_messages=len(history),
                elapsed_ms=12, model="qwen3:8b")

        queries: list[str] = []
        events, captured = self.run_stream(
            "那预算是多少？",
            ["预算总额是 3200 元[[cite:1:v1:c0]]。"],
            search_queries=queries,
            rewrite=fake_rewrite,
        )

        # 检索用独立查询，回答提示词仍用原问题。
        self.assertEqual(queries, ["杭州旅行的预算总额是多少？"])
        prompt = captured["inputs"]["messages"][-1].content
        self.assertIn("【问题】那预算是多少？", prompt)
        self.assertNotIn("【问题】杭州旅行的预算总额是多少？", prompt)
        self.assertEqual(rewrite_call["question"], "那预算是多少？")
        self.assertEqual(rewrite_call["history"], HISTORY)

        # 数据库保存原问题，不保存改写查询。
        messages = self.persisted_messages()
        self.assertEqual(messages[-2].role, "user")
        self.assertEqual(messages[-2].content, "那预算是多少？")
        self.assertEqual(messages[-1].role, "assistant")

        # SSE 事件类型不变，新增可观测字段；引用仍被校验和改写。
        types = [event["type"] for event in events]
        self.assertEqual(types[-1], "done")
        self.assertIn("sources", types)
        self.assertIn("token", types)
        final = next(event for event in events if event["type"] == "sources")
        self.assertEqual(final["answer"], "预算总额是 3200 元[1](#cite-1:v1:c0)。")
        self.assertEqual(final["retrieval_query"], "杭州旅行的预算总额是多少？")
        self.assertEqual(final["query_rewrite"]["reason"], "rewritten")
        self.assertEqual(final["query_rewrite"]["query"],
                         "杭州旅行的预算总额是多少？")
        self.assertIs(final["sources"][0]["cited"], True)
        self.assertEqual(final["sources"][0]["citation_index"], 1)

    def test_standalone_later_turn_skips_rewrite_and_uses_original_query(self) -> None:
        self.seed(self.session, HISTORY)
        queries: list[str] = []
        captured_prompts: list[str] = []

        def fake_invoke(prompt: str) -> str:
            captured_prompts.append(prompt)
            return "设备 EQ-204 存放在哪里？"

        with patch.object(QueryRewriteService, "_invoke_model",
                          side_effect=fake_invoke):
            events, _captured = self.run_stream(
                "设备 EQ-204 的负责人是谁？", ["负责人是李明。"],
                search_queries=queries)

        self.assertEqual(queries, ["设备 EQ-204 的负责人是谁？"])
        self.assertEqual(captured_prompts, [])
        final = next(event for event in events if event["type"] == "sources")
        self.assertEqual(final["retrieval_query"], "设备 EQ-204 的负责人是谁？")
        self.assertEqual(final["query_rewrite"]["reason"], "standalone")
        self.assertEqual(self.persisted_messages()[-2].content,
                         "设备 EQ-204 的负责人是谁？")

    def test_rewrite_exception_falls_back_to_original_for_retrieval(self) -> None:
        self.seed(self.session, HISTORY)
        queries: list[str] = []

        def boom(_question, _history):
            raise RuntimeError("rewrite exploded")

        events, captured = self.run_stream(
            "那预算是多少？", ["没有检索依据。"],
            search_queries=queries, rewrite=boom)

        self.assertEqual(queries, ["那预算是多少？"])
        prompt = captured["inputs"]["messages"][-1].content
        self.assertIn("【问题】那预算是多少？", prompt)
        final = next(event for event in events if event["type"] == "sources")
        self.assertEqual(final["retrieval_query"], "那预算是多少？")
        self.assertEqual(final["query_rewrite"]["reason"], "error")
        self.assertIn("RuntimeError", final["query_rewrite"]["error"])

    def test_rewrite_timeout_falls_back_and_answer_continues(self) -> None:
        self.seed(self.session, HISTORY)
        queries: list[str] = []

        def slow_invoke(_prompt: str) -> str:
            time.sleep(0.3)
            return "迟到的独立查询"

        started = time.monotonic()
        with patch.object(Config, "QUERY_REWRITE_TIMEOUT_SECONDS", 0.05), \
                patch.object(QueryRewriteService, "_invoke_model",
                             side_effect=slow_invoke):
            events, _captured = self.run_stream(
                "那预算是多少？", ["暂时没有找到。"], search_queries=queries)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.25)
        self.assertEqual(queries, ["那预算是多少？"])
        final = next(event for event in events if event["type"] == "sources")
        self.assertEqual(final["retrieval_query"], "那预算是多少？")
        self.assertEqual(final["query_rewrite"]["reason"], "timeout")
        self.assertTrue(any(event["type"] == "done" for event in events))

    def test_rewrite_prompt_never_contains_another_session_history(self) -> None:
        other = ChatSession(user_id=self.user.id, title="另一个会话")
        db.session.add(other)
        db.session.commit()
        self.seed(self.session, HISTORY)
        self.seed(other, [
            ("user", "another-session 私密问题：火星基地氧气是多少？"),
            ("assistant", "another-session 私密回答：42%。"),
        ])

        captured_prompts: list[str] = []

        def fake_invoke(prompt: str) -> str:
            captured_prompts.append(prompt)
            return "杭州旅行的预算总额是多少？"

        with patch.object(QueryRewriteService, "_invoke_model",
                          side_effect=fake_invoke):
            self.run_stream(
                "那预算是多少？", ["预算总额是 3200 元。"],
                search_queries=[])

        self.assertEqual(len(captured_prompts), 1)
        prompt = captured_prompts[0]
        self.assertIn("杭州之行的出行日期是哪几天？", prompt)
        self.assertNotIn("another-session", prompt)
        self.assertNotIn("火星基地", prompt)

    def test_first_turn_never_calls_rewrite_model(self) -> None:
        captured_prompts: list[str] = []

        def fake_invoke(prompt: str) -> str:
            captured_prompts.append(prompt)
            return "不应出现"

        queries: list[str] = []
        with patch.object(QueryRewriteService, "_invoke_model",
                          side_effect=fake_invoke):
            events, _captured = self.run_stream(
                "一个番茄钟包含多长时间的专注和休息？",
                ["25 分钟专注和 5 分钟休息。"],
                search_queries=queries)

        self.assertEqual(captured_prompts, [])
        self.assertEqual(queries, ["一个番茄钟包含多长时间的专注和休息？"])
        final = next(event for event in events if event["type"] == "sources")
        self.assertEqual(final["query_rewrite"]["reason"], "first_turn")


class T07bAgentDefensiveTests(unittest.TestCase):
    def test_rewrite_query_helper_returns_fallback_on_unexpected_error(self) -> None:
        with patch.object(QueryRewriteService, "rewrite",
                          side_effect=RuntimeError("unexpected")):
            result = AgentService._rewrite_query("那上海呢？", [])

        self.assertEqual(result.query, "那上海呢？")
        self.assertFalse(result.rewritten)
        self.assertEqual(result.reason, "error")
        self.assertIn("unexpected", result.error or "")

    def test_sse_event_shape_keeps_existing_fields(self) -> None:
        event = AgentService._sse({
            "type": "sources", "sources": [], "answer": "答案",
            "retrieval_query": "独立查询",
            "query_rewrite": {"rewritten": True, "reason": "rewritten"},
        })
        self.assertTrue(event.startswith("data: "))
        self.assertTrue(event.endswith("\n\n"))
        self.assertIn('"type": "sources"', event)
        self.assertIn('"answer": "答案"', event)
        self.assertIn('"retrieval_query": "独立查询"', event)


if __name__ == "__main__":
    unittest.main(verbosity=2)
