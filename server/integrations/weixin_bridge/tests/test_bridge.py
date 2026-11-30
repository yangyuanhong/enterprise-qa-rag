"""Weixin attachment bridge tests: synthetic gateway events + a mocked EnterpriseQABase backend.

Run from the server directory (no MySQL/Chroma/Ollama, no real gateway, no real WeChat):

    .\\.venv\\Scripts\\python.exe -m unittest integrations.weixin_bridge.tests.test_bridge -v
"""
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
for _p in (str(BRIDGE_DIR),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from bridge import (  # noqa: E402
    BridgeError,
    IntegrationClient,
    _multipart_upload_body,
    _sanitize_filename,
    build_status_text,
    collect_attachments,
    handle_event,
    ingest,
    is_weixin_attachment_event,
    load_settings,
    register,
)
import bridge as bridge_module  # noqa: E402


TOKEN = "bridge-test-token-very-secret-0123456789"
ENV_KEYS = (
    "KB_INTEGRATION_TOKEN", "KB_BRIDGE_ENABLED", "KB_BRIDGE_KB_ID",
    "KB_API_BASE_URL", "KB_BRIDGE_MODE", "KB_BRIDGE_INBOX_DIR",
    "KB_BRIDGE_SOURCE", "KB_BRIDGE_NOTIFY", "KB_BRIDGE_TIMEOUT_SECONDS",
    "KB_BRIDGE_MAX_ATTACHMENTS",
)


class _Platform:
    def __init__(self, value: str) -> None:
        self.value = value


class _Source:
    def __init__(self, platform: str = "weixin", chat_id: str = "wx-user-1") -> None:
        self.platform = _Platform(platform)
        self.chat_id = chat_id
        self.chat_type = "dm"


class _Event:
    def __init__(self, *, message_type: str = "photo", media_urls=None, media_types=None,
                 platform: str = "weixin", message_id: str = "wx-msg-1", text: str = "",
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


class _FakeBackend:
    """Records requests and answers /uploads + /documents/import like the Flask integration API."""

    def __init__(self, *, fail_upload: bool = False) -> None:
        self.requests = []
        self.fail_upload = fail_upload
        self._counter = 0

    def _upload_id(self) -> str:
        self._counter += 1
        return f"{self._counter:032x}"

    def urlopen(self, request, timeout=None):
        method = request.get_method() if hasattr(request, "get_method") else request.method
        url = request.full_url
        self.requests.append({
            "method": method, "url": url, "data": request.data,
            "headers": {k: v for k, v in request.header_items()},
        })
        path = urllib.parse.urlparse(url).path
        if path == "/api/integration/uploads":
            if self.fail_upload:
                raise urllib.error.HTTPError(
                    url, 400, "bad request", {},
                    io.BytesIO(json.dumps({"code": 400, "msg": "文件类型不支持",
                                           "data": {"error_code": "unsupported_type"}}).encode("utf-8")))
            return _FakeResponse({"code": 0, "msg": "ok", "data": {"upload_id": self._upload_id()}})
        if path == "/api/integration/documents/import":
            form = urllib.parse.parse_qs((request.data or b"").decode("utf-8"))
            source = (form.get("source") or [""])[0]
            source_message_id = (form.get("source_message_id") or [""])[0]
            data = {
                "doc_id": self._counter * 1000 + len(self.requests),
                "task_id": self._counter * 1000 + len(self.requests) + 1,
                "status": "queued",
                "document_status": "pending",
                "deduplicated": False,
                "idempotency_key": f"{source}:{source_message_id}" if source and source_message_id else None,
                "warnings": [] if (source and source_message_id) else [
                    "no_stable_idempotency_key: 未提供来源消息ID，重复投递可能重复入库"],
            }
            return _FakeResponse({"code": 0, "msg": "ok", "data": data})
        raise AssertionError(f"unexpected path {path}")


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["KB_INTEGRATION_TOKEN"] = TOKEN
        os.environ["KB_BRIDGE_ENABLED"] = "1"
        os.environ["KB_BRIDGE_KB_ID"] = "1"
        os.environ["KB_BRIDGE_MODE"] = "upload"
        os.environ["KB_BRIDGE_INBOX_DIR"] = ""
        bridge_module._DEDUP = bridge_module.DedupStore()
        bridge_module._DOC_ID_BY_KEY = {}

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _write(self, name: str, content: bytes = b"hello") -> Path:
        path = self.tmp_path / name
        path.write_bytes(content)
        return path

    def _event(self, **kwargs):
        # Branch on presence (not dict.setdefault) so the default file is only written when needed.
        if "media_urls" not in kwargs:
            kwargs["media_urls"] = [str(self._write("img_000000000001.jpg", b"\xff\xd8\xff image"))]
        if "media_types" not in kwargs:
            kwargs["media_types"] = ["image/jpeg"]
        return _Event(**kwargs)


# ---- settings / opt-in ---------------------------------------------------


class SettingsTests(BridgeTests):
    def test_disabled_by_default(self) -> None:
        os.environ["KB_BRIDGE_ENABLED"] = "0"
        settings = load_settings()
        self.assertFalse(settings.enabled)
        self.assertFalse(settings.configured)

    def test_requires_token_and_kb_id(self) -> None:
        os.environ["KB_INTEGRATION_TOKEN"] = ""
        settings = load_settings()
        self.assertFalse(settings.configured)
        os.environ["KB_INTEGRATION_TOKEN"] = TOKEN
        os.environ["KB_BRIDGE_KB_ID"] = "0"
        settings = load_settings()
        self.assertFalse(settings.configured)

    def test_enabled_when_all_present(self) -> None:
        settings = load_settings()
        self.assertTrue(settings.configured)
        self.assertEqual(settings.kb_id, 1)
        self.assertEqual(settings.token, TOKEN)
        self.assertEqual(settings.mode, "upload")

    def test_invalid_mode_falls_back_to_upload(self) -> None:
        os.environ["KB_BRIDGE_MODE"] = "bogus"
        self.assertEqual(load_settings().mode, "upload")


# ---- trusted-event gate --------------------------------------------------


class GateTests(BridgeTests):
    def test_accepts_weixin_photo(self) -> None:
        self.assertTrue(is_weixin_attachment_event(self._event(message_type="photo")))

    def test_accepts_weixin_document(self) -> None:
        event = self._event(message_type="document",
                            media_urls=[str(self._write("doc_000000000001_report.pdf", b"%PDF"))],
                            media_types=["application/pdf"])
        self.assertTrue(is_weixin_attachment_event(event))

    def test_rejects_non_weixin(self) -> None:
        self.assertFalse(is_weixin_attachment_event(self._event(platform="telegram")))

    def test_rejects_text_event(self) -> None:
        self.assertFalse(is_weixin_attachment_event(self._event(message_type="text", media_urls=[])))

    def test_rejects_video(self) -> None:
        self.assertFalse(is_weixin_attachment_event(self._event(message_type="video")))

    def test_rejects_internal(self) -> None:
        self.assertFalse(is_weixin_attachment_event(self._event(internal=True)))

    def test_rejects_no_media(self) -> None:
        self.assertFalse(is_weixin_attachment_event(self._event(media_urls=[])))


# ---- attachment normalization -------------------------------------------


class CollectTests(BridgeTests):
    def test_skips_unsupported_extension(self) -> None:
        event = self._event(message_type="document",
                            media_urls=[str(self._write("doc_000000000001_sheet.xlsx", b"zip-bytes"))],
                            media_types=["application/octet-stream"])
        self.assertEqual(collect_attachments(event, load_settings()), [])

    def test_skips_missing_file(self) -> None:
        event = self._event(media_urls=[str(self.tmp_path / "missing.jpg")])
        self.assertEqual(collect_attachments(event, load_settings()), [])

    def test_skips_duplicate_content_within_event(self) -> None:
        a = self._write("img_000000000001.jpg", b"same-bytes")
        b = self._write("img_000000000002.jpg", b"same-bytes")
        event = self._event(media_urls=[str(a), str(b)], media_types=["image/jpeg", "image/jpeg"])
        attachments = collect_attachments(event, load_settings())
        self.assertEqual(len(attachments), 1)

    def test_distinct_index_per_attachment(self) -> None:
        a = self._write("img_000000000001.jpg", b"a")
        b = self._write("img_000000000002.jpg", b"b")
        event = self._event(media_urls=[str(a), str(b)], media_types=["image/jpeg", "image/jpeg"])
        attachments = collect_attachments(event, load_settings())
        self.assertEqual([att.index for att in attachments], [1, 2])


class FilenameTests(BridgeTests):
    def test_chinese_cache_name_keeps_readable_stem(self) -> None:
        self.assertEqual(
            _sanitize_filename("doc_136f11dca466_杨元鸿-个人简历.pdf"),
            "杨元鸿-个人简历.pdf")
        self.assertEqual(_sanitize_filename("个人简历.pdf"), "个人简历.pdf")

    def test_path_parts_are_dropped_and_invalid_chars_replaced(self) -> None:
        self.assertEqual(_sanitize_filename(r"..\dir\简<历>?.pdf"), "简_历__.pdf")
        self.assertEqual(_sanitize_filename("../个人简历.pdf"), "个人简历.pdf")

    def test_empty_and_dot_only_names_fall_back(self) -> None:
        for raw in ("", "...", " . "):
            self.assertEqual(_sanitize_filename(raw), "attachment")

    def test_long_name_is_bounded_and_keeps_extension(self) -> None:
        name = _sanitize_filename("简" * 400 + ".pdf")
        self.assertLessEqual(len(name), 120)
        self.assertTrue(name.endswith(".pdf"))
        self.assertTrue(name.startswith("简"))

    def test_collect_keeps_chinese_pdf_filename(self) -> None:
        path = self._write("doc_000000000001_杨元鸿-个人简历.pdf",
                           b"%PDF-1.4 synthetic")
        event = self._event(message_type="document", media_urls=[str(path)],
                            media_types=["application/pdf"])
        attachments = collect_attachments(event, load_settings())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].filename, "杨元鸿-个人简历.pdf")

    def test_upload_body_carries_rfc5987_utf8_filename(self) -> None:
        body = _multipart_upload_body(
            "杨元鸿-个人简历.pdf", b"%PDF-1.4 synthetic", "----test")
        text = body.decode("utf-8")
        self.assertIn('filename="???-????.pdf"', text)
        self.assertIn("filename*=UTF-8''%E6%9D%A8%E5%85%83%E9%B8%BF", text)


