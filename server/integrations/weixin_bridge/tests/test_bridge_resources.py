"""Offline tests for WeChat-only GPU admission, queueing and lease release."""
from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

import sys

SERVER_DIR = Path(__file__).resolve().parents[3]
BRIDGE_DIR = SERVER_DIR / "integrations" / "weixin_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import bridge as bridge_module  # noqa: E402
from bridge import (  # noqa: E402
    RESOURCE_BUSY_MESSAGE,
    RESOURCE_PROCESSING_MESSAGE,
    RESOURCE_UNAVAILABLE_MESSAGE,
    load_settings,
    register,
)

TOKEN = "resource-test-token-0123456789abcdef"
ENV_KEYS = (
    "KB_INTEGRATION_TOKEN", "KB_BRIDGE_ENABLED", "KB_BRIDGE_KB_ID",
    "KB_API_BASE_URL", "KB_BRIDGE_MODE", "KB_BRIDGE_INBOX_DIR",
    "KB_BRIDGE_SOURCE", "KB_BRIDGE_NOTIFY", "KB_BRIDGE_TIMEOUT_SECONDS",
    "KB_BRIDGE_MAX_ATTACHMENTS", "KB_BRIDGE_OCR_TIMEOUT_SECONDS",
    "KB_BRIDGE_OCR_POLL_SECONDS", "KB_BRIDGE_OCR_MESSAGE_LIMIT",
    "KB_BRIDGE_RESOURCE_ADMISSION", "KB_BRIDGE_RESOURCE_QUEUE_LIMIT",
    "KB_BRIDGE_RESOURCE_QUEUE_TIMEOUT_SECONDS", "KB_BRIDGE_RESOURCE_POLL_SECONDS",
    "KB_BRIDGE_RESOURCE_MODEL_WAIT_SECONDS", "KB_BRIDGE_RESOURCE_LEASE_TTL_SECONDS",
)


class _Platform:
    def __init__(self, value: str = "weixin") -> None:
        self.value = value


class _Source:
    def __init__(self, chat_id: str = "wx-chat") -> None:
        self.platform = _Platform()
        self.chat_id = chat_id
        self.user_id = "wx-user"
        self.chat_type = "dm"
        self.thread_id = None


class _Event:
    def __init__(self, *, text: str = "", message_id: str = "m1",
                 message_type: str = "text", internal: bool = False) -> None:
        self.text = text
        self.message_id = message_id
        self.message_type = message_type
        self.source = _Source()
        self.internal = internal
        self.media_urls = []
        self.media_types = []


class _FakeHttpResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


class _FakeResourceBackend:
    def __init__(self, statuses: list[dict] | None = None) -> None:
        self.statuses = statuses or [self.idle()]
        self.leases: dict[str, str] = {}
        self.release_calls: list[dict] = []
        self.lease_error_code = ""
        self.requests: list[str] = []

    @staticmethod
    def active(doc_id: int = 5001, progress: str = "写入向量库 2/3") -> dict:
        return {
            "indexing": [{
                "doc_id": doc_id, "task_id": 1, "status": "running",
                "file_type": "pdf", "progress": progress,
            }],
            "scheduler": {"busy": True, "lease": {"kind": "index", "doc_id": doc_id}},
        }

    @staticmethod
    def idle() -> dict:
        return {"indexing": [], "scheduler": {"busy": False, "lease": None}}

    def urlopen(self, request, timeout=None):
        path = urllib.parse.urlparse(request.full_url).path
        self.requests.append(path)
        if path == "/api/integration/resources/status":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return _FakeHttpResponse({"code": 0, "msg": "ok", "data": status})
        if path == "/api/integration/resources/lease":
            if self.lease_error_code:
                raise urllib.error.HTTPError(
                    request.full_url, 409, "busy", {},
                    io.BytesIO(json.dumps({"code": 409, "data": {
                        "error_code": self.lease_error_code}}).encode("utf-8")))
            payload = json.loads((request.data or b"{}").decode("utf-8"))
            lease_id = f"lease-{len(self.leases) + 1}"
            self.leases[lease_id] = payload.get("owner", "")
            return _FakeHttpResponse({"code": 0, "msg": "ok", "data": {
                "lease_id": lease_id, "kind": "weixin_model", "expires_in": 300}})
        if path == "/api/integration/resources/release":
            payload = json.loads((request.data or b"{}").decode("utf-8"))
            self.release_calls.append(payload)
            released = self.leases.pop(payload.get("lease_id", ""), None) is not None
            return _FakeHttpResponse({"code": 0, "msg": "ok", "data": {
                "released": released}})
        if path == "/api/integration/uploads":
            return _FakeHttpResponse({"code": 0, "msg": "ok", "data": {
                "upload_id": "a" * 32}})
        if path == "/api/integration/documents/import":
            return _FakeHttpResponse({"code": 0, "msg": "ok", "data": {
                "doc_id": 5001, "task_id": 1, "status": "queued",
                "document_status": "pending", "deduplicated": False,
                "warnings": []}})
        raise AssertionError(f"unexpected resource path {path}")


