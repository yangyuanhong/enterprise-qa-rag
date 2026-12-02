r"""Offline dispatch probe: real GatewayRunner, synthetic Weixin events.

This exercises the actual gateway ingress/turn plumbing (``_handle_message``,
multiplex profile routing, session authorities, provenance, plugin hooks,
delivery) with:
* a fake platform adapter (captures sends),
* a fake agent (no provider/network),
* a fake integration client (no local KB backend).

Cases: two ordinary turns in the same online session, a document+caption turn,
a voice transcript that is a local KB question, a local direct answer, a missing
route (default-profile refusal) and a parked/disabled route (dropped before the
turn).  No gateway process, WeChat, model, TTS, MySQL/Chroma or real message is
touched.

Run with the Hermes venv Python from the Hermes source directory:
    $env:HERMES_HOME='<repo>\runtime\hermes'
    $env:HERMES_DISABLE_LAZY_INSTALLS='1'
    python <repo>\server\integrations\weixin_bridge\tests\gateway_dispatch_probe.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
# Unit/local runs default to the source tree; T22_PLUGIN_SOURCE points the same
# probe at the actual installed plugin directory for deployment verification.
_INSTALLED = str(os.environ.get("T22_PLUGIN_SOURCE") or "").strip()
SOURCE_PLUGIN = Path(_INSTALLED) if _INSTALLED else (
    REPO / "server" / "integrations" / "weixin_bridge")
PLUGIN_FILES = (
    "__init__.py", "bridge.py", "followup.py", "memory.py", "ocr_response.py",
    "online_guard.py", "plugin.yaml", "reply_guard.py", "tts_guard.py",
)
KB_ID = 9
DOC_ID = 5001
SECRET = "示例候选人林小舟：本科学历，五年后端开发经验，熟悉 Python 与 SQL。"


def _build_home(root: Path) -> Path:
    home = root / "home"
    for sub in ("sessions", "memories", "skills"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(f'''_config_version: 54
model:
  default: deepseek-flash
  provider: custom
  base_url: http://127.0.0.1:9/v1
  api_key: synthetic
gateway:
  multiplex_profiles: true
  profile_routes:
    - name: weixin-online
      platform: weixin
      profile: wechat-online
platforms:
  weixin:
    stt_echo_transcripts: false
platform_toolsets:
  weixin: [tts]
plugins:
  enabled: [enterprise-kb-weixin-bridge]
  entries:
    enterprise-kb-weixin-bridge:
      settings:
        enabled: true
        online_mode: false
        require_online_profile: true
        online_profile: wechat-online
        base_url: http://127.0.0.1:9
        kb_id: {KB_ID}
''', encoding="utf-8")
    (home / ".env").write_text(
        "KB_INTEGRATION_TOKEN=synthetic\nWEIXIN_ALLOW_ALL_USERS=1\n"
        "WEIXIN_ACCOUNT_ID=wxid_bot_probe\n"
        "DEEPSEEK_API_KEY=synthetic\n", encoding="utf-8")

    profile = home / "profiles" / "wechat-online"
    for sub in ("sessions", "memories", "skills", "logs", "workspace"):
        (profile / sub).mkdir(parents=True, exist_ok=True)
    (profile / "config.yaml").write_text(f'''_config_version: 54
model:
  default: deepseek-flash
  provider: custom
  base_url: http://127.0.0.1:9/v1
  api_key: synthetic
platform_toolsets:
  weixin: [tts]
plugins:
  enabled: [enterprise-kb-weixin-bridge]
  entries:
    enterprise-kb-weixin-bridge:
      settings:
        enabled: true
        online_mode: true
        require_online_profile: false
        base_url: http://127.0.0.1:9
        kb_id: {KB_ID}
mcp_servers: {{}}
''', encoding="utf-8")
    (profile / ".env").write_text(
        "KB_INTEGRATION_TOKEN=synthetic\nWEIXIN_ALLOW_ALL_USERS=1\n"
        "WEIXIN_ACCOUNT_ID=wxid_bot_probe\n"
        "DEEPSEEK_API_KEY=synthetic\n", encoding="utf-8")
    (profile / ".weixin-online-profile").write_text("marker\n", encoding="utf-8")

    for target in (home / "plugins" / "enterprise-kb-weixin-bridge",
                   profile / "plugins" / "enterprise-kb-weixin-bridge"):
        target.mkdir(parents=True, exist_ok=True)
        for name in PLUGIN_FILES:
            shutil.copy2(SOURCE_PLUGIN / name, target / name)
    return home


class _FakeClient:
    prefs = {}
    memory_calls = []

    def __init__(self, settings=None):
        pass

    def search_kb(self, kb_id, query, limit=4):
        return {"results": [{
            "chunk_id": "c0", "doc_id": DOC_ID, "kb_id": KB_ID,
            "file_name": "示例简历.pdf", "page": 1, "section": "工作经历",
            "content": SECRET, "score": 0.9,
        }]}

    def get_document(self, doc_id):
        return {"document": {"id": DOC_ID, "kb_id": KB_ID,
                             "file_name": "示例简历.pdf", "file_type": "pdf",
                             "status": 1, "progress": ""}}

    def search_document(self, kb_id, doc_id, query, limit=4):
        return {"results": [{
            "chunk_id": "c0", "doc_id": DOC_ID, "kb_id": KB_ID,
            "file_name": "示例简历.pdf", "page": 1, "section": "工作经历",
            "content": SECRET, "score": 0.9,
        }]}

    def get_document_excerpts(self, doc_id, limit=4):
        return {"excerpts": []}

    @staticmethod
    def _key(identity):
        return (str(identity.get("account_id") or ""),
                str(identity.get("sender_id") or ""),
                str(identity.get("chat_type") or ""),
                str(identity.get("chat_id") or ""))

    def memory_list(self, identity):
        self.memory_calls.append(("list", dict(identity)))
        values = self.prefs.get(self._key(identity), {})
        return {"preferences": [{"key": key, "value": values[key]}
                                for key in ("name", "reply_language", "reply_format")
                                if key in values]}

    def memory_remember(self, identity, key, value):
        self.memory_calls.append(("remember", dict(identity), key, value))
        self.prefs.setdefault(self._key(identity), {})[key] = value
        return {"preference": {"key": key, "value": value}, "created": True}

    def memory_update(self, identity, key, value):
        self.memory_calls.append(("update", dict(identity), key, value))
        values = self.prefs.setdefault(self._key(identity), {})
        if key not in values:
            raise RuntimeError("not found")
        values[key] = value
        return {"preference": {"key": key, "value": value}, "created": False}

    def memory_forget(self, identity, key=None):
        self.memory_calls.append(("forget", dict(identity), key))
        values = self.prefs.get(self._key(identity), {})
        if key is None:
            count = len(values)
            values.clear()
        else:
            count = 1 if key in values else 0
            values.pop(key, None)
        return {"deleted": count, "key": key}


def _bridge_module():
    for module in list(sys.modules.values()):
        path = str(getattr(module, "__file__", "") or "")
        if path.endswith("enterprise-kb-weixin-bridge" + os.sep + "bridge.py"):
            return module
    raise RuntimeError("bridge plugin module not loaded")


async def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="weixin-dispatch-"))
    home = _build_home(root)
    # The Hermes bootstrap must see the owner home at process start; the script
    # then moves the active home to the isolated fixture before importing gateway.
    os.environ["HERMES_HOME"] = str(home)
    os.environ["KB_INTEGRATION_TOKEN"] = "synthetic"

    from gateway.config import Platform, PlatformConfig, load_gateway_config
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_ingress_context import native_callback, register_transport_home
    from hermes_cli import plugins as plugin_module
    import tools.transcription_tools as transcription

    class FakeAdapter(BasePlatformAdapter):
        def __init__(self, config, runner):
            super().__init__(config, Platform.WEIXIN)
            self.gateway_runner = runner
            self._owner_profile = "default"
            self.sent = []

        async def connect(self, *, is_reconnect=False):
            return True

        async def disconnect(self):
            return None

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            self.sent.append(str(content))
            return SendResult(success=True, message_id=f"m{len(self.sent)}")

        async def get_chat_info(self, chat_id):
            return {"name": "synthetic", "type": "dm"}

        async def send_typing(self, chat_id, metadata=None):
            return None

        async def stop_typing(self, chat_id):
            return None

    cfg = load_gateway_config()
    cfg.multiplex_profiles = True
    runner = GatewayRunner(cfg)
    adapter = FakeAdapter(PlatformConfig(enabled=True), runner)
    runner.adapters = {Platform.WEIXIN: adapter}
    runner._wire_adapter_handlers(adapter)
    authority = await initialize_session_authority(
        runner, profile_id="default", instance_id="offline-dispatch-probe")
    online_home = home / "profiles" / "wechat-online"
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    _token = set_hermes_home_override(online_home)
    try:
        online_authority = await initialize_session_authority(
            runner, profile_id="wechat-online",
            instance_id="offline-dispatch-probe-online", register=False)
    finally:
        reset_hermes_home_override(_token)
    from gateway.session_authorities import SessionAuthorities
    registry = SessionAuthorities(home, multiplexed=True)
    registry.add(home, authority, name="default")
    registry.add(online_home, online_authority, name="wechat-online")
    runner.session_authorities = registry
    cfg._runtime_profile_homes = [("default", home), ("wechat-online", online_home)]
    runner._native_transport_homes = {None: home, "wechat-online": home,
                                      "default": home}
    register_transport_home(runner, None, home)
    register_transport_home(runner, "wechat-online", home)

    plugin_manager = plugin_module.get_plugin_manager()
    plugin_manager.discover_and_load()
    bridge = _bridge_module()
    bridge.IntegrationClient = _FakeClient
    _FakeClient.prefs.clear()
    _FakeClient.memory_calls.clear()
    bridge.handle_event = lambda event, settings, receipt_only=False: (
        "已导入《示例简历.pdf》（文档 #5001，任务 #7）")
    bridge._RECENT_DOCS.remember("wxid_synthetic", DOC_ID, kb_id=KB_ID,
                                 file_name="示例简历.pdf")

    calls = []

    async def fake_agent(event, source, session_key, generation):
        calls.append({"text": event.text, "profile": source.profile,
                      "key": session_key})
        return "合成在线回答"

    runner._handle_message_with_agent = fake_agent
    transcription.transcribe_audio = lambda *a, **k: {
        "success": True, "transcript": "知识库里年假怎么规定？", "provider": "fake"}

    def source_for(profile: str, *, sender: str = "wxid_synthetic",
                   chat_id: str = "wxid_synthetic", chat_type: str = "dm"):
        source = adapter.build_source(chat_id=chat_id, user_id=sender,
                                      chat_type=chat_type)
        if profile == "":
            source.profile_route_rejected = True
        else:
            source.profile = profile
            source.profile_route_rejected = False
        return source

    async def dispatch(event):
        with native_callback(runner, event, home):
            return await runner._handle_message(event)

    results = {}
    try:
        # Two ordinary turns through the online route.
        first = MessageEvent(text="你好", source=source_for("wechat-online"),
                             message_id="t1")
        second = MessageEvent(text="继续", source=source_for("wechat-online"),
                              message_id="t2")
        r1 = await dispatch(first)
        r2 = await dispatch(second)
        results["two_turn_answers"] = [r1, r2]
        results["two_turn_agent_calls"] = list(calls)
        results["two_turn_same_session"] = (
            len(calls) == 2 and calls[0]["key"] == calls[1]["key"])

        # A document with a caption that is a local KB question: the bridge must
        # answer locally and the agent must not run.
        caption_calls_before = len(calls)
        doc = Path(root) / "示例简历.pdf"
        doc.write_bytes(b"%PDF synthetic")
        caption_event = MessageEvent(
            text="这份简历怎么样？", message_type=MessageType.DOCUMENT,
            source=source_for("wechat-online"), message_id="doc1",
            media_urls=[str(doc)], media_types=["application/pdf"])
        caption_result = await dispatch(caption_event)
        results["caption_result"] = caption_result
        results["caption_agent_called"] = len(calls) != caption_calls_before
        results["caption_sent"] = list(adapter.sent)

        # A voice note whose transcript is a local KB question: use the real
        # gateway STT/preparation method, then dispatch the prepared transcript.
        adapter.sent.clear()
        voice_calls_before = len(calls)
        clip = Path(root) / "note.ogg"
        clip.write_bytes(b"OggS synthetic")
        voice_event = MessageEvent(
            text="", message_type=MessageType.VOICE,
            source=source_for("wechat-online"), message_id="v1",
            media_urls=[str(clip)], media_types=["audio/ogg"])
        prepared = await runner._prepare_inbound_message_text(
            event=voice_event, source=voice_event.source, history=[])
        results["voice_transcript"] = prepared
        transcript_event = MessageEvent(
            text=prepared, message_type=MessageType.TEXT,
            source=source_for("wechat-online"), message_id="v2")
        voice_result = await dispatch(transcript_event)
        results["voice_result"] = voice_result
        results["voice_agent_called"] = len(calls) != voice_calls_before
        results["voice_sent"] = list(adapter.sent)

        # Missing route: remove the route table for this synthetic message so the
        # source stays on the default profile.  The default bridge must refuse
        # locally, with no agent turn.
        adapter.sent.clear()
        missing_calls_before = len(calls)
        saved_routes = list(runner.config.profile_routes)
        runner.config.profile_routes = []
        missing_source = adapter.build_source(chat_id="wxid_synthetic",
                                              user_id="wxid_synthetic", chat_type="dm")
        runner.config.profile_routes = saved_routes
        missing_event = MessageEvent(text="知识库里年假怎么规定？",
                                     source=missing_source, message_id="m1")
        missing_result = await dispatch(missing_event)
        results["missing_result"] = missing_result
        results["missing_agent_called"] = len(calls) != missing_calls_before
        results["missing_sent"] = list(adapter.sent)
        results["missing_refusal"] = (
            bool(adapter.sent) and "在线隔离会话不可用" in adapter.sent[0])

        # A route to a parked/disabled profile is rejected before the turn; the
        # default-profile guard must still refuse, with no agent call.
        adapter.sent.clear()
        disabled_calls_before = len(calls)
        disabled_source = source_for("wechat-online")
        disabled_source.profile_route_rejected = True
        disabled_event = MessageEvent(
            text="知识库里年假怎么规定？", source=disabled_source, message_id="d1")
        disabled_result = await dispatch(disabled_event)
        results["disabled_result"] = disabled_result
        results["disabled_agent_called"] = len(calls) != disabled_calls_before
        results["disabled_sent"] = list(adapter.sent)
        results["disabled_dropped_without_agent"] = (
            disabled_result is None and not adapter.sent
            and len(calls) == disabled_calls_before)

        # T22: explicit preference commands go through the real gateway dispatch.
        # The bridge must derive sender/chat from the synthetic MessageEvent, not
        # from the command text, and must never start an agent turn.
        adapter.sent.clear()
        memory_agent_before = len(calls)
        remember_result = await dispatch(MessageEvent(
            text="记住我叫张三", message_id="mem1",
            source=source_for("wechat-online", sender="wxid_t22_a",
                              chat_id="dm_t22_a")))
        results["memory_remember_result"] = remember_result
        results["memory_remember_sent"] = list(adapter.sent)
        results["memory_remember_agent_called"] = len(calls) != memory_agent_before

        adapter.sent.clear()
        other_result = await dispatch(MessageEvent(
            text="查看我的偏好", message_id="mem2",
            source=source_for("wechat-online", sender="wxid_t22_b",
                              chat_id="dm_t22_b")))
        results["memory_other_sender_result"] = other_result
        results["memory_other_sender_sent"] = list(adapter.sent)

        adapter.sent.clear()
        own_result = await dispatch(MessageEvent(
            text="查看我的偏好", message_id="mem3",
            source=source_for("wechat-online", sender="wxid_t22_a",
                              chat_id="dm_t22_a")))
        results["memory_own_result"] = own_result
        results["memory_own_sent"] = list(adapter.sent)

        adapter.sent.clear()
        group_result = await dispatch(MessageEvent(
            text="查看我的偏好", message_id="mem4",
            source=source_for("wechat-online", sender="wxid_t22_a",
                              chat_id="group_t22@chatroom", chat_type="group")))
        results["memory_group_result"] = group_result
        results["memory_group_sent"] = list(adapter.sent)

        adapter.sent.clear()
        forget_result = await dispatch(MessageEvent(
            text="忘记我的名字", message_id="mem5",
            source=source_for("wechat-online", sender="wxid_t22_a",
                              chat_id="dm_t22_a")))
        results["memory_forget_result"] = forget_result
        results["memory_forget_sent"] = list(adapter.sent)

        adapter.sent.clear()
        after_forget = await dispatch(MessageEvent(
            text="查看我的偏好", message_id="mem6",
            source=source_for("wechat-online", sender="wxid_t22_a",
                              chat_id="dm_t22_a")))
        results["memory_after_forget_result"] = after_forget
        results["memory_after_forget_sent"] = list(adapter.sent)

        adapter.sent.clear()
        compound_result = await dispatch(MessageEvent(
            text="please remember my name is Lin, I do frontend, call me brother",
            message_id="mem7",
            source=source_for("wechat-online", sender="wxid_t22_c",
                              chat_id="dm_t22_c")))
        results["memory_compound_result"] = compound_result
        results["memory_compound_sent"] = list(adapter.sent)
        results["memory_compound_store"] = dict(
            _FakeClient.prefs.get(("wxid_bot_probe", "wxid_t22_c", "dm", "dm_t22_c"), {}))
        results["memory_calls"] = list(_FakeClient.memory_calls)
    finally:
        # Do not close the persistence handle while the admission drain is still
        # settling; the temporary tree is disposable.
        await asyncio.sleep(0.05)

    checks = {
        "two_turn_answers": results["two_turn_answers"] == ["合成在线回答", "合成在线回答"],
        "two_turn_same_online_session": (
            results["two_turn_same_session"]
            and all(c["profile"] == "wechat-online"
                    and c["key"].startswith("agent:wechat-online:")
                    for c in results["two_turn_agent_calls"])),
        "caption_local_without_agent": (
            not results["caption_agent_called"]
            and any(SECRET in text for text in results["caption_sent"])),
        "voice_transcript_local_without_agent": (
            "知识库" in results["voice_transcript"]
            and not results["voice_agent_called"]
            and any(SECRET in text for text in results["voice_sent"])),
        "missing_profile_refused_locally": (
            not results["missing_agent_called"] and results["missing_refusal"]),
        "disabled_profile_dropped_without_agent": (
            results["disabled_dropped_without_agent"]),
        "memory_command_local_without_agent": (
            not results["memory_remember_agent_called"]
            and any("已记住名字：张三" in text
                    for text in results["memory_remember_sent"])),
        "memory_per_sender_isolation": (
            any("还没有设置任何偏好" in text
                for text in results["memory_other_sender_sent"])
            and any("名字：张三" in text for text in results["memory_own_sent"])),
        "memory_group_isolation": any(
            "还没有设置任何偏好" in text
            for text in results["memory_group_sent"]),
        "memory_forget_and_cleanup": (
            any("已忘记名字" in text for text in results["memory_forget_sent"])
            and any("还没有设置任何偏好" in text
                    for text in results["memory_after_forget_sent"])),
        "memory_identity_from_dispatch_not_text": (
            any(call[0] == "remember"
                and call[1].get("account_id") == "wxid_bot_probe"
                and call[1].get("sender_id") == "wxid_t22_a"
                and call[1].get("chat_id") == "dm_t22_a"
                and call[1].get("chat_type") == "dm"
                for call in results["memory_calls"])
            and all(call[1].get("account_id") == "wxid_bot_probe"
                    for call in results["memory_calls"]
                    if len(call) > 1 and isinstance(call[1], dict))
            and all("text" not in call[1]
                    for call in results["memory_calls"]
                    if len(call) > 1 and isinstance(call[1], dict))),
        "memory_compound_saves_only_supported": (
            any("已记住名字：Lin" in text for text in results["memory_compound_sent"])
            and any("未保存" in text for text in results["memory_compound_sent"])
            and results["memory_compound_store"] == {"name": "Lin"}),
    }
    print(json.dumps({"checks": checks, "results": results},
                     ensure_ascii=False, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