# ---- ingest (upload mode) -----------------------------------------------


class IngestUploadTests(BridgeTests):
    def test_imports_two_attachments_with_distinct_keys(self) -> None:
        a = self._write("img_000000000001.jpg", b"\xff\xd8\xff a")
        b = self._write("img_000000000002.jpg", b"\xff\xd8\xff b")
        event = self._event(media_urls=[str(a), str(b)], media_types=["image/jpeg", "image/jpeg"],
                            message_id="wx-msg-42")
        backend = _FakeBackend()
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            rows = ingest(event, load_settings())

        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["status"] == "queued" for r in rows))
        imports = [r for r in backend.requests if r["url"].endswith("/documents/import")]
        self.assertEqual(len(imports), 2)
        forms = [urllib.parse.parse_qs(r["data"].decode("utf-8")) for r in imports]
        keys = sorted((f["source"][0], f["source_message_id"][0]) for f in forms)
        self.assertEqual(keys, [("hermes-weixin", "wx-msg-42:1"), ("hermes-weixin", "wx-msg-42:2")])
        # token goes in the Authorization header (correct), never in the body/status
        self.assertNotIn(TOKEN, [r["data"].decode("utf-8", "replace") for r in imports][0])

    def test_dedup_second_run_does_not_reupload(self) -> None:
        event = self._event(message_id="wx-msg-7")
        backend = _FakeBackend()
        settings = load_settings()
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            first = ingest(event, settings)
            uploads_after_first = len([r for r in backend.requests if r["url"].endswith("/uploads")])
            second = ingest(event, settings)
        self.assertEqual(first[0]["status"], "queued")
        self.assertEqual(second[0]["status"], "deduplicated")
        self.assertEqual(len([r for r in backend.requests if r["url"].endswith("/uploads")]),
                         uploads_after_first)

    def test_error_carries_server_code(self) -> None:
        event = self._event(message_id="wx-msg-8")
        backend = _FakeBackend(fail_upload=True)
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            rows = ingest(event, load_settings())
        self.assertEqual(rows[0]["status"], "error")
        self.assertEqual(rows[0]["code"], "unsupported_type")