class _Ctx:
    def __init__(self) -> None:
        self.hooks: dict[str, list] = {}

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)

    def get_config(self, key, default=None):
        return default


class ResourceAdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self._saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        os.environ["KB_INTEGRATION_TOKEN"] = TOKEN
        os.environ["KB_BRIDGE_ENABLED"] = "1"
        os.environ["KB_BRIDGE_KB_ID"] = "9"
        os.environ["KB_API_BASE_URL"] = "http://127.0.0.1:5000"
        os.environ["KB_BRIDGE_MODE"] = "upload"
        os.environ["KB_BRIDGE_RESOURCE_ADMISSION"] = "1"
        os.environ["KB_BRIDGE_RESOURCE_QUEUE_LIMIT"] = "4"
        os.environ["KB_BRIDGE_RESOURCE_QUEUE_TIMEOUT_SECONDS"] = "2"
        os.environ["KB_BRIDGE_RESOURCE_POLL_SECONDS"] = "0.01"
        os.environ["KB_BRIDGE_RESOURCE_MODEL_WAIT_SECONDS"] = "1"
        os.environ["KB_BRIDGE_RESOURCE_LEASE_TTL_SECONDS"] = "300"
        bridge_module._RECENT_DOCS.clear()
        bridge_module._MODEL_LEASES.clear()
        bridge_module._DEDUP = bridge_module.DedupStore()

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        bridge_module._RECENT_DOCS.clear()
        bridge_module._MODEL_LEASES.clear()
        self.tmp.cleanup()

    def _hooks(self):
        ctx = _Ctx()
        register(ctx)
        # The bridge registers its admission callbacks before tts_guard; tts_guard may add
        # another pre_llm_call context hook, so select the first callback of each hook.
        return {name: callbacks[0] for name, callbacks in ctx.hooks.items()}

    def _gateway(self):
        return type("Gateway", (), {
            "_is_user_authorized_for_source": lambda self, source: True,
        })()

    def test_pdf_upload_then_immediate_followup_ordering(self) -> None:
        backend = _FakeResourceBackend([_FakeResourceBackend.active(progress="解析文档")])
        hooks = self._hooks()
        pdf = Path(self.tmp.name) / "sample.pdf"
        pdf.write_bytes(b"%PDF-1.4\n% synthetic\n")
        upload = _Event(text="", message_id="upload-1", message_type="document")
        upload.media_urls = [str(pdf)]
        upload.media_types = ["application/pdf"]
        followup = _Event(text="这个文档处理得怎么样了？", message_id="follow-1")
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            rows = bridge_module.ingest(upload, load_settings(None))
            self.assertEqual(rows[0]["doc_id"], 5001)
            self.assertEqual(bridge_module._RECENT_DOCS.get("wx-chat"), 5001)
            result = asyncio.run(hooks["pre_gateway_dispatch"](
                followup, gateway=self._gateway()))
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("解析文档", result["text"])

    def test_ordinary_text_waits_for_indexing_then_proceeds(self) -> None:
        backend = _FakeResourceBackend([
            _FakeResourceBackend.active(), _FakeResourceBackend.active(),
            _FakeResourceBackend.idle()])
        hooks = self._hooks()
        event = _Event(text="你好", message_id="wait-1")
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            result = asyncio.run(hooks["pre_gateway_dispatch"](event, gateway=self._gateway()))
            admitted = asyncio.run(hooks["post_gateway_admission"](
                platform="weixin", message_id="wait-1", text="你好"))
        self.assertIsNone(result)
        self.assertIsNone(admitted)  # no processing receipt; normal agent turn may run

    def test_document_followup_gets_one_truthful_processing_reply(self) -> None:
        backend = _FakeResourceBackend([_FakeResourceBackend.active(progress="解析文档")])
        bridge_module._RECENT_DOCS.remember("wx-chat", 5001)
        hooks = self._hooks()
        event = _Event(text="这个文档好了吗？", message_id="doc-1")
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            result = asyncio.run(hooks["pre_gateway_dispatch"](event, gateway=self._gateway()))
            copy = result["text"]
            admitted = asyncio.run(hooks["post_gateway_admission"](
                platform="weixin", message_id="doc-1", text=copy))
            duplicate = asyncio.run(hooks["post_gateway_admission"](
                platform="weixin", message_id="doc-1", text=copy))
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("解析文档", copy)
        self.assertEqual(admitted, {"action": "handled", "reply": copy})
        self.assertIsNone(duplicate)

    def test_queue_saturation_returns_busy_copy_without_second_model(self) -> None:
        os.environ["KB_BRIDGE_RESOURCE_QUEUE_LIMIT"] = "1"
        backend = _FakeResourceBackend([_FakeResourceBackend.active()])
        hooks = self._hooks()
        first_event = _Event(text="你好一", message_id="sat-1")
        second_event = _Event(text="你好二", message_id="sat-2")

        async def scenario():
            first = asyncio.create_task(
                hooks["pre_gateway_dispatch"](first_event, gateway=self._gateway()))
            await asyncio.sleep(0.05)  # first is now waiting in the bounded queue
            second = await hooks["pre_gateway_dispatch"](
                second_event, gateway=self._gateway())
            backend.statuses = [_FakeResourceBackend.idle()]
            first_result = await asyncio.wait_for(first, timeout=2)
            return second, first_result

        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            second, first_result = asyncio.run(scenario())
        self.assertEqual(second["action"], "rewrite")
        self.assertEqual(second["text"], RESOURCE_BUSY_MESSAGE)
        self.assertIsNone(first_result)

    def test_queue_timeout_returns_truthful_processing_copy(self) -> None:
        os.environ["KB_BRIDGE_RESOURCE_QUEUE_TIMEOUT_SECONDS"] = "0.05"
        backend = _FakeResourceBackend([_FakeResourceBackend.active(progress="写入向量库 1/2")])
        hooks = self._hooks()
        event = _Event(text="普通问题", message_id="timeout-1")
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            result = asyncio.run(hooks["pre_gateway_dispatch"](event, gateway=self._gateway()))
        self.assertEqual(result["action"], "rewrite")
        self.assertEqual(result["text"], RESOURCE_PROCESSING_MESSAGE.format(
            progress="写入向量库 1/2"))

    def test_pre_llm_acquires_and_post_llm_releases_lease(self) -> None:
        backend = _FakeResourceBackend()
        hooks = self._hooks()
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            result = hooks["pre_llm_call"](
                platform="weixin", session_id="session-1", user_message="hello")
            self.assertIsNone(result)
            self.assertEqual(len(backend.leases), 1)
            hooks["post_llm_call"](platform="weixin", session_id="session-1")
        self.assertEqual(backend.leases, {})
        self.assertEqual(len(backend.release_calls), 1)

    def test_subagent_turn_skips_extra_lease(self) -> None:
        backend = _FakeResourceBackend()
        hooks = self._hooks()
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            result = hooks["pre_llm_call"](
                platform="weixin", session_id="child", user_message="hello",
                parent_session_id="parent")
        self.assertIsNone(result)
        self.assertEqual(backend.leases, {})

    def test_busy_lease_blocks_model_with_truthful_copy(self) -> None:
        backend = _FakeResourceBackend()
        backend.lease_error_code = "resource_timeout"
        hooks = self._hooks()
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            result = hooks["pre_llm_call"](
                platform="weixin", session_id="session-2", user_message="hello")
        self.assertEqual(result, {"action": "block", "message": RESOURCE_BUSY_MESSAGE})
        self.assertEqual(backend.leases, {})

    def test_unreachable_scheduler_blocks_without_starting_model(self) -> None:
        hooks = self._hooks()
        with patch.object(urllib.request, "urlopen", side_effect=urllib.error.URLError("down")):
            result = hooks["pre_llm_call"](
                platform="weixin", session_id="session-3", user_message="hello")
        self.assertEqual(result, {"action": "block", "message": RESOURCE_UNAVAILABLE_MESSAGE})


if __name__ == "__main__":
    unittest.main()
