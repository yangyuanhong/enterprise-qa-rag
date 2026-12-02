"""Offline checks for first-person WeChat questions answered by the local KB.

All text, files and excerpts here are synthetic.  No gateway, WeChat, MySQL,
Chroma, Ollama, DeepSeek or network request is used: the integration client is a
fake and the real dispatch/pre-LLM hooks run in-process.  The suite verifies:

* "我的项目经历"-style questions use the scoped local integration endpoint (the
  same service behind the project's MCP knowledge tools) before any online turn;
* a miss/busy/outage becomes a fixed local notice, never a cloud answer that
  could invent personal projects, employers or schools;
* cross-KB, TOC and bare-heading rows never become a personal answer;
* a document-scoped follow-up keeps its same-chat doc_id scope;
* memory commands stay on their existing local command path;
* activation logs carry metadata only, not the question or excerpt.
"""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[3]
BRIDGE_DIR = SERVER_DIR / "integrations" / "weixin_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import bridge as bridge_module  # noqa: E402
import memory  # noqa: E402
import online_guard  # noqa: E402
from bridge import Settings, register  # noqa: E402

TOKEN = "t27-personal-local-token-0123456789"
KB_ID = 9
OTHER_KB_ID = 10
DOC_ID = 7001
OTHER_DOC_ID = 7002
PERSONAL_FILE = "合成个人简历.pdf"
PERSONAL_BODY = "项目经历：合成项目A（后端）；合成项目B（测试）。"
SECRET = "另一份同名文档的机密内容不应出现。"
TOC = "目录\n一、项目经历 ...... 2\n二、工作经历 ...... 3"


def _settings(**overrides) -> Settings:
    values = dict(
        enabled=True, token=TOKEN, kb_id=KB_ID, base_url="http://127.0.0.1:5000",
        mode="upload", inbox_dir="", source="hermes-weixin", notify=True,
        timeout_seconds=5.0, max_attachments=20, online_mode=True,
        allow_online_excerpts=False, memory_enabled=False,
    )
    values.update(overrides)
    return Settings(**values)


def _row(**overrides) -> dict:
    row = {
        "chunk_id": "9:v1:c0", "doc_id": DOC_ID, "kb_id": KB_ID,
        "file_name": PERSONAL_FILE, "section": f"{PERSONAL_FILE} > 项目经历",
        "content": PERSONAL_BODY,
    }
    row.update(overrides)
    return row


def _payload(**overrides) -> dict:
    payload = {
        "status": "ok", "answer": PERSONAL_BODY,
        "sources": [f"《{PERSONAL_FILE}》第2页 项目经历"],
        "excerpts": [_row()],
    }
    payload.update(overrides)
    return payload


class _Platform:
    def __init__(self, value: str = "weixin") -> None:
        self.value = value


class _Source:
    def __init__(self, chat_id: str = "wx-personal-chat") -> None:
        self.platform = _Platform()
        self.chat_id = chat_id
        self.user_id = "wxid_synthetic"
        self.chat_type = "dm"
        self.profile = ""
        self.profile_route_rejected = False


class _Event:
    def __init__(self, text: str, *, message_id: str = "personal-msg-1") -> None:
        self.text = text
        self.message_type = "text"
        self.source = _Source()
        self.message_id = message_id
        self.media_urls = []
        self.media_types = []


class _Adapter:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, chat_id, text):
        self.sent.append(str(text))


class _Gateway:
    def __init__(self) -> None:
        self.adapter = _Adapter()

    def _is_user_authorized_for_source(self, source) -> bool:
        return True

    def _delivery_adapter_for(self, source):
        return self.adapter


class _Ctx:
    def __init__(self, **settings) -> None:
        self._settings = {"online_mode": True, **settings}
        self.hooks: dict[str, list] = {}

    def get_config(self, key):
        return self._settings.get(key)

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)