# ---- ingest (inbox mode) ------------------------------------------------


class IngestInboxTests(BridgeTests):
    def test_copies_to_inbox_and_imports_by_inbox_file(self) -> None:
        inbox = self.tmp_path / "inbox"
        inbox.mkdir()
        os.environ["KB_BRIDGE_MODE"] = "inbox"
        os.environ["KB_BRIDGE_INBOX_DIR"] = str(inbox)
        event = self._event(message_id="wx-msg-9")
        backend = _FakeBackend()
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            rows = ingest(event, load_settings())
        self.assertEqual(rows[0]["status"], "queued")
        self.assertEqual(len(list(inbox.iterdir())), 1)
        import_req = [r for r in backend.requests if r["url"].endswith("/documents/import")][0]
        form = urllib.parse.parse_qs(import_req["data"].decode("utf-8"))
        self.assertTrue(form["inbox_file"][0])
        self.assertEqual(form["source_message_id"][0], "wx-msg-9:1")


# ---- no stable message id -----------------------------------------------


class NoMessageIdTests(BridgeTests):
    def test_imports_without_key_and_reports_warning(self) -> None:
        event = self._event(message_id="")
        backend = _FakeBackend()
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            rows = ingest(event, load_settings())
        self.assertEqual(rows[0]["status"], "queued")
        self.assertTrue(any("no_stable_idempotency_key" in w for w in rows[0].get("warnings", [])))
        import_req = [r for r in backend.requests if r["url"].endswith("/documents/import")][0]
        form = urllib.parse.parse_qs(import_req["data"].decode("utf-8"))
        self.assertNotIn("source", form)
        self.assertNotIn("source_message_id", form)


