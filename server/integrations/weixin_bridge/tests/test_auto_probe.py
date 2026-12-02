"""Offline checks for the bounded WeChat automatic local-KB probe.

All inputs are synthetic.  No gateway, WeChat, MySQL/Chroma/Ollama, DeepSeek or
network request is used: a fake integration client returns fixed payloads and the
real dispatch/pre-LLM hooks are exercised in-process.  The tests cover bare short
factual topics, same-chat scope, TOC/bare-heading exclusion, absent evidence,
bounded candidates, text/STT entry points, metadata-only probe logs, and the next
online turn carrying no local context.
"""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[3]
BRIDGE_DIR = SERVER_DIR / "integrations" / "weixin_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import bridge as bridge_module  # noqa: E402
import online_guard  # noqa: E402
from bridge import Settings, register  # noqa: E402
from followup import DOC_NO_MATCH_MESSAGE, DOC_NO_RECENT_MESSAGE  # noqa: E402

TOKEN = "t25-auto-probe-token-0123456789abcdef"
KB_ID = 9
OTHER_KB_ID = 10
DOC_ID = 5001
OTHER_DOC_ID = 5002
BODY = "员工每年享有 5 天年假，入职满一年后生效。"
TOC = "目录\n一、总则 ...... 3\n二、年假 ...... 5"
SECRET = "另一份同名文档的机密内容不应出现。"
# Entirely synthetic resume text; no real resume is read or printed.
RESUME_FILE = "合成简历.pdf"
RESUME_BODY = "项目经历：合成项目A（后端）；合成项目B（测试）。"


def _settings(**overrides) -> Settings:
    values = dict(
        enabled=True, token=TOKEN, kb_id=KB_ID, base_url="http://127.0.0.1:5000",
        mode="upload", inbox_dir="", source="hermes-weixin", notify=True,
        timeout_seconds=5.0, max_attachments=20, online_mode=True,
        allow_online_excerpts=False, memory_enabled=False,
    )
    values.update(overrides)
    return Settings(**values)


def _body_excerpt(**overrides) -> dict:
    row = {
        "chunk_id": "1:v1:c0", "doc_id": DOC_ID, "kb_id": KB_ID,
        "file_name": "员工手册.pdf", "section": "员工手册.pdf > 年假",
        "content": BODY,
    }
    row.update(overrides)
    return row


def _resume_excerpt(**overrides) -> dict:
    row = _body_excerpt(
        file_name=RESUME_FILE, section=f"{RESUME_FILE} > 项目经历",
        content=RESUME_BODY)
    row.update(overrides)
    return row


class _Platform:
    def __init__(self, value: str = "weixin") -> None:
        self.value = value


class _Source:
    def __init__(self, chat_id: str = "wx-auto-chat") -> None:
        self.platform = _Platform()
        self.chat_id = chat_id
        self.user_id = "wxid_synthetic"
        self.chat_type = "dm"
        self.profile = ""
        self.profile_route_rejected = False


class _Event:
    def __init__(self, text: str, *, message_id: str = "auto-msg-1") -> None:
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
    def __init__(self, payload=None, *, document=None, error=None) -> None:
        self.payload = payload if payload is not None else {}
        self.document = document
        self.error = error
        self.calls: list[tuple] = []

    def summarize(self, kb_id, question, *, doc_id=None, display_name="",
                  auto_probe=False):
        self.calls.append(("summarize", kb_id, question, doc_id, auto_probe))
        if self.error is not None:
            raise self.error
        return dict(self.payload)

    def get_document(self, doc_id):
        self.calls.append(("get_document", doc_id))
        if self.error is not None:
            raise self.error
        return {
            "document": self.document or {
                "id": DOC_ID, "kb_id": KB_ID, "file_name": "同名.pdf",
                "file_type": "pdf", "status": 1, "progress": "",
            },
            "task": {"progress": "完成"},
        }

    def search_kb(self, kb_id, query, limit=4):
        self.calls.append(("search_kb", kb_id, query, limit))
        if self.error is not None:
            raise self.error
        return {"results": []}

    def search_document(self, kb_id, doc_id, query, limit=4):
        self.calls.append(("search_document", kb_id, doc_id, query, limit))
        if self.error is not None:
            raise self.error
        return {"results": []}

    def get_document_excerpts(self, doc_id, limit=4):
        self.calls.append(("get_document_excerpts", doc_id, limit))
        if self.error is not None:
            raise self.error
        return {"excerpts": [], "doc_id": doc_id, "kb_id": KB_ID,
                "status_name": "indexed", "file_name": "员工手册.pdf"}

    def memory_list(self, identity):
        return {"preferences": []}


