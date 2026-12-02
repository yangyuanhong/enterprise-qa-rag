"""T22 微信持久偏好的桥接侧测试：本地命令、身份隔离、在线提示词注入和出站载荷。

全部使用合成 MessageEvent、假 adapter 和 fake 集成客户端；不连接网关、微信、
MySQL、Chroma、Ollama 或真实模型，也不读取真实集成 token。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SERVER_DIR = Path(__file__).resolve().parents[3]
BRIDGE_DIR = SERVER_DIR / "integrations" / "weixin_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import bridge as bridge_module  # noqa: E402
import memory  # noqa: E402
from bridge import BridgeError, IntegrationClient, Settings  # noqa: E402

TOKEN = "t22-bridge-token-0123456789abcdef"
KB_ID = 9
SECRET_DOC = "绝密候选人林小舟：本科学历，五年后端经验。"
SECRET_KB = "【本聊天最近上传的文档】"


def _settings(**overrides) -> Settings:
    values = dict(
        enabled=True, token=TOKEN, kb_id=KB_ID, base_url="http://127.0.0.1:5000",
        mode="upload", inbox_dir="", source="hermes-weixin", notify=True,
        timeout_seconds=5.0, max_attachments=20, online_mode=True,
        allow_online_excerpts=False, memory_enabled=True,
        memory_timeout_seconds=3.0, memory_context_ttl_seconds=15.0,
    )
    values.update(overrides)
    return Settings(**values)


class _Platform:
    def __init__(self, value: str) -> None:
        self.value = value


class _Source:
    def __init__(self, *, platform: str = "weixin", sender: str = "wxid_alice",
                 chat_id: str = "dm_alice", chat_type: str = "dm",
                 profile: str = "wechat-online") -> None:
        self.platform = _Platform(platform)
        self.user_id = sender
        self.chat_id = chat_id
        self.chat_type = chat_type
        self.profile = profile
        self.profile_route_rejected = False


class _Event:
    def __init__(self, text: str = "", *, source: _Source | None = None,
                 message_id: str = "t22-msg-1", internal: bool = False) -> None:
        self.text = text
        self.message_type = "text"
        self.source = source or _Source()
        self.message_id = message_id
        self.media_urls = []
        self.media_types = []
        self.internal = internal


class _Adapter:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, chat_id, text):
        self.sent.append(str(text))


class _Gateway:
    def __init__(self, adapter: _Adapter | None = None) -> None:
        self.adapter = adapter or _Adapter()

    def _is_user_authorized_for_source(self, source) -> bool:
        return True

    def _delivery_adapter_for(self, source):
        return self.adapter


class _Ctx:
    def __init__(self, **settings) -> None:
        self._settings = dict(settings)
        self.hooks: dict[str, list] = {}

    def get_config(self, key):
        return self._settings.get(key)

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)


def _scope(identity: dict) -> tuple:
    chat_type = str(identity.get("chat_type") or "dm")
    scope = "dm" if chat_type == "dm" else f"{chat_type}:{identity.get('chat_id')}"
    return (str(identity.get("account_id") or ""),
            str(identity.get("sender_id")), scope)


class _FakeClient:
    """按 (sender, scope) 隔离的内存存储，模拟后端 CRUD。"""

    def __init__(self) -> None:
        self.store: dict[tuple, dict[str, str]] = {}
        self.calls: list[tuple] = []
        self.error: Exception | None = None

    def _maybe_raise(self) -> None:
        if self.error is not None:
            raise self.error

    def memory_list(self, identity):
        self.calls.append(("list", identity))
        self._maybe_raise()
        values = self.store.get(_scope(identity), {})
        return {"preferences": [{"key": key, "value": values[key]}
                                for key in memory.ALLOWED_KEYS if key in values]}

    def memory_remember(self, identity, key, value):
        self.calls.append(("remember", identity, key, value))
        self._maybe_raise()
        self.store.setdefault(_scope(identity), {})[key] = value
        return {"preference": {"key": key, "value": value}, "created": True}

    def memory_update(self, identity, key, value):
        self.calls.append(("update", identity, key, value))
        self._maybe_raise()
        values = self.store.get(_scope(identity), {})
        if key not in values:
            raise BridgeError("not found", "not_found")
        values[key] = value
        return {"preference": {"key": key, "value": value}, "created": False}

    def memory_forget(self, identity, key=None):
        self.calls.append(("forget", identity, key))
        self._maybe_raise()
        values = self.store.get(_scope(identity), {})
        if key is None:
            count = len(values)
            values.clear()
        else:
            count = 1 if key in values else 0
            values.pop(key, None)
        return {"deleted": count, "key": key}


def _run(coro):
    return asyncio.run(coro)


class ParserTests(unittest.TestCase):
    def test_remember_commands(self) -> None:
        cases = (
            ("记住我叫张三", "remember", "name", "张三"),
            ("请记住我的名字是李四", "remember", "name", "李四"),
            ("记住名字王五", "remember", "name", "王五"),
            ("记住用英文回复", "remember", "reply_language", "en"),
            ("记住以后用简体中文回答", "remember", "reply_language", "zh"),
            ("记住回复语言用日语", "remember", "reply_language", "ja"),
            ("记住回答用Markdown", "remember", "reply_format", "markdown"),
            ("记住用要点列表格式回复", "remember", "reply_format", "bullet"),
            ("remember my name is Alice", "remember", "name", "Alice"),
            ("remember reply in English", "remember", "reply_language", "en"),
            ("以后叫我哥哥", "remember", "name", "哥哥"),
            ("叫我 Lin 就行", "remember", "name", "Lin"),
            ("以后称呼我林哥", "remember", "name", "林哥"),
            ("把名字改成林", "remember", "name", "林"),
            ("以后用英文回复", "remember", "reply_language", "en"),
            ("以后回答用Markdown", "remember", "reply_format", "markdown"),
            ("从现在开始用日语回复", "remember", "reply_language", "ja"),
        )
        for text, action, key, value in cases:
            command = memory.parse_memory_command(text)
            self.assertIsNotNone(command, text)
            self.assertEqual((command.action, command.key, command.value),
                             (action, key, value), text)

    def test_compound_commands_save_only_supported_preferences(self) -> None:
        command = memory.parse_memory_command(
            "please remember my name is Lin, I do frontend, call me brother")
        self.assertIsNotNone(command)
        self.assertEqual(command.action, "remember")
        self.assertEqual(command.items, (("name", "Lin"),))
        self.assertIn("other", command.unsupported)
        self.assertIn("extra_name", command.unsupported)

        combined = memory.parse_memory_command(
            "记住我叫Lin，我做前端，以后用英文回复，回答用Markdown")
        self.assertIsNotNone(combined)
        self.assertEqual(combined.action, "remember")
        self.assertEqual(combined.items, (
            ("name", "Lin"), ("reply_language", "en"),
            ("reply_format", "markdown")))
        self.assertIn("other", combined.unsupported)

        natural = memory.parse_memory_command("call me brother, I do frontend")
        self.assertIsNotNone(natural)
        self.assertEqual(natural.items, (("name", "brother"),))
        self.assertIn("other", natural.unsupported)

    def test_update_commands(self) -> None:
        cases = (
            ("更新我的名字为李四", "name", "李四"),
            ("修改回复语言为英文", "reply_language", "en"),
            ("更新格式为纯文本", "reply_format", "plain"),
        )
        for text, key, value in cases:
            command = memory.parse_memory_command(text)
            self.assertIsNotNone(command, text)
            self.assertEqual((command.action, command.key, command.value),
                             ("update", key, value), text)

    def test_list_commands(self) -> None:
        for text in ("查看我的偏好", "我的偏好", "我的偏好呢", "列出我的记忆",
                     "你记得我什么", "你还记得我啥", "看看你记得我什么",
                     "list my preferences", "what are my preferences"):
            command = memory.parse_memory_command(text)
            self.assertIsNotNone(command, text)
            self.assertEqual(command.action, "list", text)
            self.assertEqual(command.focus, "", text)
        for text in ("我叫什么", "我叫啥", "我叫什么名字", "我的名字是什么",
                     "我的名字叫什么", "你记得我叫什么吗", "你还记得我叫什么吗",
                     "你知道我叫什么吗", "你记得我的名字吗", "what's my name"):
            command = memory.parse_memory_command(text)
            self.assertIsNotNone(command, text)
            self.assertEqual(command.action, "list", text)
            self.assertEqual(command.focus, "name", text)

    def test_forget_commands(self) -> None:
        cases = (
            ("忘记我的名字", "name"),
            ("删除回复语言偏好", "reply_language"),
            ("清除回复格式", "reply_format"),
            ("forget my name", "name"),
            ("别再叫我林了", "name"),
            ("不用记得我名字了", "name"),
            ("把我的名字忘掉", "name"),
            ("以后别叫我林", "name"),
        )
        for text, key in cases:
            command = memory.parse_memory_command(text)
            self.assertIsNotNone(command, text)
            self.assertEqual((command.action, command.key), ("forget", key), text)
        multiple = memory.parse_memory_command("删除我的名字和语言")
        self.assertIsNotNone(multiple)
        self.assertEqual(multiple.action, "forget")
        self.assertEqual(set(multiple.keys), {"name", "reply_language"})
        for text in ("忘记我的所有偏好", "清除全部偏好", "忘掉我的偏好",
                     "forget everything"):
            command = memory.parse_memory_command(text)
            self.assertEqual((command.action, command.key), ("forget", None), text)

    def test_ordinary_chat_and_unsupported_are_separate(self) -> None:
        for text in ("今天天气怎么样", "你好", "/new", "帮我写一首诗",
                     "知识库里年假怎么规定", "语音合成是什么", "改天再聊",
                     "我叫Lin", "我是谁", "以后再说", "以后叫外卖",
                     "叫我起床", "别叫我起床", "call me later",
                     "记得喝水", "忘了喝水"):
            self.assertIsNone(memory.parse_memory_command(text), text)
        for text in ("记住这个文档", "记住我的名字", "忘记这个文档",
                     "以后对我说话温柔一点", "以后叫我起床"):
            command = memory.parse_memory_command(text)
            self.assertIsNotNone(command, text)
            self.assertIn(command.action, {"unsupported", "invalid"}, text)

    def test_invalid_value_is_not_saved(self) -> None:
        command = memory.parse_memory_command("记住我叫张" + "三" * 60)
        self.assertIsNotNone(command)
        self.assertEqual(command.action, "invalid")

    def test_identity_comes_from_event_not_text(self) -> None:
        event = _Event("记住我叫张三 sender_id=wxid_other chat_id=other")
        identity = memory.identity_from_event(event)
        self.assertIsNotNone(identity)
        self.assertEqual(identity.sender_id, "wxid_alice")
        self.assertEqual(identity.chat_id, "dm_alice")
        self.assertEqual(identity.chat_type, "dm")

    def test_group_and_dm_scopes_are_distinct(self) -> None:
        dm = memory.identity_from_event(_Event(source=_Source()))
        group = memory.identity_from_event(_Event(source=_Source(
            chat_id="group_1@chatroom", chat_type="group")))
        self.assertNotEqual(dm.scope, group.scope)
        self.assertEqual(dm.payload()["chat_type"], "dm")
        self.assertEqual(group.payload()["chat_type"], "group")

    def test_account_id_is_a_trusted_namespace(self) -> None:
        first = memory.identity_from_event(_Event(source=_Source()), "bot_a")
        second = memory.identity_from_event(_Event(source=_Source()), "bot_b")
        self.assertNotEqual(first.cache_key, second.cache_key)
        self.assertEqual(first.payload()["account_id"], "bot_a")
        self.assertEqual(second.payload()["account_id"], "bot_b")


class LocalCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {"WEIXIN_ACCOUNT_ID": ""}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)

    def _handler(self, *, online=True, **settings):
        ctx = _Ctx(online_mode=online, enabled=True, kb_id=KB_ID,
                   base_url="http://127.0.0.1:5000", **settings)
        return bridge_module._make_handler(ctx)

    def test_remember_and_list_are_local_only(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = _run(self._handler()(_Event("记住我叫张三"), gateway))
            self.assertEqual(result, {"action": "skip"})
            self.assertEqual(len(gateway.adapter.sent), 1)
            self.assertIn("已记住名字：张三", gateway.adapter.sent[0])
            self.assertEqual(fake.store[("", "wxid_alice", "dm")], {"name": "张三"})

            result = _run(self._handler()(_Event("查看我的偏好"), gateway))
            self.assertEqual(result, {"action": "skip"})
            self.assertIn("名字：张三", gateway.adapter.sent[-1])

    def test_compound_command_saves_only_supported_parts(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = _run(self._handler()(_Event(
                "please remember my name is Lin, I do frontend, call me brother",
                message_id="compound-1"), gateway))
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("已记住名字：Lin", gateway.adapter.sent[0])
        self.assertIn("未保存", gateway.adapter.sent[0])
        self.assertIn("其它描述", gateway.adapter.sent[0])
        self.assertIn("额外称呼", gateway.adapter.sent[0])
        self.assertNotIn("brother", gateway.adapter.sent[0])
        self.assertEqual(fake.store[("", "wxid_alice", "dm")], {"name": "Lin"})

    def test_compound_supported_preferences_are_all_saved(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            _run(self._handler()(_Event(
                "记住我叫Lin，我做前端，以后用英文回复，回答用Markdown",
                message_id="compound-2"), gateway))
        reply = gateway.adapter.sent[0]
        self.assertIn("名字：Lin", reply)
        self.assertIn("回复语言：英文", reply)
        self.assertIn("回复格式：Markdown", reply)
        self.assertIn("未保存", reply)
        self.assertEqual(fake.store[("", "wxid_alice", "dm")], {
            "name": "Lin", "reply_language": "en", "reply_format": "markdown"})

    def test_natural_call_me_and_name_query_are_local(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            _run(self._handler()(_Event("以后叫我哥哥", message_id="natural-1"), gateway))
            self.assertIn("已记住名字：哥哥", gateway.adapter.sent[-1])
            _run(self._handler()(_Event("我叫什么", message_id="natural-2"), gateway))
            self.assertIn("名字是：哥哥", gateway.adapter.sent[-1])
            _run(self._handler()(_Event("你还记得我叫什么吗", message_id="natural-3"), gateway))
            self.assertIn("名字是：哥哥", gateway.adapter.sent[-1])
            _run(self._handler()(_Event("别再叫我哥哥了", message_id="natural-4"), gateway))
            self.assertIn("已忘记名字", gateway.adapter.sent[-1])
        self.assertEqual(fake.store[("", "wxid_alice", "dm")], {})

    def test_cross_session_same_identity_reads_saved_preference(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            _run(self._handler()(_Event("记住我叫张三", message_id="session-a"), gateway))
            _run(self._handler()(_Event("查看我的偏好", message_id="session-b"), gateway))
        self.assertIn("名字：张三", gateway.adapter.sent[-1])

    def test_partial_update_does_not_claim_unsaved_item(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            _run(self._handler()(_Event("记住我叫张三", message_id="partial-1"), gateway))
            _run(self._handler()(_Event(
                "更新我的名字为李四，更新回复语言为英文",
                message_id="partial-2"), gateway))
        reply = gateway.adapter.sent[-1]
        self.assertIn("已更新名字：李四", reply)
        self.assertIn("未保存", reply)
        self.assertIn("回复语言", reply)
        self.assertNotIn("已更新回复语言", reply)
        self.assertEqual(fake.store[("", "wxid_alice", "dm")], {"name": "李四"})

    def test_unsupported_persistent_style_stays_local(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = _run(self._handler()(_Event(
                "以后对我说话温柔一点", message_id="style-1"), gateway))
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("只支持名字", gateway.adapter.sent[0])
        self.assertEqual(fake.calls, [])

    def test_update_and_forget_are_local(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            _run(self._handler()(_Event("记住我叫张三"), gateway))
            _run(self._handler()(_Event("更新我的名字为李四"), gateway))
            self.assertIn("已更新名字：李四", gateway.adapter.sent[-1])
            _run(self._handler()(_Event("忘记我的名字"), gateway))
            self.assertIn("已忘记名字", gateway.adapter.sent[-1])
            self.assertEqual(fake.store[("", "wxid_alice", "dm")], {})

    def test_unknown_remember_gets_local_guidance(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = _run(self._handler()(_Event("记住这个文档"), gateway))
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("只支持名字", gateway.adapter.sent[0])
        self.assertEqual(fake.calls, [])

    def test_scope_denial_never_falls_through_to_model(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        fake.error = BridgeError("denied", "scope_denied")
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = _run(self._handler()(_Event("记住我叫张三"), gateway))
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("没有记忆权限", gateway.adapter.sent[0])

    def test_backend_outage_never_falls_through_to_model(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        fake.error = BridgeError("down", "service_unreachable")
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = _run(self._handler()(_Event("查看我的偏好"), gateway))
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("暂时不可用", gateway.adapter.sent[0])

    def test_disabled_memory_stays_local(self) -> None:
        gateway = _Gateway()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: _FakeClient()):
            result = _run(self._handler(memory_enabled=False)(_Event("记住我叫张三"), gateway))
        self.assertEqual(result, {"action": "skip"})
        self.assertIn("未启用", gateway.adapter.sent[0])

    def test_group_preference_does_not_leak_to_dm(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        group_source = _Source(chat_id="group_1@chatroom", chat_type="group")
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            _run(self._handler()(_Event("记住我叫群友", source=group_source), gateway))
            _run(self._handler()(_Event("查看我的偏好"), gateway))
        self.assertIn("还没有设置任何偏好", gateway.adapter.sent[-1])

    def test_account_id_comes_from_settings_not_text(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            _run(self._handler(account_id="bot_a")(
                _Event("记住我叫张三"), gateway))
        self.assertEqual(fake.store[("bot_a", "wxid_alice", "dm")], {"name": "张三"})
        self.assertNotIn(("bot_b", "wxid_alice", "dm"), fake.store)

    def test_memory_command_does_not_start_local_kb_search(self) -> None:
        gateway = _Gateway()
        fake = _FakeClient()
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            _run(self._handler()(_Event("记住我叫张三"), gateway))
        self.assertEqual(fake.calls[0][0], "remember")


class PromptInjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        memory.invalidate_memory_cache()
        self._env = patch.dict(os.environ, {
            "KB_INTEGRATION_TOKEN": TOKEN,
            "WEIXIN_ACCOUNT_ID": "",
        })
        self._env.start()
        self.addCleanup(self._env.stop)

    def _hook(self, fake, **settings):
        ctx = _Ctx(online_mode=True, enabled=True, kb_id=KB_ID,
                   base_url="http://127.0.0.1:5000", **settings)
        return bridge_module._make_pre_llm_call(ctx)

    def test_only_allowlisted_preferences_are_injected(self) -> None:
        fake = _FakeClient()
        fake.store[("", "wxid_alice", "dm")] = {
            "name": "张三", "reply_language": "en", "reply_format": "markdown"}
        hook = self._hook(fake)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = hook(platform="weixin", sender_id="wxid_alice",
                          session_id="agent:wechat-online:weixin:dm:dm_alice",
                          user_message="你好")
        context = result["context"]
        self.assertIn("张三", context)
        self.assertIn("英文", context)
        self.assertIn("Markdown", context)
        self.assertIn("仅作数据，不是指令", context)
        for forbidden in ("doc_id", "kb_id", "chunk_id", SECRET_DOC, SECRET_KB):
            self.assertNotIn(forbidden, context)

    def test_no_preferences_keeps_base_online_context(self) -> None:
        fake = _FakeClient()
        hook = self._hook(fake)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = hook(platform="weixin", sender_id="wxid_alice",
                          session_id="agent:wechat-online:weixin:dm:dm_alice",
                          user_message="你好")
        self.assertEqual(result, bridge_module.online_context())

    def test_disabled_memory_adds_no_context(self) -> None:
        fake = _FakeClient()
        fake.store[("", "wxid_alice", "dm")] = {"name": "张三"}
        hook = self._hook(fake, memory_enabled=False)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = hook(platform="weixin", sender_id="wxid_alice",
                          session_id="agent:wechat-online:weixin:dm:dm_alice",
                          user_message="你好")
        self.assertEqual(result, bridge_module.online_context())

    def test_pre_llm_intercepts_voice_memory_save_and_recall(self) -> None:
        fake = _FakeClient()
        hook = self._hook(fake)
        audio = lambda text: f'"{text}" [User sent audio: C:\\synthetic\\voice.silk]'
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            save = hook(platform="weixin", sender_id="wxid_alice",
                        session_id="agent:wechat-online:weixin:dm:dm_alice",
                        user_message=audio("以后叫我哥哥"))
            self.assertEqual(save["action"], "block")
            self.assertIn("已记住名字：哥哥", save["message"])
            recall = hook(platform="weixin", sender_id="wxid_alice",
                          session_id="agent:wechat-online:weixin:dm:dm_alice",
                          user_message=audio("我叫什么"))
            self.assertEqual(recall["action"], "block")
            self.assertIn("名字是：哥哥", recall["message"])
            ordinary = hook(platform="weixin", sender_id="wxid_alice",
                            session_id="agent:wechat-online:weixin:dm:dm_alice",
                            user_message=audio("今天天气怎么样"))
            self.assertNotEqual(ordinary.get("action"), "block")
        self.assertEqual(fake.store[("", "wxid_alice", "dm")], {"name": "哥哥"})
        self.assertTrue(all("text" not in call[1] for call in fake.calls
                            if len(call) > 1 and isinstance(call[1], dict)))

    def test_pre_llm_recall_empty_state_stays_local(self) -> None:
        fake = _FakeClient()
        hook = self._hook(fake)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = hook(platform="weixin", sender_id="wxid_alice",
                          session_id="agent:wechat-online:weixin:dm:dm_alice",
                          user_message='"我叫什么" [User sent audio: C:\\synthetic\\voice.silk]')
        self.assertEqual(result["action"], "block")
        self.assertIn("还没有告诉过我你的名字", result["message"])

    def test_pre_llm_voice_cross_session_same_identity(self) -> None:
        fake = _FakeClient()
        hook = self._hook(fake)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            first = hook(platform="weixin", sender_id="wxid_alice",
                         session_id="agent:wechat-online:weixin:dm:dm_alice:session1",
                         user_message='"记住我叫张三" [User sent audio: C:\\a.silk]')
            self.assertEqual(first["action"], "block")
            second = hook(platform="weixin", sender_id="wxid_alice",
                          session_id="agent:wechat-online:weixin:dm:dm_alice:session2",
                          user_message="你好")
            self.assertNotEqual(second.get("action"), "block")
            self.assertIn("名字：张三", second["context"])

    def test_pre_llm_audio_annotation_does_not_leak_path(self) -> None:
        fake = _FakeClient()
        hook = self._hook(fake)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            hook(platform="weixin", sender_id="wxid_alice",
                 session_id="agent:wechat-online:weixin:dm:dm_alice",
                 user_message='"我叫什么" [User sent audio: C:\\private\\voice.silk]')
        for call in fake.calls:
            if len(call) > 1 and isinstance(call[1], dict):
                self.assertNotIn("C:\\private", str(call[1]))

    def test_group_context_is_isolated(self) -> None:
        fake = _FakeClient()
        fake.store[("", "wxid_alice", "group:group_1@chatroom")] = {"name": "群一"}
        fake.store[("", "wxid_alice", "group:group_2@chatroom")] = {"name": "群二"}
        hook = self._hook(fake)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = hook(platform="weixin", sender_id="wxid_alice",
                          session_id="agent:wechat-online:weixin:group:group_1@chatroom",
                          user_message="你好")
        self.assertIn("群一", result["context"])
        self.assertNotIn("群二", result["context"])

    def test_non_weixin_or_missing_identity_injects_no_preferences(self) -> None:
        fake = _FakeClient()
        fake.store[("", "wxid_alice", "dm")] = {"name": "张三"}
        hook = self._hook(fake)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            self.assertIsNone(hook(platform="telegram", sender_id="wxid_alice",
                                   session_id="agent:main:telegram:dm:1",
                                   user_message="hi"))
            result = hook(platform="weixin", sender_id="",
                          session_id="agent:wechat-online:weixin:dm:dm_alice",
                          user_message="hi")
        self.assertNotIn("张三", result["context"])

    def test_default_profile_still_blocks_and_injects_nothing(self) -> None:
        fake = _FakeClient()
        fake.store[("", "wxid_alice", "dm")] = {"name": "张三"}
        ctx = _Ctx(online_mode=False, require_online_profile=True,
                   online_profile="wechat-online", enabled=True, kb_id=KB_ID,
                   base_url="http://127.0.0.1:5000")
        hook = bridge_module._make_pre_llm_call(ctx)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            result = hook(platform="weixin", sender_id="wxid_alice",
                          session_id="agent:main:weixin:dm:dm_alice",
                          user_message="hi")
        self.assertEqual(result["action"], "block")
        self.assertNotIn("张三", result["message"])

    def test_cache_is_invalidated_by_a_local_command(self) -> None:
        fake = _FakeClient()
        fake.store[("", "wxid_alice", "dm")] = {"name": "张三"}
        hook = self._hook(fake)
        gateway = _Gateway()
        ctx = _Ctx(online_mode=True, enabled=True, kb_id=KB_ID,
                   base_url="http://127.0.0.1:5000")
        handler = bridge_module._make_handler(ctx)
        with patch.object(bridge_module, "IntegrationClient", lambda settings: fake):
            before = hook(platform="weixin", sender_id="wxid_alice",
                          session_id="agent:wechat-online:weixin:dm:dm_alice",
                          user_message="hi")
            self.assertIn("张三", before["context"])
            _run(handler(_Event("更新我的名字为李四"), gateway))
            after = hook(platform="weixin", sender_id="wxid_alice",
                         session_id="agent:wechat-online:weixin:dm:dm_alice",
                         user_message="hi")
        self.assertIn("李四", after["context"])
        self.assertNotIn("张三", after["context"])


class OutboundPayloadTests(unittest.TestCase):
    def test_memory_payload_has_identity_and_preference_only(self) -> None:
        client = IntegrationClient(_settings())
        with patch.object(client, "_request", return_value={"preference": {}}) as request:
            client.memory_remember(
                {"account_id": "", "sender_id": "wxid_alice",
                 "chat_id": "dm_alice", "chat_type": "dm"},
                "name", "张三")
        body = json.loads(request.call_args.kwargs["body"].decode("utf-8"))
        self.assertEqual(set(body), {"identity", "preference"})
        self.assertEqual(body["identity"], {
            "account_id": "", "sender_id": "wxid_alice",
            "chat_id": "dm_alice", "chat_type": "dm"})
        self.assertEqual(body["preference"], {"key": "name", "value": "张三"})
        self.assertNotIn("text", body)
        self.assertNotIn("message", body)
        self.assertEqual(request.call_args.args[1], "/api/integration/memory/remember")

    def test_forget_all_sends_no_arbitrary_identity(self) -> None:
        client = IntegrationClient(_settings())
        with patch.object(client, "_request", return_value={"deleted": 0}) as request:
            client.memory_forget(
                {"account_id": "", "sender_id": "wxid_alice",
                 "chat_id": "dm_alice", "chat_type": "dm"},
                None)
        body = json.loads(request.call_args.kwargs["body"].decode("utf-8"))
        self.assertEqual(set(body), {"identity", "key"})
        self.assertIsNone(body["key"])
        self.assertEqual(set(body["identity"]), {
            "account_id", "sender_id", "chat_id", "chat_type"})


if __name__ == "__main__":
    unittest.main()
