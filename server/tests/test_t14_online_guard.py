"""T14 线上外发限制离线检查：知识库级允许/禁止把原文与历史发送给线上模型。

Covers:
* 知识库 ``allow_online`` 默认 1（保持原有行为），显式设为 0 后，切到 openai 提供方
  时该库（或含该库的全部范围）的问答被拦截；
* 守卫放在 ``stream_answer`` 最前面，拦截时不会读取历史、检索原文或构建模型，
  因此“上下文（原文片段）”和“历史（对话消息）”都不会外发；
* 本地 Ollama 不受影响；新建/编辑知识库接口接受并返回 allow_online，非法值被拒绝。

全部使用内存 SQLite 和 mock，不连接 MySQL、Chroma、Ollama，也不调用线上服务。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t14_online_guard -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.chat import chat_bp  # noqa: E402
from api.knowledge import knowledge_bp  # noqa: E402
from extensions import db  # noqa: E402
from models import ChatSession, KnowledgeBase, User  # noqa: E402
from services.agent_service import AgentService  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.online_guard import OnlineGuard  # noqa: E402
from services.query_rewrite_service import RewriteResult  # noqa: E402


OPENAI_SETTINGS = {
    "provider": "openai", "base_url": "https://api.example.com/v1",
    "model": "gpt", "api_key": "sk-test",
}
OLLAMA_SETTINGS = {"provider": "ollama", "base_url": "", "model": "", "api_key": ""}


class T14Base(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t14-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make_user(self, username: str = "t14_user") -> User:
        user = User(username=username, password=AuthService.md5("x"),
                    nickname=username, role="user", status=1)
        db.session.add(user)
        db.session.commit()
        return user

    def make_kb(self, name: str = "T14 合成知识库", allow_online: bool = True) -> KnowledgeBase:
        kb = KnowledgeBase(name=name, description="", allow_online=allow_online)
        db.session.add(kb)
        db.session.commit()
        return kb

    def make_session(self, user: User) -> ChatSession:
        session = ChatSession(user_id=user.id, title="新对话")
        db.session.add(session)
        db.session.commit()
        return session


class OnlineGuardScopeTests(T14Base):
    def test_provider_is_online(self) -> None:
        self.assertTrue(OnlineGuard.provider_is_online(OPENAI_SETTINGS))
        self.assertFalse(OnlineGuard.provider_is_online(OLLAMA_SETTINGS))
        self.assertFalse(OnlineGuard.provider_is_online({}))

    def test_blocks_scope_for_specific_restricted_kb(self) -> None:
        allowed = self.make_kb("允许库", allow_online=True)
        restricted = self.make_kb("禁止库", allow_online=False)
        self.assertTrue(OnlineGuard.blocks_scope(restricted.id))
        self.assertFalse(OnlineGuard.blocks_scope(allowed.id))
        self.assertFalse(OnlineGuard.blocks_scope(999999))

    def test_blocks_scope_global_when_any_kb_restricted(self) -> None:
        self.assertFalse(OnlineGuard.blocks_scope(None))
        self.make_kb("禁止库", allow_online=False)
        self.assertTrue(OnlineGuard.blocks_scope(None))

    def test_check_openai_allowed_and_blocked(self) -> None:
        allowed = self.make_kb("允许库", allow_online=True)
        self.assertIsNone(OnlineGuard.check(allowed.id, OPENAI_SETTINGS))
        restricted = self.make_kb("禁止库", allow_online=False)
        self.assertIn("禁止", OnlineGuard.check(restricted.id, OPENAI_SETTINGS))

    def test_check_ollama_never_blocked(self) -> None:
        restricted = self.make_kb("禁止库", allow_online=False)
        self.assertIsNone(OnlineGuard.check(restricted.id, OLLAMA_SETTINGS))


class T14StreamGuardTests(T14Base):
    def test_blocked_yields_error_and_never_loads_history_or_context(self) -> None:
        user = self.make_user()
        kb = self.make_kb(allow_online=False)
        session = self.make_session(user)

        with patch("services.model_provider.load_settings",
                   return_value=dict(OPENAI_SETTINGS)), \
                patch.object(AgentService, "_load_history") as history, \
                patch.object(AgentService, "_retrieve") as retrieve, \
                patch.object(AgentService, "_build_llm") as build_llm:
            events = list(AgentService.stream_answer(session.id, "问题", kb_id=kb.id))

        self.assertEqual(len(events), 1)
        self.assertIn('"type": "error"', events[0])
        self.assertIn("禁止", events[0])
        history.assert_not_called()
        retrieve.assert_not_called()
        build_llm.assert_not_called()

    def test_allowed_online_request_uses_current_context_without_history(self) -> None:
        user = self.make_user()
        kb = self.make_kb(allow_online=True)
        session = self.make_session(user)

        fake_agent = type("FakeAgent", (), {
            "stream": lambda self, inputs, stream_mode="messages": iter(()),
        })()

        with patch("services.model_provider.load_settings",
                   return_value=dict(OPENAI_SETTINGS)), \
                patch.object(AgentService, "_load_history", return_value=[]) as history, \
                patch.object(AgentService, "_rewrite_query",
                             return_value=RewriteResult("问题", False, "skip")), \
                patch.object(AgentService, "_retrieve", return_value="") as retrieve, \
                patch.object(AgentService, "_build_llm", return_value=object()) as build_llm, \
                patch("services.agent_service.create_agent", return_value=fake_agent):
            events = list(AgentService.stream_answer(session.id, "问题", kb_id=kb.id))

        types = [e.split('"type": "')[1].split('"')[0] if '"type": "' in e else "?" for e in events]
        self.assertNotIn("error", types)
        history.assert_not_called()
        retrieve.assert_called_once()
        build_llm.assert_called_once_with(OPENAI_SETTINGS)
        self.assertTrue(any('"type": "done"' in e for e in events))


class T14KnowledgeApiTests(T14Base):
    def setUp(self) -> None:
        super().setUp()
        self.app.register_blueprint(knowledge_bp, url_prefix="/api/knowledge")
        self.app.register_blueprint(chat_bp, url_prefix="/api/chat")
        self.client = self.app.test_client()
        self.admin = self.make_user("t14_admin")
        self.admin.role = "admin"
        db.session.commit()
        self.headers = {"Authorization": f"Bearer {AuthService.create_token(self.admin)}"}

    def test_create_kb_with_allow_online_false(self) -> None:
        resp = self.client.post("/api/knowledge", headers=self.headers,
                                json={"name": "禁止外发库", "allow_online": False})
        self.assertEqual(resp.get_json()["code"], 0)
        self.assertIs(resp.get_json()["data"]["allow_online"], False)

    def test_update_kb_toggles_allow_online(self) -> None:
        kb = self.make_kb("可切换库", allow_online=True)
        resp = self.client.put(f"/api/knowledge/{kb.id}", headers=self.headers,
                               json={"name": "可切换库", "allow_online": False})
        self.assertEqual(resp.get_json()["code"], 0)
        self.assertIs(resp.get_json()["data"]["allow_online"], False)

    def test_invalid_allow_online_is_rejected(self) -> None:
        resp = self.client.post("/api/knowledge", headers=self.headers,
                                json={"name": "非法库", "allow_online": "yes"})
        self.assertNotEqual(resp.get_json()["code"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