class AutoProbeTests(unittest.TestCase):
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
                session_id="agent:wechat-online:weixin:dm:wx-auto-chat",
                sender_id="wxid_synthetic")

    def test_factual_text_question_does_one_bounded_probe_and_replies_locally(self):
        payload = {
            "status": "ok", "answer": "员工每年享有 5 天年假。",
            "sources": ["《员工手册.pdf》第3页 年假"],
            "excerpts": [_body_excerpt()],
        }
        fake = _FakeClient(payload)
        result, event, gateway = self._run_text("年假怎么规定？", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertEqual(len(gateway.adapter.sent), 1)
        reply = gateway.adapter.sent[0]
        self.assertIn("5 天年假", reply)
        self.assertIn("来源：", reply)
        self.assertNotIn(TOC, reply)
        self.assertEqual(fake.calls, [
            ("summarize", KB_ID, "年假怎么规定？", None, True),
        ])
        self.assertEqual(event.text, "年假怎么规定？")

    def test_bare_resume_topic_probes_and_answers_from_synthetic_resume(self):
        payload = {
            "status": "ok",
            "answer": "项目经历：合成项目A（后端）；合成项目B（测试）。",
            "sources": [f"《{RESUME_FILE}》第2页 项目经历"],
            "excerpts": [_resume_excerpt()],
        }
        fake = _FakeClient(payload)
        result, event, gateway = self._run_text("项目经历", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertEqual(len(gateway.adapter.sent), 1)
        self.assertIn("合成项目A", gateway.adapter.sent[0])
        self.assertIn("来源：", gateway.adapter.sent[0])
        self.assertEqual(fake.calls, [
            ("summarize", KB_ID, "项目经历", None, True),
        ])
        self.assertEqual(event.text, "项目经历")

    def test_bare_topic_miss_and_busy_stay_online_without_local_context(self):
        for status in ("no_match", "busy"):
            with self.subTest(status=status):
                fake = _FakeClient({"status": status, "excerpts": []})
                result, event, gateway = self._run_text("项目经历", fake)
                self.assertIsNone(result)
                self.assertEqual(gateway.adapter.sent, [])
                self.assertEqual(event.text, "项目经历")
                self.assertEqual(fake.calls, [
                    ("summarize", KB_ID, "项目经历", None, True),
                ])

    def test_probe_logs_only_status_length_and_evidence_count(self):
        with self.assertLogs(bridge_module.logger, level="INFO") as captured:
            fake = _FakeClient({"status": "no_match", "excerpts": []})
            self._run_text("项目经历", fake)
        joined = "\n".join(captured.output)
        self.assertIn("auto probe selected", joined)
        self.assertIn("status=no_match", joined)
        self.assertIn("chars=4", joined)
        self.assertNotIn("项目经历", joined)
        self.assertNotIn(RESUME_FILE, joined)

        with self.assertLogs(bridge_module.logger, level="INFO") as captured:
            self._run_text("项目经历", _FakeClient({"status": "busy", "excerpts": []}))
        busy_log = "\n".join(captured.output)
        self.assertIn("status=busy", busy_log)
        self.assertNotIn("项目经历", busy_log)

        # A non-probe turn leaves no auto-probe marker, so operators can tell the
        # intent gate stayed closed instead of a probe returning no match/busy.
        with self.assertNoLogs(bridge_module.logger, level="INFO"):
            self._run_text("你好", _FakeClient({"status": "ok"}))

    def test_short_topic_gate_preserves_chat_scope_and_known_current_doc(self):
        for text in (
            "项目经历", "工作经历", "教育背景", "专业技能", "实习经历",
            "项目经验", "自我评价", "联系方式", "说下项目经历", "介绍项目经历",
            "项目经历呢",
        ):
            self.assertTrue(online_guard.auto_probe_intent(text), text)
        for text in (
            "你好", "在吗", "谢谢", "今天天气怎么样", "在干嘛", "讲个笑话",
            "陪我聊聊", "帮我写一首诗", "项目进度怎么样？", "饭好了吗？",
            "这个文档怎么删除", "记住我叫张三", "你是谁", "怎么使用",
            "简历里有哪些项目经历", "这份简历里的项目经历", "知识库里项目经历",
        ):
            self.assertFalse(online_guard.auto_probe_intent(text), text)

        # Explicit KB scope stays on the explicit local path (no auto-probe flag).
        explicit = _FakeClient({"status": "no_match", "excerpts": []})
        result, _event, gateway = self._run_text("知识库里项目经历", explicit)
        self.assertEqual(result, {"action": "skip"})
        self.assertEqual(gateway.adapter.sent, [bridge_module._LOCAL_KB_NO_MATCH])
        self.assertEqual(explicit.calls, [
            ("summarize", KB_ID, "知识库里项目经历", None, False),
        ])

        # A known same-chat document keeps its document scope and never widens to
        # the whole KB or another resume via the automatic probe.
        bridge_module._RECENT_DOCS.remember(
            "wx-auto-chat", DOC_ID, kb_id=KB_ID, file_name=RESUME_FILE)
        payload = {
            "status": "ok",
            "answer": "项目经历：合成项目A（后端）。",
            "sources": [f"《{RESUME_FILE}》第2页 项目经历"],
            "excerpts": [_resume_excerpt()],
        }
        current = _FakeClient(payload)
        result, _event, gateway = self._run_text("这份简历里的项目经历", current)
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("合成项目A", gateway.adapter.sent[0])
        self.assertIn("get_document", [call[0] for call in current.calls])
        self.assertEqual(current.calls[-1], (
            "summarize", KB_ID, "这份简历里的项目经历", DOC_ID, False))

    def test_probe_miss_keeps_original_question_and_next_turn_has_no_local_leak(self):
        fake = _FakeClient({"status": "no_match", "excerpts": []})
        result, event, gateway = self._run_text("年假怎么规定？", fake)
        self.assertIsNone(result)
        self.assertEqual(gateway.adapter.sent, [])
        self.assertEqual(event.text, "年假怎么规定？")
        self.assertEqual(fake.calls, [
            ("summarize", KB_ID, "年假怎么规定？", None, True),
        ])

        # The next ordinary online turn sees only the online context; no probe
        # question, answer or document label is injected, and it does not probe.
        context = self._voice("你好", fake)
        self.assertIn("context", context)
        self.assertNotIn("action", context)
        self.assertIn("不允许访问本地知识库", context["context"])
        self.assertIn("通用", context["context"])
        self.assertNotIn("年假", context["context"])
        self.assertNotIn("员工手册", context["context"])
        self.assertEqual(len(fake.calls), 1)

    def test_toc_or_bare_heading_is_not_reliable_evidence(self):
        for row in (
            _body_excerpt(section="员工手册.pdf > 目录", content=TOC),
            _body_excerpt(content="年假", section="员工手册.pdf > 年假"),
            _body_excerpt(content="年假\n", section="员工手册.pdf > 年假"),
        ):
            with self.subTest(row=row["content"]):
                fake = _FakeClient({
                    "status": "ok", "answer": "目录：一、总则；二、年假",
                    "sources": ["《员工手册.pdf》目录"], "excerpts": [row],
                })
                result, _event, gateway = self._run_text("年假怎么规定？", fake)
                self.assertIsNone(result)
                self.assertEqual(gateway.adapter.sent, [])

    def test_busy_probe_leaves_the_original_question_to_online(self):
        fake = _FakeClient({"status": "busy", "excerpts": []})
        result, event, gateway = self._run_text("年假怎么规定？", fake)
        self.assertIsNone(result)
        self.assertEqual(gateway.adapter.sent, [])
        self.assertEqual(event.text, "年假怎么规定？")
        self.assertEqual(len(fake.calls), 1)

    def test_explicit_kb_no_match_stays_local_truthful(self):
        fake = _FakeClient({"status": "no_match", "excerpts": []})
        result, _event, gateway = self._run_text("知识库里年假怎么规定？", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertEqual(gateway.adapter.sent, [bridge_module._LOCAL_KB_NO_MATCH])
        self.assertEqual(fake.calls, [
            ("summarize", KB_ID, "知识库里年假怎么规定？", None, False),
        ])

    def test_greeting_creative_and_status_do_not_probe(self):
        fake = _FakeClient({"status": "ok", "answer": "不应出现"})
        for text in ("你好", "帮我写一首诗", "项目进度怎么样？", "饭好了吗？",
                     "这个文档怎么删除"):
            with self.subTest(text=text):
                result, _event, gateway = self._run_text(text, fake)
                self.assertIsNone(result)
                self.assertEqual(gateway.adapter.sent, [])
        self.assertEqual(fake.calls, [])
        # Memory commands are recognized by the existing local command path and
        # are not factual probes.
        self.assertFalse(online_guard.auto_probe_intent("记住我叫张三"))

    def test_status_words_do_not_hide_unrelated_factual_questions(self):
        for text in ("员工状态分为哪几种", "上传功能怎么配置"):
            self.assertTrue(online_guard.auto_probe_intent(text), text)
        for text in ("项目进度怎么样？", "饭好了吗？", "这个文档怎么删除"):
            self.assertFalse(online_guard.auto_probe_intent(text), text)

    def test_voice_probe_match_blocks_inference_and_miss_keeps_online_context(self):
        payload = {
            "status": "ok", "answer": "员工每年享有 5 天年假。",
            "sources": ["《员工手册.pdf》第3页 年假"],
            "excerpts": [_body_excerpt()],
        }
        fake = _FakeClient(payload)
        result = self._voice("年假怎么规定？", fake)
        self.assertEqual(result["action"], "block")
        self.assertIn("5 天年假", result["message"])
        self.assertNotIn("5001", result["message"])
        self.assertEqual(len(fake.calls), 1)

        miss = _FakeClient({"status": "no_match", "excerpts": []})
        result = self._voice("年假怎么规定？", miss)
        self.assertNotIn("action", result)
        self.assertIn("不允许访问本地知识库", result["context"])
        self.assertNotIn("年假", result["context"])
        self.assertEqual(len(miss.calls), 1)

    def test_current_document_without_same_chat_mapping_is_local_not_kb_wide(self):
        fake = _FakeClient({"status": "ok", "answer": "不应出现"})
        result, _event, gateway = self._run_text("这份简历里有没有 Kubernetes 经验？", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertEqual(gateway.adapter.sent, [DOC_NO_RECENT_MESSAGE])
        self.assertEqual(fake.calls, [])

        voice = _FakeClient({"status": "ok", "answer": "不应出现"})
        result = self._voice("这份简历里有没有 Kubernetes 经验？", voice)
        self.assertEqual(result["action"], "block")
        self.assertEqual(result["message"], DOC_NO_RECENT_MESSAGE)
        self.assertEqual(voice.calls, [])

    def test_same_name_document_outside_the_same_chat_scope_is_never_used(self):
        bridge_module._RECENT_DOCS.remember(
            "wx-auto-chat", DOC_ID, kb_id=KB_ID, file_name="同名.pdf")
        payload = {
            "status": "ok",
            "answer": SECRET,
            "sources": ["《同名.pdf》第1页 机密"],
            "excerpts": [_body_excerpt(
                doc_id=OTHER_DOC_ID, kb_id=OTHER_KB_ID, content=SECRET,
                section="同名.pdf > 机密")],
        }
        fake = _FakeClient(payload)
        result, _event, gateway = self._run_text("这份文档讲了什么？", fake)
        self.assertEqual(result, {"action": "skip"})
        reply = gateway.adapter.sent[0]
        self.assertNotIn(SECRET, reply)
        self.assertIn(
            bridge_module.format_local_summary(
                DOC_NO_MATCH_MESSAGE.format(name="同名.pdf"), []),
            reply,
        )
        self.assertEqual(fake.calls[-1], (
            "summarize", KB_ID, "这份文档讲了什么？", DOC_ID, False))
        self.assertIn("get_document", [call[0] for call in fake.calls])

    def test_probe_reply_stays_bounded_with_many_candidates(self):
        rows = [_body_excerpt(chunk_id=f"1:v1:c{i}", content=BODY * 4)
                for i in range(20)]
        payload = {
            "status": "ok", "answer": "员工每年享有 5 天年假。",
            "sources": [f"《员工手册.pdf》第{i}页" for i in range(20)],
            "excerpts": rows,
        }
        fake = _FakeClient(payload)
        result, _event, gateway = self._run_text("年假怎么规定？", fake)
        self.assertEqual(result, {"action": "skip"})
        self.assertLessEqual(len(gateway.adapter.sent[0]),
                             online_guard.MAX_REPLY_CHARS)
        self.assertEqual(len(fake.calls), 1)


if __name__ == "__main__":
    unittest.main()