# ---- status text / secrecy ----------------------------------------------


class StatusTests(BridgeTests):
    def test_status_text_is_secret_free(self) -> None:
        rows = [{"status": "queued", "file_name": "report.pdf", "doc_id": 5, "task_id": 6, "phase": "queued"},
                {"status": "error", "file_name": "img.jpg", "code": "unsupported_type"}]
        text = build_status_text(rows)
        self.assertNotIn("report.pdf", text)
        self.assertIn("document_status", text)
        self.assertIn("knowledge_search", text)
        self.assertIn("文档 #5", text)
        self.assertNotIn(TOKEN, text)

    def test_client_never_returns_token_in_error(self) -> None:
        settings = load_settings()
        client = IntegrationClient(settings)
        backend = _FakeBackend(fail_upload=True)
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            with self.assertRaises(BridgeError) as ctx:
                client.upload("x.jpg", b"x")
        self.assertNotIn(TOKEN, ctx.exception.message)


# ---- handler / registration ---------------------------------------------


class HandlerTests(BridgeTests):
    def test_handle_event_returns_rewrite_text(self) -> None:
        backend = _FakeBackend()
        event = self._event(message_id="wx-msg-11")
        settings = load_settings()
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            status = handle_event(event, settings)
        self.assertIsNotNone(status)
        self.assertIn("[知识库导入]", status)
        self.assertIn("文档 #", status)
        self.assertNotIn(TOKEN, status)

    def test_handle_event_noop_when_disabled(self) -> None:
        os.environ["KB_BRIDGE_ENABLED"] = "0"
        self.assertIsNone(handle_event(self._event(), load_settings()))

    def test_register_subscribes_hook(self) -> None:
        calls = []

        class Ctx:
            def register_hook(self, name, callback):
                calls.append((name, callback))

        register(Ctx())
        hook_names = [name for name, _callback in calls]
        self.assertEqual(hook_names[:2], ["pre_gateway_dispatch", "post_gateway_admission"])
        self.assertEqual(set(hook_names), {
            "pre_gateway_dispatch", "post_gateway_admission", "pre_llm_call", "post_llm_call",
            "pre_tool_call", "transform_tool_result", "transform_llm_output"})

    def test_async_handler_returns_rewrite_action(self) -> None:
        calls = []

        class Ctx:
            def register_hook(self, name, callback):
                calls.append((name, callback))

            def get_config(self, key, default=None):
                return default

        register(Ctx())
        handler = calls[0][1]
        backend = _FakeBackend()
        # A document-only message keeps the fixed Chinese receipt (not the OCR response).
        event = self._event(
            message_type="document",
            media_urls=[str(self._write("doc_000000000001_report.pdf", b"%PDF"))],
            media_types=["application/pdf"], message_id="wx-msg-12")
        with patch.object(urllib.request, "urlopen", side_effect=backend.urlopen):
            self.assertIsNone(asyncio.run(handler(event)))
            self.assertTrue(event.media_urls)
            gateway = type("Gateway", (), {"_is_user_authorized_for_source": lambda self, source: True})()
            result = asyncio.run(handler(event, gateway=gateway))
        self.assertEqual(event.media_urls, [])
        self.assertEqual(event.media_types, [])
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("[知识库导入]", result["text"])
        receipt = calls[1][1]
        self.assertIsNone(asyncio.run(receipt(platform="weixin", message_id="other", text=result["text"])))
        reply = asyncio.run(receipt(platform="weixin", message_id=event.message_id, text=result["text"]))
        self.assertEqual(reply["action"], "handled")
        self.assertIn("已提交入库", reply["reply"])
        self.assertNotIn("document_status", reply["reply"])
        self.assertIsNone(asyncio.run(receipt(platform="weixin", message_id=event.message_id, text=result["text"])))


if __name__ == "__main__":
    unittest.main(verbosity=2)
