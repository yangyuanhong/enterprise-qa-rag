"""Weixin bridge OCR response tests: synthetic events + a mocked EnterpriseQABase backend.

Run from the server directory (no MySQL/Chroma/Ollama, no real gateway, no real WeChat):

    .\\.venv\\Scripts\\python.exe -m unittest integrations.weixin_bridge.tests.test_bridge_ocr -v
"""
from __future__ import annotations

import asyncio
import hashlib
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
for _p in (str(BRIDGE_DIR),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import bridge as bridge_module  # noqa: E402
from bridge import (  # noqa: E402
    IntegrationClient,
    _adapter_send,
    _deliver_ocr,
    is_image_only_event,
    load_settings,
    register,
)
from ocr_response import (  # noqa: E402
    EMPTY_MESSAGE,
    FAILED_MESSAGE,
    INFRASTRUCTURE_MESSAGE,
    INVALID_IMAGE_MESSAGE,
    NOT_IMAGE_MESSAGE,
    PROGRESS_MESSAGE,
    result_messages,
    run_ocr_response,
    split_bounded,
)


TOKEN = "ocr-test-token-very-secret-0123456789"
ENV_KEYS = (
    "KB_INTEGRATION_TOKEN", "KB_BRIDGE_ENABLED", "KB_BRIDGE_KB_ID",
    "KB_API_BASE_URL", "KB_BRIDGE_MODE", "KB_BRIDGE_INBOX_DIR",
    "KB_BRIDGE_SOURCE", "KB_BRIDGE_NOTIFY", "KB_BRIDGE_TIMEOUT_SECONDS",
    "KB_BRIDGE_MAX_ATTACHMENTS", "KB_BRIDGE_OCR_TIMEOUT_SECONDS",
    "KB_BRIDGE_OCR_POLL_SECONDS", "KB_BRIDGE_OCR_MESSAGE_LIMIT",
)


class _Platform:
    def __init__(self, value: str) -> None:
        self.value = value


class _Source:
    def __init__(self, platform: str = "weixin", chat_id: str = "wx-ocr-1") -> None:
        self.platform = _Platform(platform)
        self.chat_id = chat_id
        self.chat_type = "dm"


class _Event:
    def __init__(self, *, message_type: str = "photo", media_urls=None, media_types=None,
                 platform: str = "weixin", message_id: str = "wx-ocr-msg-1", text: str = "",
                 internal: bool = False) -> None:
        self.text = text
        self.message_type = message_type
        self.source = _Source(platform)
        self.message_id = message_id
        self.media_urls = list(media_urls or [])
        self.media_types = list(media_types or [])
        self.internal = internal


class _FakeResponse:
    def __init__(self, payload) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


def _extract_upload_bytes(data: bytes, headers: dict) -> bytes:
    """Pull the file bytes out of the bridge's multipart upload body."""
    ctype = headers.get("Content-Type", headers.get("Content-type", "")) or ""
    boundary = ""
    for part in ctype.split(";"):
        part = part.strip()
        if part.startswith("boundary="):
            boundary = part.split("=", 1)[1].strip('"')
    sep = b"\r\n\r\n"
    idx = data.find(sep)
    start = idx + len(sep) if idx != -1 else 0
    closing = b"\r\n--" + boundary.encode("utf-8") + b"--\r\n"
    end = data.rfind(closing)
    return data[start:end if end != -1 else None]


class _FakeBackend:
    """Answers /uploads, /documents/import (with content dedup) and /documents/<id>/ocr."""

    def __init__(self, ocr_by_doc: dict | None = None) -> None:
        self.requests = []
        self._counter = 0
        self._doc_counter = 0
        self._content_doc = {}  # sha256 -> doc_id
        self._ocr_by_doc = ocr_by_doc or {}
        self.import_count = 0  # non-deduplicated imports (fresh OCR-triggering imports)

    def _upload_id(self) -> str:
        self._counter += 1
        return f"{self._counter:032x}"

    def _new_doc_id(self) -> int:
        self._doc_counter += 1
        return 5000 + self._doc_counter

    def urlopen(self, request, timeout=None):
        method = request.get_method() if hasattr(request, "get_method") else request.method
        url = request.full_url
        headers = {k: v for k, v in request.header_items()}
        self.requests.append({"method": method, "url": url, "data": request.data,
                              "headers": headers})
        path = urllib.parse.urlparse(url).path
        if path == "/api/integration/uploads":
            content = _extract_upload_bytes(request.data or b"", headers)
            digest = hashlib.sha256(content).hexdigest()
            upload_id = self._upload_id()
            self._content_doc.setdefault(digest, None)
            # remember upload_id -> digest for the import step
            self._upload_digest = getattr(self, "_upload_digest", {})
            self._upload_digest[upload_id] = digest
            return _FakeResponse({"code": 0, "msg": "ok",
                                  "data": {"upload_id": upload_id}})
        if path == "/api/integration/documents/import":
            form = urllib.parse.parse_qs((request.data or b"").decode("utf-8"))
            upload_id = (form.get("upload_id") or [""])[0]
            digest = getattr(self, "_upload_digest", {}).get(upload_id)
            if digest in self._content_doc and self._content_doc[digest] is not None:
                doc_id = self._content_doc[digest]
                return _FakeResponse({"code": 0, "msg": "ok", "data": {
                    "doc_id": doc_id, "task_id": None, "status": "done",
                    "document_status": "done", "deduplicated": True,
                    "idempotency_source": "content_sha256", "warnings": []}})
            doc_id = self._new_doc_id()
            if digest:
                self._content_doc[digest] = doc_id
            self.import_count += 1
            return _FakeResponse({"code": 0, "msg": "ok", "data": {
                "doc_id": doc_id, "task_id": doc_id + 1, "status": "queued",
                "document_status": "pending", "deduplicated": False, "warnings": []}})
        if path.startswith("/api/integration/documents/") and path.endswith("/ocr"):
            doc_id = int(path.split("/")[-2])
            payload = self._ocr_by_doc.get(doc_id,
                                           {"ocr_status": "available", "text": "识别文本"})
            return _FakeResponse({"code": 0, "msg": "ok", "data": payload})
        raise AssertionError(f"unexpected path {path}")


class PureTests(unittest.TestCase):
    def test_split_bounded_orders_and_respects_limit(self) -> None:
        text = "\n".join(f"第{i}行" for i in range(1, 60))
        chunks = split_bounded(text, limit=20)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertTrue(chunk)
            self.assertLessEqual(len(chunk), 20)
        joined = "\n".join(chunks)
        # order preserved: line markers stay in ascending order in the joined text
        self.assertLess(joined.index("第1行"), joined.index("第59行"))
        self.assertLess(joined.index("第30行"), joined.index("第31行"))

    def test_split_bounded_single_line_hard_split(self) -> None:
        text = "字" * 45
        chunks = split_bounded(text, limit=20)
        self.assertEqual(len(chunks), 3)
        self.assertEqual("".join(chunks), text)

    def test_split_bounded_short_text_is_one_chunk(self) -> None:
        self.assertEqual(split_bounded("短文本", limit=2000), ["短文本"])
        self.assertEqual(split_bounded("", limit=2000), [])

    def test_result_messages_available_splits_text(self) -> None:
        text = "字" * 45
        messages = result_messages("available", text, limit=20)
        self.assertEqual(len(messages), 3)

    def test_result_messages_fixed_copy(self) -> None:
        self.assertEqual(result_messages("empty", "", limit=2000), [EMPTY_MESSAGE])
        self.assertEqual(result_messages("invalid_image", "", limit=2000), [INVALID_IMAGE_MESSAGE])
        self.assertEqual(result_messages("infrastructure", "", limit=2000), [INFRASTRUCTURE_MESSAGE])
        self.assertEqual(result_messages("failed", "", limit=2000), [FAILED_MESSAGE])
        self.assertEqual(result_messages("other", "", limit=2000), [FAILED_MESSAGE])
        self.assertEqual(result_messages("not_image", "", limit=2000), [NOT_IMAGE_MESSAGE])
        self.assertEqual(result_messages("unknown", "", limit=2000), [FAILED_MESSAGE])


class OrchestratorTests(unittest.TestCase):
    def _recorder(self):
        return {"sent": [], "typing": 0, "stopped": 0}

    def test_success_sends_one_final_and_stops_typing(self) -> None:
        rec = self._recorder()

        async def fetch(doc_id):
            return {"ocr_status": "available", "text": "第一行\n第二行"}

        async def send(text):
            rec["sent"].append(text)

        async def set_typing():
            rec["typing"] += 1

        async def stop_typing():
            rec["stopped"] += 1

        delivered = asyncio.run(run_ocr_response(
            fetch, 1, send=send, set_typing=set_typing, stop_typing=stop_typing,
            poll_interval=0.01, timeout=1.0))
        self.assertEqual(rec["typing"], 1)
        self.assertEqual(rec["stopped"], 1)
        self.assertEqual(rec["sent"], ["第一行\n第二行"])
        self.assertEqual(delivered, rec["sent"])

    def test_progress_is_opt_in(self) -> None:
        rec = self._recorder()

        async def fetch(doc_id):
            return {"ocr_status": "available", "text": "最终文本"}

        async def send(text):
            rec["sent"].append(text)

        asyncio.run(run_ocr_response(
            fetch, 1, send=send, poll_interval=0.01, timeout=1.0, send_progress=True))
        self.assertEqual(rec["sent"], [PROGRESS_MESSAGE, "最终文本"])

    def test_empty_maps_to_fixed_copy(self) -> None:
        rec = self._recorder()

        async def fetch(doc_id):
            return {"ocr_status": "empty", "text": ""}

        async def send(text):
            rec["sent"].append(text)

        asyncio.run(run_ocr_response(fetch, 1, send=send, poll_interval=0.01, timeout=1.0))
        self.assertEqual(rec["sent"], [EMPTY_MESSAGE])

    def test_fetch_failure_maps_to_infrastructure(self) -> None:
        rec = self._recorder()

        async def fetch(doc_id):
            raise RuntimeError("backend down")

        async def send(text):
            rec["sent"].append(text)

        async def stop_typing():
            rec["stopped"] += 1

        asyncio.run(run_ocr_response(fetch, 1, send=send, stop_typing=stop_typing,
                                     poll_interval=0.01, timeout=1.0))
        self.assertEqual(rec["sent"], [INFRASTRUCTURE_MESSAGE])
        self.assertEqual(rec["stopped"], 1)

    def test_pending_until_timeout_maps_to_failed(self) -> None:
        rec = self._recorder()

        async def fetch(doc_id):
            return {"ocr_status": "pending", "text": ""}

        async def send(text):
            rec["sent"].append(text)

        asyncio.run(run_ocr_response(fetch, 1, send=send, poll_interval=0.01, timeout=0.05))
        self.assertEqual(rec["sent"], [FAILED_MESSAGE])

    def test_other_status_is_terminal_failed_without_polling(self) -> None:
        rec = self._recorder()
        state = {"calls": 0}

        async def fetch(doc_id):
            state["calls"] += 1
            return {"ocr_status": "other", "text": ""}

        async def send(text):
            rec["sent"].append(text)

        asyncio.run(run_ocr_response(fetch, 1, send=send, poll_interval=0.01, timeout=5.0))
        self.assertEqual(state["calls"], 1)  # terminal immediately, never times out
        self.assertEqual(rec["sent"], [FAILED_MESSAGE])

    def test_pending_then_available_polls_until_terminal(self) -> None:
        rec = self._recorder()
        state = {"calls": 0}

        async def fetch(doc_id):
            state["calls"] += 1
            if state["calls"] < 3:
                return {"ocr_status": "pending", "text": ""}
            return {"ocr_status": "available", "text": "最终文本"}

        async def send(text):
            rec["sent"].append(text)

        asyncio.run(run_ocr_response(fetch, 1, send=send, poll_interval=0.01, timeout=1.0))
        self.assertEqual(state["calls"], 3)
        self.assertEqual(rec["sent"], ["最终文本"])

    def test_cleanup_stops_typing_even_when_send_raises(self) -> None:
        rec = self._recorder()

        async def fetch(doc_id):
            return {"ocr_status": "available", "text": "文本"}

        async def send(text):
            rec["sent"].append(text)
            raise RuntimeError("send failed")

        async def stop_typing():
            rec["stopped"] += 1

        with self.assertRaises(RuntimeError):
            asyncio.run(run_ocr_response(fetch, 1, send=send, stop_typing=stop_typing,
                                         poll_interval=0.01, timeout=1.0))
        self.assertEqual(rec["stopped"], 1)


class _TokenStore:
    def get(self, account_id, chat_id):
        return "ctx-token"


class _ChunkAdapter:
    MAX_MESSAGE_LENGTH = 2000
    _account_id = "account"

    def __init__(self):
        self._token_store = _TokenStore()
        self.chunks = []
        self.plain = []

    def format_message(self, content):
        return content

    def max_message_length_for_chat(self, chat_id):
        return self.MAX_MESSAGE_LENGTH

    async def send(self, chat_id, content):
        self.plain.append((chat_id, content))

    async def _send_text_chunk(self, *, chat_id, chunk, context_token, client_id):
        self.chunks.append((chat_id, chunk, context_token, client_id))


class _FakeAdapter:
    def __init__(self):
        self.sent = []
        self.typing = 0
        self.stopped = 0

    async def send(self, chat_id, text):
        self.sent.append((chat_id, text))

    async def send_typing(self, chat_id):
        self.typing += 1

    async def stop_typing(self, chat_id):
        self.stopped += 1


class AdapterDeliveryTests(unittest.TestCase):
    def test_two_short_ocr_lines_are_one_chunk(self) -> None:
        adapter = _ChunkAdapter()
        send = _adapter_send(adapter, "chat", limit=2000)
        asyncio.run(send("a\nb"))
        self.assertEqual([chunk for _, chunk, _, _ in adapter.chunks], ["a\nb"])
        self.assertEqual(adapter.plain, [])  # did not take the chatty-block split path

    def test_long_ocr_text_splits_only_at_the_adapter_cap(self) -> None:
        adapter = _ChunkAdapter()
        send = _adapter_send(adapter, "chat", limit=2000)
        text = "x" * 4500
        asyncio.run(send(text))
        chunks = [chunk for _, chunk, _, _ in adapter.chunks]
        self.assertGreaterEqual(len(chunks), 3)
        self.assertTrue(all(len(chunk) <= 2000 for chunk in chunks))
        self.assertEqual("".join(chunks), text)  # no silent truncation
        self.assertEqual(adapter.plain, [])


class BridgeIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["KB_INTEGRATION_TOKEN"] = TOKEN
        os.environ["KB_BRIDGE_ENABLED"] = "1"
        os.environ["KB_BRIDGE_KB_ID"] = "1"
        os.environ["KB_BRIDGE_MODE"] = "upload"
        os.environ["KB_BRIDGE_INBOX_DIR"] = ""
        os.environ["KB_BRIDGE_OCR_POLL_SECONDS"] = "0.01"
        os.environ["KB_BRIDGE_OCR_TIMEOUT_SECONDS"] = "1"
        bridge_module._DEDUP = bridge_module.DedupStore()
        bridge_module._DOC_ID_BY_KEY = {}

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _write(self, name: str, content: bytes) -> Path:
        path = self.tmp_path / name
        path.write_bytes(content)
        return path

    def _event(self, **kwargs):
        if "media_urls" not in kwargs:
            kwargs["media_urls"] = [str(self._write("img_000000000001.jpg", b"\xff\xd8\xff image"))]
        if "media_types" not in kwargs:
            kwargs["media_types"] = ["image/jpeg"]
        return _Event(**kwargs)

    def _register(self):
        calls = []

        class Ctx:
            def register_hook(self, name, callback):
                calls.append((name, callback))

            def get_config(self, key, default=None):
                return default

        register(Ctx())
        return calls

    def _authorized_gateway(self):
        return type("Gateway", (), {
            "_is_user_authorized_for_source": lambda self, source: True,
        })()

    def test_image_only_detection(self) -> None:
        self.assertTrue(is_image_only_event(self._event(message_type="photo", text="")))
        self.assertFalse(is_image_only_event(self._event(message_type="photo", text="这是什么？")))
        self.assertFalse(is_image_only_event(self._event(message_type="document", text="",
                                                         media_urls=[str(self._write("d.pdf", b"%PDF"))],
                                                         media_types=["application/pdf"])))
        self.assertFalse(is_image_only_event(self._event(message_type="photo", text="", internal=True)))
        self.assertFalse(is_image_only_event(self._event(message_type="photo", text="", media_urls=[])))

    def test_ocr_success_flow_delivers_text_via_handled_reply(self) -> None:
        calls = self._register()
        handler, reply = calls[0][1], calls[1][1]
        backend = _FakeBackend(ocr_by_doc={})
        event = self._event(message_id="wx-ocr-1")
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            result = asyncio.run(handler(event, gateway=self._authorized_gateway()))
            self.assertIsNone(result)
            self.assertEqual(event.media_urls, [])
            admitted = asyncio.run(reply(platform="weixin", message_id="wx-ocr-1", text=""))
        self.assertEqual(admitted["action"], "handled")
        reply_text = admitted["reply"]
        self.assertEqual(reply_text, "识别文本")
        self.assertNotIn(PROGRESS_MESSAGE, reply_text)

    def test_adapter_path_sends_one_final_with_typing_and_no_duplicate_reply(self) -> None:
        calls = self._register()
        handler, reply = calls[0][1], calls[1][1]
        backend = _FakeBackend(ocr_by_doc={})
        adapter = _FakeAdapter()
        gateway = type("Gateway", (), {
            "_is_user_authorized_for_source": lambda self, source: True,
            "_adapter_for_source": lambda self, source: adapter,
        })()
        event = self._event(message_id="wx-ocr-adapter")
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            asyncio.run(handler(event, gateway=gateway))
            admitted = asyncio.run(reply(platform="weixin", message_id="wx-ocr-adapter", text=""))
        self.assertEqual(admitted, {"action": "handled", "reply": ""})
        self.assertEqual(adapter.sent, [("wx-ocr-1", "识别文本")])
        self.assertEqual(adapter.typing, 1)
        self.assertEqual(adapter.stopped, 1)
        # Image-only OCR registers no receipt/rewrite, so the same message cannot produce a
        # second handled reply.
        self.assertIsNone(asyncio.run(reply(
            platform="weixin", message_id="wx-ocr-adapter", text="")))

    def test_duplicate_reuses_prior_ocr_without_second_import(self) -> None:
        calls = self._register()
        handler, reply = calls[0][1], calls[1][1]
        backend = _FakeBackend(ocr_by_doc={})
        same_bytes = b"\xff\xd8\xff duplicate-image"
        first = self._event(message_id="wx-dup-1",
                            media_urls=[str(self._write("a.jpg", same_bytes))])
        second = self._event(message_id="wx-dup-2",
                             media_urls=[str(self._write("b.jpg", same_bytes))])
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            asyncio.run(handler(first, gateway=self._authorized_gateway()))
            admitted1 = asyncio.run(reply(platform="weixin", message_id="wx-dup-1", text=""))
            asyncio.run(handler(second, gateway=self._authorized_gateway()))
            admitted2 = asyncio.run(reply(platform="weixin", message_id="wx-dup-2", text=""))
        self.assertEqual(backend.import_count, 1)  # only one fresh import; second is content dedup
        self.assertIn("识别文本", admitted1["reply"])
        self.assertIn("识别文本", admitted2["reply"])

    def test_unauthorized_image_is_not_ocr_answered(self) -> None:
        calls = self._register()
        handler, reply = calls[0][1], calls[1][1]
        backend = _FakeBackend(ocr_by_doc={})
        event = self._event(message_id="wx-ocr-unauth")
        gateway = type("Gateway", (), {
            "_is_user_authorized_for_source": lambda self, source: False,
        })()
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            result = asyncio.run(handler(event, gateway=gateway))
        self.assertIsNone(result)
        self.assertTrue(event.media_urls)  # never cleared: not authorized, not ingested
        self.assertEqual(backend.requests, [])
        admitted = asyncio.run(reply(platform="weixin", message_id="wx-ocr-unauth", text=""))
        self.assertIsNone(admitted)

    def test_ingest_failure_returns_failed_copy(self) -> None:
        calls = self._register()
        handler, reply = calls[0][1], calls[1][1]

        class _FailBackend(_FakeBackend):
            def urlopen(self, request, timeout=None):
                url = request.full_url
                if urllib.parse.urlparse(url).path == "/api/integration/uploads":
                    raise urllib.error.HTTPError(
                        url, 400, "bad", {}, io.BytesIO(json.dumps(
                            {"code": 400, "msg": "文件类型不支持",
                             "data": {"error_code": "unsupported_type"}}).encode("utf-8")))
                return super().urlopen(request, timeout)

        backend = _FailBackend(ocr_by_doc={})
        event = self._event(message_id="wx-ocr-fail")
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            asyncio.run(handler(event, gateway=self._authorized_gateway()))
            admitted = asyncio.run(reply(platform="weixin", message_id="wx-ocr-fail", text=""))
        self.assertEqual(admitted["action"], "handled")
        self.assertEqual(admitted["reply"], FAILED_MESSAGE)

    def test_ingest_unreachable_returns_infrastructure_copy(self) -> None:
        calls = self._register()
        handler, reply = calls[0][1], calls[1][1]

        class _DownBackend(_FakeBackend):
            def urlopen(self, request, timeout=None):
                raise urllib.error.URLError("connection refused")

        backend = _DownBackend(ocr_by_doc={})
        event = self._event(message_id="wx-ocr-down")
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            asyncio.run(handler(event, gateway=self._authorized_gateway()))
            admitted = asyncio.run(reply(platform="weixin", message_id="wx-ocr-down", text=""))
        self.assertEqual(admitted["action"], "handled")
        self.assertEqual(admitted["reply"], INFRASTRUCTURE_MESSAGE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