class _FakeClient:
    def __init__(self, payload=None, *, error=None, search_results=None,
                 search_payload=None, document=None,
                 document_search_results=None, document_error=None) -> None:
        self.payload = payload if payload is not None else {}
        self.error = error
        self.search_results = list(search_results or [])
        self.search_payload = search_payload
        self.document = document
        self.document_search_results = list(document_search_results or [])
        self.document_error = document_error
        self.calls: list[tuple] = []

    def summarize(self, kb_id, question, *, doc_id=None, display_name="",
                  auto_probe=False):
        self.calls.append(("summarize", kb_id, question, doc_id, auto_probe))
        if self.error is not None:
            raise self.error
        return dict(self.payload)

    def get_document(self, doc_id):
        self.calls.append(("get_document", doc_id))
        if self.document_error is not None:
            raise self.document_error
        return {
            "document": self.document or {
                "id": DOC_ID, "kb_id": KB_ID, "file_name": PERSONAL_FILE,
                "file_type": "pdf", "status": 1, "progress": "",
            },
            "task": {"progress": "完成"},
        }

    def search_document(self, kb_id, doc_id, query, limit=4):
        self.calls.append(("search_document", kb_id, doc_id, query, limit))
        if self.document_error is not None:
            raise self.document_error
        return {"results": list(self.document_search_results)}

    def get_document_excerpts(self, doc_id, limit=4):
        self.calls.append(("get_document_excerpts", doc_id, limit))
        return {"excerpts": [], "doc_id": doc_id, "kb_id": KB_ID,
                "status_name": "indexed", "file_name": PERSONAL_FILE}

    def search_kb(self, kb_id, query, limit=4):
        self.calls.append(("search_kb", kb_id, query, limit))
        if self.error is not None:
            raise self.error
        if self.search_payload is not None:
            return self.search_payload
        return {"results": list(self.search_results)}

    def memory_list(self, identity):
        return {"preferences": []}


class PersonalLocalRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {
            "KB_INTEGRATION_TOKEN": TOKEN,
            "KB_BRIDGE_ENABLED": "1",
            "KB_BRIDGE_KB_ID": str(KB_ID),
            "KB_API_BASE_URL": "http://127.0.0.1:5000",
            "KB_BRIDGE_ONLINE_MODE": "1",
            "KB_BRIDGE_MEMORY_ENABLED": "0",
        }, clear=False)
        self._env.start()
        bridge_module._RECENT_DOCS.clear()
        self._ctx = _Ctx()
        register(self._ctx)
        self.hooks = {
            name: callbacks[0] for name, callbacks in self._ctx.hooks.items()}

    def tearDown(self) -> None:
        self._env.stop()
        bridge_module._RECENT_DOCS.clear()

    def _run_text(self, text: str, fake: _FakeClient):
        event = _Event(text)
        gateway = _Gateway()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = asyncio.run(self.hooks["pre_gateway_dispatch"](
                event, gateway=gateway))
        return result, event, gateway

    def _voice(self, text: str, fake: _FakeClient):
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            return self.hooks["pre_llm_call"](
                platform="weixin", user_message=text,
                session_id="agent:wechat-online:weixin:dm:wx-personal-chat",
                sender_id="wxid_synthetic")

    def test_personal_intent_is_narrow_and_synthetic(self):
        # The prior delegated bare-topic fix must stay intact: a generic
        # "项目经历" remains an automatic probe, while first-person asks are
        # intercepted by the fail-closed personal route.
        self.assertTrue(online_guard.auto_probe_intent("项目经历"))
        self.assertTrue(online_guard.auto_probe_intent("我的项目经历"))
        self.assertFalse(online_guard.personal_question_intent("项目经历"))
        for text in (
            "我的项目经历", "我的工作经历", "我做过哪些项目", "我负责过什么项目",
            "我参与过哪些项目", "我之前在哪工作", "我在哪家公司工作过",
            "我的学历是什么", "我有哪些技能", "我的专业技能", "我的证书",
            "我的联系方式", "我的个人信息", "我的自我介绍", "关于我的项目经历",
            "我的简历", "我毕业哪所学校", "我有什么工作经验", "我的实习经历",
            "我的获奖情况", "我的求职意向", "我是谁", "我的年龄", "我擅长什么",
            "我会哪些技术", "我担任过什么职位", "我的岗位职责",
            "我的项目经历有哪些", "说说我的项目经历", "你知道我的项目经历吗",
        ):
            self.assertTrue(online_guard.personal_question_intent(text), text)
        for text in (
            "你好", "谢谢", "今天天气怎么样", "我今天心情不好", "我该怎么办",
            "我的手机怎么设置", "我的文件上传成功了吗", "我的项目进度怎么样",
            "我的文档里有什么", "我的偏好", "我的名字", "记住我叫张三",
            "帮我写一份我的项目经历", "帮我写一首诗", "这个文档怎么删除",
            "知识库里项目经历", "我的简历里有哪些项目", "关于公司制度",
        ):
            self.assertFalse(online_guard.personal_question_intent(text), text)

    def test_text_personal_question_answers_locally_and_drops_online_event(self):
        fake = _FakeClient(search_results=[_row()])
        result, event, gateway = self._run_text("我的项目经历", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertEqual(len(gateway.adapter.sent), 1)
        reply = gateway.adapter.sent[0]
        self.assertIn("合成项目A", reply)
        self.assertIn("根据本地知识库检索到的原文", reply)
        self.assertNotIn("mcp__", reply)
        self.assertNotIn("doc_id", reply)
        self.assertNotIn("kb_id", reply)
        self.assertEqual(fake.calls, [
            ("search_kb", KB_ID, "我的项目经历", 6),
        ])
        self.assertEqual(event.text, "我的项目经历")

    def test_personal_question_prefers_same_chat_document_before_kb(self):
        bridge_module._RECENT_DOCS.remember(
            "wx-personal-chat", DOC_ID, kb_id=KB_ID, file_name=PERSONAL_FILE)
        fake = _FakeClient(
            document_search_results=[_row()],
            search_results=[_row(
                doc_id=OTHER_DOC_ID, file_name="员工手册.pdf",
                content="知识库全局检索不应覆盖同会话文档。",
                section="员工手册.pdf > 项目")],
        )
        result, _event, gateway = self._run_text("我的项目经历", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("合成项目A", gateway.adapter.sent[0])
        self.assertNotIn("知识库全局检索不应覆盖", gateway.adapter.sent[0])
        self.assertEqual(fake.calls, [
            ("get_document", DOC_ID),
            ("search_document", KB_ID, DOC_ID, "我的项目经历", 6),
        ])
        self.assertNotIn("search_kb", [call[0] for call in fake.calls])

    def test_personal_question_falls_back_to_kb_on_document_miss(self):
        bridge_module._RECENT_DOCS.remember(
            "wx-personal-chat", DOC_ID, kb_id=KB_ID, file_name=PERSONAL_FILE)
        fallback_body = "知识库里的项目经历：合成项目C（运维）。"
        fake = _FakeClient(
            document_search_results=[],
            search_results=[_row(
                doc_id=OTHER_DOC_ID, file_name="员工手册.pdf",
                content=fallback_body, section="员工手册.pdf > 项目")],
        )
        result, _event, gateway = self._run_text("我的项目经历", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("合成项目C", gateway.adapter.sent[0])
        self.assertEqual(fake.calls, [
            ("get_document", DOC_ID),
            ("search_document", KB_ID, DOC_ID, "我的项目经历", 6),
            ("search_kb", KB_ID, "我的项目经历", 6),
        ])

    def test_personal_question_rejects_cross_kb_or_other_chat_document(self):
        bridge_module._RECENT_DOCS.remember(
            "wx-personal-chat", DOC_ID, kb_id=OTHER_KB_ID, file_name=PERSONAL_FILE)
        cross = _FakeClient(
            document={"id": DOC_ID, "kb_id": OTHER_KB_ID,
                      "file_name": PERSONAL_FILE, "status": 1},
            search_results=[_row(
                doc_id=OTHER_DOC_ID, file_name="员工手册.pdf",
                content="授权知识库的合成内容。", section="员工手册.pdf > 项目")],
        )
        result, _event, gateway = self._run_text("我的项目经历", cross)
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("授权知识库的合成内容", gateway.adapter.sent[0])
        self.assertEqual([call[0] for call in cross.calls],
                         ["get_document", "search_kb"])
        self.assertIsNone(bridge_module._RECENT_DOCS.get("wx-personal-chat"))

        # A mapping for another chat is never consulted for this chat.
        bridge_module._RECENT_DOCS.remember(
            "wx-other-chat", DOC_ID, kb_id=KB_ID, file_name=PERSONAL_FILE)
        other = _FakeClient(search_results=[_row()])
        result, _event, gateway = self._run_text("我的项目经历", other)
        self.assertEqual(result, {"action": "skip"})
        self.assertEqual(other.calls, [
            ("search_kb", KB_ID, "我的项目经历", 6),
        ])

    def test_explicit_document_question_stays_document_only(self):
        bridge_module._RECENT_DOCS.remember(
            "wx-personal-chat", DOC_ID, kb_id=KB_ID, file_name=PERSONAL_FILE)
        fake = _FakeClient({"status": "no_match", "excerpts": []},
                           search_results=[_row()])
        result, _event, gateway = self._run_text("这份简历里的项目经历", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("没有找到", gateway.adapter.sent[0])
        self.assertNotIn("search_kb", [call[0] for call in fake.calls])
        self.assertNotIn("search_document", [call[0] for call in fake.calls])
        self.assertEqual(fake.calls[-1], (
            "summarize", KB_ID, "这份简历里的项目经历", DOC_ID, False))

    def test_personal_miss_outage_and_malformed_fail_closed_locally(self):
        cases = (
            (_FakeClient(search_results=[]),
             bridge_module._PERSONAL_KB_NO_MATCH, [("search_kb", KB_ID, "我的项目经历", 6)]),
            (_FakeClient(error=RuntimeError("synthetic outage")),
             bridge_module._PERSONAL_KB_UNAVAILABLE, [("search_kb", KB_ID, "我的项目经历", 6)]),
            (_FakeClient(search_payload="not-a-page"),
             bridge_module._PERSONAL_KB_UNAVAILABLE, [("search_kb", KB_ID, "我的项目经历", 6)]),
        )
        for fake, expected, calls in cases:
            with self.subTest(expected=expected):
                result, _event, gateway = self._run_text("我的项目经历", fake)
                self.assertEqual(result, {"action": "skip"})
                self.assertEqual(gateway.adapter.sent, [expected])
                self.assertEqual(fake.calls, calls)

    def test_cross_kb_and_toc_rows_never_become_a_personal_answer(self):
        cross = _FakeClient(search_results=[
            _row(doc_id=OTHER_DOC_ID, kb_id=OTHER_KB_ID,
                 content=SECRET, section="同名.pdf > 机密")])
        _result, _event, gateway = self._run_text("我的项目经历", cross)
        self.assertEqual(gateway.adapter.sent, [bridge_module._PERSONAL_KB_NO_MATCH])
        self.assertNotIn(SECRET, gateway.adapter.sent[0])

        toc = _FakeClient(search_results=[
            _row(content=TOC, section=f"{PERSONAL_FILE} > 目录")])
        _result, _event, gateway = self._run_text("我的项目经历", toc)
        self.assertEqual(gateway.adapter.sent, [bridge_module._PERSONAL_KB_NO_MATCH])
        self.assertNotIn(TOC, gateway.adapter.sent[0])

    def test_document_scoped_follow_up_keeps_same_chat_doc_scope(self):
        bridge_module._RECENT_DOCS.remember(
            "wx-personal-chat", DOC_ID, kb_id=KB_ID, file_name=PERSONAL_FILE)
        self.assertFalse(online_guard.personal_question_intent("这份简历里的项目经历"))
        fake = _FakeClient(_payload())
        result, _event, gateway = self._run_text("这份简历里的项目经历", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("get_document", [call[0] for call in fake.calls])
        self.assertEqual(fake.calls[-1], (
            "summarize", KB_ID, "这份简历里的项目经历", DOC_ID, False))
        self.assertNotIn("search_kb", [call[0] for call in fake.calls])

    def test_memory_commands_keep_their_existing_local_path(self):
        for text in ("记住我叫张三", "我的名字", "忘记我的名字"):
            with self.subTest(text=text):
                self.assertFalse(online_guard.personal_question_intent(text))
        self.assertIsNotNone(memory.parse_memory_command("记住我叫张三"))

    def test_voice_personal_question_uses_same_chat_document_first(self):
        bridge_module._RECENT_DOCS.remember(
            "wx-personal-chat", DOC_ID, kb_id=KB_ID, file_name=PERSONAL_FILE)
        fake = _FakeClient(document_search_results=[_row()])
        result = self._voice("我的项目经历", fake)
        self.assertEqual(result["action"], "block")
        self.assertIn("合成项目A", result["message"])
        self.assertEqual(fake.calls, [
            ("get_document", DOC_ID),
            ("search_document", KB_ID, DOC_ID, "我的项目经历", 6),
        ])

    def test_voice_personal_question_blocks_online_turn_on_hit_and_miss(self):
        hit = _FakeClient(search_results=[_row()])
        result = self._voice("我的项目经历", hit)
        self.assertEqual(result["action"], "block")
        self.assertIn("合成项目A", result["message"])
        self.assertEqual(hit.calls, [
            ("search_kb", KB_ID, "我的项目经历", 6),
        ])

        miss = _FakeClient(search_results=[])
        result = self._voice("我的项目经历", miss)
        self.assertEqual(result["action"], "block")
        self.assertEqual(result["message"], bridge_module._PERSONAL_KB_NO_MATCH)
        self.assertNotIn("context", result)
        self.assertEqual(miss.calls, [
            ("search_kb", KB_ID, "我的项目经历", 6),
        ])

    def test_activation_log_is_metadata_only(self):
        with self.assertLogs(bridge_module.logger, level="INFO") as captured:
            self._run_text("我的项目经历", _FakeClient(search_results=[]))
        joined = "\n".join(captured.output)
        self.assertIn("personal local route selected", joined)
        self.assertIn("status=no_match", joined)
        self.assertNotIn("auto probe selected", joined)
        self.assertNotIn("我的项目经历", joined)
        self.assertNotIn(PERSONAL_FILE, joined)


if __name__ == "__main__":
    unittest.main()
