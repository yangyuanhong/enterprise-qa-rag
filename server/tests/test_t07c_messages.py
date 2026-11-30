"""T07c offline checks: message status lifecycle and safe rendering wiring.

Covers:
* assistant 消息状态持久化：completed / failed / cancelled / generating；
* 同会话并发限制（注册表 acquire + ask 接口快速失败）；
* 生成中删除被拒绝，停止后可删除；
* 取消接口把 generating 消息落为 cancelled；
* 客户端断流（GeneratorExit）把消息落为 cancelled 并保留部分内容；
* 刷新历史时残留的 generating 归一化为 failed，真正生成中的保持不变；
* 失败/取消的 assistant 回答不进入下一轮历史；
* 旧记录默认 completed，向后兼容；
* completed 流程保持 T07a 引用与 SSE 事件契约；
* 前端清洗/取消接线存在。

全部使用内存 SQLite + 假 Agent，不连接 MySQL、Chroma、Ollama 或真实上传目录。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t07c_messages -v
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from langchain_core.messages import AIMessageChunk

SERVER_DIR = Path(__file__).resolve().parents[1]
CLIENT_DIR = SERVER_DIR.parent / "client"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.chat import chat_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import ChatMessage, ChatSession, User  # noqa: E402
from services.agent_service import AgentService  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.chat_state import ChatGenerationRegistry  # noqa: E402
from services.retrieval_service import RetrievalHit  # noqa: E402


def make_hit(chunk_id: str = "1:v1:c0", file_name: str = "notes.txt",
             content: str = "原文片段") -> RetrievalHit:
    return RetrievalHit(
        chunk_id=chunk_id, doc_id=1, file_name=file_name, section="第一章",
        content=content, version=1, score=0.8, score_type="vector",
    )


def parse_sse(raw_events: list[str]) -> list[dict]:
    events = []
    for raw in raw_events:
        assert raw.startswith("data: ") and raw.endswith("\n\n"), raw
        events.append(json.loads(raw[len("data: "):].strip()))
    return events


class FakeAgent:
    """Streams fixed tokens, or raises on stream start to simulate a model failure."""

    def __init__(self, tokens: list[str], exc: Exception | None = None):
        self.tokens = tokens
        self.exc = exc

    def stream(self, inputs, stream_mode):
        if self.exc is not None:
            raise self.exc
        for token in self.tokens:
            yield AIMessageChunk(content=token), {"langgraph_node": "model"}


class T07cBase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t07c-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.app.register_blueprint(chat_bp, url_prefix="/api/chat")

        self.user = User(username="t07c_user", password=AuthService.md5("x"),
                         nickname="T07c", role="user", status=1)
        db.session.add(self.user)
        db.session.commit()
        self.token = AuthService.create_token(self.user)
        self.headers = {"Authorization": f"Bearer {self.token}"}
        self.client = self.app.test_client()

        self.session = ChatSession(user_id=self.user.id, title="新对话")
        db.session.add(self.session)
        db.session.commit()

        # 关闭改写，离线不调用模型；stream_answer 仍保留原问题。
        self.rewrite_patch = patch.object(Config, "QUERY_REWRITE_ENABLED", False)
        self.rewrite_patch.start()
        self.addCleanup(self.rewrite_patch.stop)

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def persisted_assistant(self) -> ChatMessage:
        return (ChatMessage.query
                .filter_by(session_id=self.session.id, role="assistant")
                .order_by(ChatMessage.id.desc()).first())

    def run_stream(self, question: str = "本轮问题",
                   tokens: list[str] | None = None,
                   search_results: list[RetrievalHit] | None = None,
                   agent_exc: Exception | None = None) -> list[dict]:
        captured: dict = {}

        def fake_create_agent(*, model, tools, system_prompt):
            captured["tools"] = tools
            captured["system_prompt"] = system_prompt
            return FakeAgent(tokens or ["这是一段回答。"], agent_exc)

        def fake_search(query, **kwargs):
            return search_results or []

        with patch.object(AgentService, "_build_llm", return_value=object()), \
                patch("services.agent_service.create_agent",
                      side_effect=fake_create_agent), \
                patch("services.agent_service.RetrievalService.search",
                      side_effect=fake_search):
            raw = list(AgentService.stream_answer(self.session.id, question))
        return parse_sse(raw)


class T07cStatusPersistenceTests(T07cBase):
    def test_completed_message_persists_status_and_sources_event(self) -> None:
        events = self.run_stream(
            tokens=["答案是 42[[cite:1:v1:c0]]。"],
            search_results=[make_hit("1:v1:c0", content="答案 42")],
        )

        assistant = self.persisted_assistant()
        self.assertEqual(assistant.status, ChatMessage.STATUS_COMPLETED)
        self.assertEqual(assistant.error_msg, "")
        self.assertIn("42", assistant.content)
        self.assertEqual(assistant.sources[0]["cited"], True)
        self.assertEqual(assistant.sources[0]["citation_index"], 1)

        done = [e for e in events if e["type"] == "done"]
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["status"], "completed")
        self.assertEqual(done[0]["message_id"], assistant.id)
        self.assertTrue(any(e["type"] == "sources" for e in events))

    def test_failed_message_persists_failed_and_never_completed(self) -> None:
        events = self.run_stream(agent_exc=RuntimeError("ollama down"))

        assistant = self.persisted_assistant()
        self.assertEqual(assistant.status, ChatMessage.STATUS_FAILED)
        self.assertIn("ollama down", assistant.error_msg)
        self.assertIn("抱歉", assistant.content)

        done = [e for e in events if e["type"] == "done"]
        self.assertEqual(done[0]["status"], "failed")
        self.assertTrue(any(e["type"] == "error" for e in events))
        # 失败不发 sources 事件，避免前端把错误当成带引用的完成回答。
        self.assertFalse(any(e["type"] == "sources" for e in events))

    def test_cancel_endpoint_marks_generating_message_cancelled(self) -> None:
        generation = ChatGenerationRegistry.acquire(self.session.id)
        self.addCleanup(ChatGenerationRegistry.release, self.session.id)
        msg = ChatMessage(session_id=self.session.id, role="assistant",
                          content="", status=ChatMessage.STATUS_GENERATING)
        db.session.add(msg)
        db.session.commit()
        generation.message_id = msg.id

        resp = self.client.post(
            f"/api/chat/sessions/{self.session.id}/cancel", headers=self.headers)
        self.assertEqual(resp.get_json()["code"], 0)

        row = db.session.get(ChatMessage, msg.id)
        self.assertEqual(row.status, ChatMessage.STATUS_CANCELLED)
        self.assertEqual(row.error_msg, "用户已取消")

    def test_cancel_without_generation_is_harmless(self) -> None:
        resp = self.client.post(
            f"/api/chat/sessions/{self.session.id}/cancel", headers=self.headers)
        self.assertEqual(resp.get_json()["code"], 0)
        self.assertIn("没有正在生成", resp.get_json()["msg"])

    def test_disconnect_marks_cancelled_and_keeps_partial_content(self) -> None:
        with patch.object(AgentService, "_build_llm", return_value=object()), \
                patch("services.agent_service.create_agent",
                      side_effect=lambda **kw: FakeAgent(["这是部分答案"])) as create, \
                patch("services.agent_service.RetrievalService.search",
                      return_value=[]):
            generator = AgentService.stream_answer(self.session.id, "问题")
            first = next(generator)
            self.assertIn('"type": "token"', first)
            generator.close()  # 模拟客户端断流：在 yield 处抛出 GeneratorExit

        assistant = self.persisted_assistant()
        self.assertEqual(assistant.status, ChatMessage.STATUS_CANCELLED)
        self.assertIn("连接已断开", assistant.error_msg)
        self.assertEqual(assistant.content, "这是部分答案")


class T07cConcurrencyTests(T07cBase):
    def test_acquire_rejects_concurrent_generation_and_ask_fails_fast(self) -> None:
        generation = ChatGenerationRegistry.acquire(self.session.id)
        self.assertIsNone(ChatGenerationRegistry.acquire(self.session.id))

        resp = self.client.post(
            "/api/chat/ask",
            json={"session_id": self.session.id, "question": "并发提问"},
            headers=self.headers)
        self.assertEqual(resp.get_json()["msg"], "该会话正在生成回答，请稍候")

        ChatGenerationRegistry.release(self.session.id)
        again = ChatGenerationRegistry.acquire(self.session.id)
        self.assertIsNotNone(again)
        ChatGenerationRegistry.release(self.session.id)

    def test_delete_during_generation_is_rejected_then_allowed(self) -> None:
        generation = ChatGenerationRegistry.acquire(self.session.id)
        resp = self.client.delete(
            f"/api/chat/sessions/{self.session.id}", headers=self.headers)
        self.assertEqual(
            resp.get_json()["msg"],
            "该会话正在生成回答，请先停止生成或等待完成后再删除")
        self.assertIsNotNone(db.session.get(ChatSession, self.session.id))

        ChatGenerationRegistry.release(self.session.id)
        resp = self.client.delete(
            f"/api/chat/sessions/{self.session.id}", headers=self.headers)
        self.assertEqual(resp.get_json()["code"], 0)
        self.assertIsNone(db.session.get(ChatSession, self.session.id))


class T07cRefreshRecoveryTests(T07cBase):
    def test_stale_generating_is_normalized_to_failed_on_read(self) -> None:
        stale = ChatMessage(session_id=self.session.id, role="assistant",
                            content="", status=ChatMessage.STATUS_GENERATING)
        db.session.add(stale)
        db.session.commit()

        resp = self.client.get(
            f"/api/chat/sessions/{self.session.id}/messages", headers=self.headers)
        data = resp.get_json()["data"]["list"]
        row = next(m for m in data if m["id"] == stale.id)
        self.assertEqual(row["status"], "failed")
        self.assertIn("被中断", row["error_msg"])
        # 读时归一化会回写，刷新后状态稳定。
        self.assertEqual(db.session.get(ChatMessage, stale.id).status, "failed")

    def test_active_generating_is_not_normalized(self) -> None:
        generation = ChatGenerationRegistry.acquire(self.session.id)
        self.addCleanup(ChatGenerationRegistry.release, self.session.id)
        msg = ChatMessage(session_id=self.session.id, role="assistant",
                          content="", status=ChatMessage.STATUS_GENERATING)
        db.session.add(msg)
        db.session.commit()
        generation.message_id = msg.id

        resp = self.client.get(
            f"/api/chat/sessions/{self.session.id}/messages", headers=self.headers)
        data = resp.get_json()["data"]["list"]
        row = next(m for m in data if m["id"] == msg.id)
        self.assertEqual(row["status"], "generating")


class T07cHistoryCompatibilityTests(T07cBase):
    def test_non_completed_assistant_answers_are_excluded_from_history(self) -> None:
        for status, content in (
                (ChatMessage.STATUS_FAILED, "失败回答"),
                (ChatMessage.STATUS_CANCELLED, "取消回答"),
                (ChatMessage.STATUS_COMPLETED, "完成回答")):
            db.session.add(ChatMessage(
                session_id=self.session.id, role="assistant",
                content=content, status=status))
        db.session.commit()

        history = AgentService._load_history(self.session.id)
        contents = [m.content for m in history]
        self.assertIn("完成回答", contents)
        self.assertNotIn("失败回答", contents)
        self.assertNotIn("取消回答", contents)

    def test_old_message_without_status_defaults_to_completed(self) -> None:
        # 旧记录没有 status 字段；迁移/默认值应回填 completed，仍按完成展示。
        legacy = ChatMessage(session_id=self.session.id, role="assistant",
                             content="旧历史回答", sources=[{"file_name": "old.txt",
                                                             "content": "旧原文"}])
        db.session.add(legacy)
        db.session.commit()

        self.assertEqual(legacy.status, ChatMessage.STATUS_COMPLETED)
        resp = self.client.get(
            f"/api/chat/sessions/{self.session.id}/messages", headers=self.headers)
        data = resp.get_json()["data"]["list"]
        row = next(m for m in data if m["id"] == legacy.id)
        self.assertEqual(row["status"], "completed")


class T07cFrontendContractTests(unittest.TestCase):
    """Source-level wiring checks; real browser interaction is reported separately."""

    def test_markdown_sanitizer_and_cancel_wiring_exist(self) -> None:
        markdown = (CLIENT_DIR / "src" / "utils" / "markdown.ts").read_text(
            encoding="utf-8")
        message = (CLIENT_DIR / "src" / "components" / "MessageItem.vue").read_text(
            encoding="utf-8")
        chat = (CLIENT_DIR / "src" / "views" / "chat" / "Chat.vue").read_text(
            encoding="utf-8")
        api = (CLIENT_DIR / "src" / "api" / "index.ts").read_text(encoding="utf-8")
        sse = (CLIENT_DIR / "src" / "utils" / "sse.ts").read_text(encoding="utf-8")

        for text in ("sanitizeLinkHref", "ALLOWED_LINK_PROTOCOLS",
                     "renderMarkdown", "rel=\"noopener noreferrer\""):
            self.assertIn(text, markdown, text)
        for text in ("renderMarkdown", "isCancelled", "isFailed",
                     "已取消生成", "生成失败"):
            self.assertIn(text, message, text)
        for text in ("cancelGeneration", "chatApi.messages(", "refreshMessages",
                     "status: 'generating'"):
            self.assertIn(text, chat, text)
        self.assertIn("cancelGeneration", api)
        self.assertIn("status?: 'completed' | 'failed' | 'cancelled'", sse)


if __name__ == "__main__":
    unittest.main(verbosity=2)
