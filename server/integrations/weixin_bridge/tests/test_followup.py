"""Offline tests for same-chat document follow-up grounding and the tool-schema reply guard.

Everything here is synthetic: a fictional resume sentence, a fake integration backend that
records requests, and in-memory/temp-file state. No MySQL, Chroma, Ollama, Hermes gateway,
WeChat account or real upload is touched.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[3]
BRIDGE_DIR = SERVER_DIR / "integrations" / "weixin_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import bridge as bridge_module  # noqa: E402
from bridge import (  # noqa: E402
    RESOURCE_PROCESSING_MESSAGE,
    IntegrationClient,
    load_settings,
    register,
)
from followup import (  # noqa: E402
    DOC_AMBIGUOUS_MESSAGE,
    DOC_FAILED_MESSAGE,
    DOC_GONE_MESSAGE,
    DOC_NO_MATCH_MESSAGE,
    DOC_NO_RECENT_MESSAGE,
    DOC_UNREADABLE_MESSAGE,
    MAX_EXCERPTS,
    MAX_GROUNDING_CHARS,
    RecentDocumentStore,
    build_grounding_text,
    classify_document_intent,
    classify_document_intent_with_model,
    document_follow_up,
    exact_upload_identity,
    intent_from_payload,
    is_broad_summary,
    resolve_follow_up,
)
from reply_guard import (  # noqa: E402
    SAFE_FALLBACK,
    looks_like_tool_schema_dump,
    on_transform_llm_output,
    sanitize_reply,
)

TOKEN = "followup-test-token-0123456789abcdef"
KB_ID = 9
DOC_ID = 5001
SYNTHETIC_RESUME = "示例候选人林小舟：本科学历，五年后端开发经验，熟悉 Python 与 SQL。"
OTHER_CHAT_SECRET = "另一个聊天的私密内容，不得出现在本聊天。"
EXACT_FOLLOW_UP = "刚刚上传的内容有啥，简要说明"

ENV_KEYS = (
    "KB_INTEGRATION_TOKEN", "KB_BRIDGE_ENABLED", "KB_BRIDGE_KB_ID",
    "KB_API_BASE_URL", "KB_BRIDGE_MODE", "KB_BRIDGE_NOTIFY",
    "KB_BRIDGE_STATE_DIR", "KB_BRIDGE_RESOURCE_ADMISSION",
    "KB_BRIDGE_RESOURCE_QUEUE_LIMIT", "KB_BRIDGE_RESOURCE_QUEUE_TIMEOUT_SECONDS",
    "KB_BRIDGE_RESOURCE_POLL_SECONDS",
)


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


def _document(doc_id: int = DOC_ID, kb_id: int = KB_ID, name: str = "示例简历.pdf",
              file_type: str = "pdf", status: int = 1, progress: str = "") -> dict:
    return {
        "id": doc_id, "kb_id": kb_id, "file_name": name, "file_type": file_type,
        "status": status, "progress": progress, "chunk_count": 3, "file_size": 2048,
    }


def _hit(content: str = SYNTHETIC_RESUME, doc_id: int = DOC_ID) -> dict:
    return {
        "chunk_id": f"{doc_id}:v1:c0", "doc_id": doc_id, "file_name": "示例简历.pdf",
        "section": "工作经历", "content": content, "version": 1, "score": 0.9,
        "score_type": "rerank", "page": 1,
    }


def _excerpt(content: str = SYNTHETIC_RESUME, doc_id: int = DOC_ID,
             seq: int = 0) -> dict:
    return {
        "chunk_id": f"{doc_id}:v1:c{seq}", "doc_id": doc_id,
        "section": "工作经历", "content": content, "seq": seq, "page": 1,
    }


def _intent_dict(intent) -> dict:
    return {field: getattr(intent, field) for field in
            ("identity", "status", "overview", "content", "ambiguous")}


def _intent(**flags) -> dict:
    values = {"identity": False, "status": False, "overview": False,
              "content": False, "ambiguous": False}
    values.update(flags)
    return values


class _Backend:
    """Mock integration API: resources/status, intent, one document and a scoped search."""

    def __init__(self, *, status: str = "indexed", progress: str = "",
                 results: list[dict] | None = None,
                 excerpts: list[dict] | None = None,
                 document_error: tuple[int, str] | None = None,
                 search_error: Exception | None = None,
                 excerpt_error: Exception | None = None,
                 active_doc: int | None = None,
                 active_progress: str = "解析文档",
                 intent: dict | str | None = None,
                 intent_error: Exception | None = None) -> None:
        self.status = status
        self.progress = progress
        self.results = results if results is not None else [_hit()]
        self.excerpts = excerpts if excerpts is not None else []
        self.document_error = document_error
        self.search_error = search_error
        self.excerpt_error = excerpt_error
        self.active_doc = active_doc
        self.active_progress = active_progress
        self.intent = intent
        self.intent_error = intent_error
        self.requests: list[dict] = []

    def urlopen(self, request, timeout=None):
        path = urllib.parse.urlparse(request.full_url).path
        self.requests.append({"path": path, "data": request.data})
        if path == "/api/integration/document-intent":
            if self.intent_error is not None:
                raise self.intent_error
            if self.intent == "unavailable":
                return _FakeResponse({"code": 0, "msg": "ok", "data": {
                    "status": "unavailable", "source": "none", "intent": None}})
            if self.intent == "invalid":
                return _FakeResponse({"code": 0, "msg": "ok", "data": {
                    "status": "invalid", "source": "none", "intent": None}})
            if isinstance(self.intent, dict):
                intent = self.intent
            else:
                # Default mock model: agree with the deterministic rules so existing
                # route tests keep their prior routing while still exercising the seam.
                body = json.loads((request.data or b"{}").decode("utf-8"))
                intent = _intent_dict(classify_document_intent(body.get("text") or ""))
            return _FakeResponse({"code": 0, "msg": "ok", "data": {
                "status": "ok", "source": "model", "intent": intent}})
        if path == "/api/integration/resources/status":
            indexing = []
            lease = None
            if self.active_doc is not None:
                indexing = [{
                    "doc_id": self.active_doc, "task_id": 1, "status": "running",
                    "file_type": "pdf", "progress": self.active_progress,
                }]
                lease = {"kind": "index", "doc_id": self.active_doc}
            return _FakeResponse({"code": 0, "msg": "ok", "data": {
                "indexing": indexing,
                "scheduler": {"busy": bool(indexing), "lease": lease},
            }})
        if path.endswith("/excerpts"):
            if self.excerpt_error is not None:
                raise self.excerpt_error
            return _FakeResponse({"code": 0, "msg": "ok", "data": {
                "doc_id": DOC_ID, "kb_id": KB_ID, "file_name": "示例简历.pdf",
                "excerpts": self.excerpts, "truncated": False,
            }})
        if path.startswith("/api/integration/documents/"):
            last = path.rsplit("/", 1)[-1]
            if last.isdigit():
                if self.document_error is not None:
                    status_code, code = self.document_error
                    raise urllib.error.HTTPError(
                        request.full_url, status_code, "error", {},
                        io.BytesIO(json.dumps({
                            "code": status_code, "msg": "error",
                            "data": {"error_code": code}}).encode("utf-8")))
                return _FakeResponse({"code": 0, "msg": "ok", "data": {
                    "document": _document(status=1 if self.status == "indexed" else 0,
                                          progress=self.progress),
                    "task": None,
                    "status_name": self.status,
                }})
        if path == "/api/integration/search":
            if self.search_error is not None:
                raise self.search_error
            return _FakeResponse({"code": 0, "msg": "ok", "data": {
                "results": self.results}})
        raise AssertionError(f"unexpected path {path}")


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
                 chat_id: str = "wx-chat") -> None:
        self.text = text
        self.message_id = message_id
        self.message_type = "text"
        self.source = _Source(chat_id)
        self.internal = False
        self.media_urls = []
        self.media_types = []


class _Ctx:
    def __init__(self) -> None:
        self.hooks: dict[str, list] = {}

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)

    def get_config(self, key, default=None):
        return default


class _Gateway:
    def _is_user_authorized_for_source(self, source) -> bool:
        return True


def _env_secret(name: str, default: str = "") -> str:
    """Deterministic secret lookup for the bridge settings (no Hermes scope in tests)."""
    return (os.environ.get(name) or default or "").strip()


class _BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        self._saved_store = bridge_module._RECENT_DOCS
        self._secret_patch = patch.object(
            bridge_module, "_read_secret", side_effect=_env_secret)
        self._secret_patch.start()
        os.environ["KB_INTEGRATION_TOKEN"] = TOKEN
        os.environ["KB_BRIDGE_ENABLED"] = "1"
        os.environ["KB_BRIDGE_KB_ID"] = str(KB_ID)
        os.environ["KB_API_BASE_URL"] = "http://127.0.0.1:5000"
        os.environ["KB_BRIDGE_MODE"] = "upload"
        os.environ["KB_BRIDGE_NOTIFY"] = "1"
        os.environ["KB_BRIDGE_STATE_DIR"] = str(self.tmp_path)
        os.environ["KB_BRIDGE_RESOURCE_ADMISSION"] = "1"
        os.environ["KB_BRIDGE_RESOURCE_QUEUE_LIMIT"] = "4"
        os.environ["KB_BRIDGE_RESOURCE_QUEUE_TIMEOUT_SECONDS"] = "0.5"
        os.environ["KB_BRIDGE_RESOURCE_POLL_SECONDS"] = "0.01"
        self.store = RecentDocumentStore(path=self.tmp_path / "state.json")
        bridge_module._RECENT_DOCS = self.store

    def tearDown(self) -> None:
        self._secret_patch.stop()
        bridge_module._RECENT_DOCS = self._saved_store
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _client(self, backend: _Backend) -> IntegrationClient:
        return IntegrationClient(load_settings(None))

    def _patched(self, backend: _Backend):
        return patch.object(urllib.request, "urlopen", side_effect=backend.urlopen)


class FollowUpResolveTests(_BaseCase):
    def test_ambiguous_follow_up_is_grounded_in_latest_pdf(self) -> None:
        backend = _Backend()
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "这份简历的亮点是什么？",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "rewrite")
        text = result["text"]
        self.assertIn("示例简历.pdf", text)
        self.assertIn(f"#{DOC_ID}", text)
        self.assertIn(SYNTHETIC_RESUME, text)
        self.assertIn("不要输出工具名", text)
        self.assertLessEqual(len(text), MAX_GROUNDING_CHARS)
        search = next(item for item in backend.requests
                      if item["path"] == "/api/integration/search")
        body = json.loads((search["data"] or b"{}").decode("utf-8"))
        self.assertEqual(body["kb_id"], KB_ID)
        self.assertEqual(body["doc_ids"], [DOC_ID])

    def test_identity_question_uses_same_chat_metadata_without_search(self) -> None:
        backend = _Backend()
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a",
                "刚刚上传的文件你没法知道吗", expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertIn("示例简历.pdf", result["text"])
        self.assertIn("最近上传", result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertNotIn("/api/integration/search", paths)
        self.assertNotIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)

    def test_identity_which_file_question_never_searches(self) -> None:
        backend = _Backend()
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a",
                "我刚发了哪个文件", expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertIn("示例简历.pdf", result["text"])
        self.assertEqual(
            [item["path"] for item in backend.requests],
            [f"/api/integration/documents/{DOC_ID}"])

    def test_filename_identity_question_does_not_trigger_content_search(self) -> None:
        backend = _Backend()
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a",
                "我刚上传的文件名是什么", expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertIn("示例简历.pdf", result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertNotIn("/api/integration/search", paths)
        self.assertNotIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)

    def test_timing_status_question_does_not_trigger_content_search(self) -> None:
        backend = _Backend()
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a",
                "刚才上传的文件什么时候好？", expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertIn("示例简历.pdf", result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertNotIn("/api/integration/search", paths)

    def test_status_question_uses_same_chat_metadata_without_search(self) -> None:
        backend = _Backend()
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a",
                "上传成功了吗", expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertIn("示例简历.pdf", result["text"])
        self.assertIn("上传成功", result["text"])
        self.assertIn("入库", result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertNotIn("/api/integration/search", paths)
        self.assertNotIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)

    def test_combined_status_and_content_answers_both(self) -> None:
        backend = _Backend(results=[_hit()])
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a",
                "我刚才发的文件上传成功了吗？里面写了什么", expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("示例简历.pdf", result["text"])
        self.assertIn("上传成功", result["text"])
        self.assertIn(SYNTHETIC_RESUME, result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertIn("/api/integration/search", paths)

    def test_ambiguous_document_reference_is_clarified_without_backend_read(self) -> None:
        backend = _Backend()
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a",
                "刚才那个文件呢", expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], DOC_AMBIGUOUS_MESSAGE)
        self.assertEqual(backend.requests, [])

    def test_status_without_a_recent_mapping_is_local_and_does_not_search(self) -> None:
        backend = _Backend()
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a",
                "上传成功了吗", expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], DOC_NO_RECENT_MESSAGE)
        self.assertEqual(backend.requests, [])

    def test_broad_summary_uses_same_document_excerpts_when_search_is_empty(self) -> None:
        backend = _Backend(results=[], excerpts=[_excerpt()])
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="杨元鸿-个人简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "总结一下这份简历",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "rewrite")
        self.assertIn(SYNTHETIC_RESUME, result["text"])
        self.assertIn("示例简历.pdf", result["text"])
        self.assertIn("不要输出工具名", result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertIn("/api/integration/search", paths)
        self.assertIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)

    def test_narrow_question_keeps_no_match_and_never_reads_excerpts(self) -> None:
        backend = _Backend(results=[], excerpts=[_excerpt()])
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a",
                "这份简历里有没有 Kubernetes 经验？", expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], DOC_NO_MATCH_MESSAGE.format(
            name="示例简历.pdf"))
        paths = [item["path"] for item in backend.requests]
        self.assertIn("/api/integration/search", paths)
        self.assertNotIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)

    def test_excerpts_from_another_document_are_never_used(self) -> None:
        backend = _Backend(results=[], excerpts=[
            _excerpt(OTHER_CHAT_SECRET, doc_id=DOC_ID + 1),
            _excerpt(SYNTHETIC_RESUME, doc_id=DOC_ID, seq=2),
        ])
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "这份简历怎么样？",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "rewrite")
        self.assertIn(SYNTHETIC_RESUME, result["text"])
        self.assertNotIn(OTHER_CHAT_SECRET, result["text"])

    def test_broad_summary_excerpt_failure_is_truthful(self) -> None:
        backend = _Backend(results=[], excerpt_error=urllib.error.URLError("down"))
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "总结一下这份简历",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], DOC_UNREADABLE_MESSAGE)

    def test_unrelated_question_is_not_grounded(self) -> None:
        backend = _Backend()
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "今天天气怎么样？",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], None)
        self.assertEqual(backend.requests, [])

    def test_other_chat_follow_up_never_uses_this_document(self) -> None:
        backend = _Backend(results=[_hit(content=OTHER_CHAT_SECRET)])
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-b", "这份简历怎么样？",
                expected_kb_id=KB_ID)
        # A deictic current-document follow-up has no same-chat mapping here, so it
        # must not fall back to another chat's document or a whole-KB search.
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], DOC_NO_RECENT_MESSAGE)
        self.assertEqual(backend.requests, [])

    def test_processing_document_gets_truthful_copy_without_search(self) -> None:
        backend = _Backend(status="processing", progress="解析文档 2/3")
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "这份简历怎么样？",
                expected_kb_id=KB_ID,
                processing_template=RESOURCE_PROCESSING_MESSAGE)
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], RESOURCE_PROCESSING_MESSAGE.format(
            progress="解析文档 2/3"))
        self.assertNotIn("/api/integration/search", [r["path"] for r in backend.requests])

    def test_failed_document_never_invents_an_answer(self) -> None:
        backend = _Backend(status="failed")
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "这份简历写了什么？",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], DOC_FAILED_MESSAGE)

    def test_unreachable_search_returns_unreadable_copy(self) -> None:
        backend = _Backend(search_error=urllib.error.URLError("down"))
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "这份简历怎么样？",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], DOC_UNREADABLE_MESSAGE)

    def test_out_of_scope_document_is_forgotten_without_leaking(self) -> None:
        backend = _Backend(document_error=(403, "scope_denied"))
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "这份简历怎么样？",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], DOC_GONE_MESSAGE)
        self.assertIsNone(self.store.meta("wx-a"))

    def test_other_knowledge_base_is_not_grounded(self) -> None:
        backend = _Backend()
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "这份简历怎么样？",
                expected_kb_id=KB_ID + 1)
        self.assertEqual(result["action"], "handled")
        self.assertIsNone(self.store.meta("wx-a"))

    def test_no_matching_excerpt_is_truthful_and_names_this_document(self) -> None:
        backend = _Backend(results=[_hit(content="", doc_id=DOC_ID),
                                    _hit(content="别的文档内容", doc_id=DOC_ID + 1)])
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "这份简历怎么样？",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertEqual(result["text"], DOC_NO_MATCH_MESSAGE.format(name="示例简历.pdf"))

    def test_hits_from_another_doc_are_filtered_out(self) -> None:
        backend = _Backend(results=[_hit(content=OTHER_CHAT_SECRET, doc_id=DOC_ID + 1)])
        self.store.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        with self._patched(backend):
            result = resolve_follow_up(
                self._client(backend), self.store, "wx-a", "这份简历怎么样？",
                expected_kb_id=KB_ID)
        self.assertEqual(result["action"], "handled")
        self.assertNotIn(OTHER_CHAT_SECRET, result["text"])


class GroundingTextTests(unittest.TestCase):
    def test_grounding_text_is_bounded_and_keeps_the_question(self) -> None:
        hits = [_hit(content="很长的原文" * 2000) for _ in range(10)]
        text = build_grounding_text(_document(), hits, "这份简历怎么样？")
        self.assertLessEqual(len(text), MAX_GROUNDING_CHARS)
        self.assertLessEqual(text.count("〔片段"), MAX_EXCERPTS)
        self.assertIn("【用户问题】这份简历怎么样？", text)

    def test_oversized_page_label_cannot_break_the_bound(self) -> None:
        hit = _hit(content=SYNTHETIC_RESUME)
        hit["page"] = "页" * 10000
        text = build_grounding_text(_document(), [hit], "这份简历怎么样？")
        self.assertLessEqual(len(text), MAX_GROUNDING_CHARS)
        self.assertIn(SYNTHETIC_RESUME, text)

    def test_excerpt_labels_are_sequential_after_empty_hits(self) -> None:
        hits = [_hit(content=""), _hit(content=SYNTHETIC_RESUME)]
        text = build_grounding_text(_document(), hits, "这份简历怎么样？")
        self.assertIn("〔片段1", text)
        self.assertNotIn("〔片段2", text)

    def test_empty_hits_build_nothing(self) -> None:
        self.assertEqual(build_grounding_text(_document(), [], "问"), "")

    def test_follow_up_detection(self) -> None:
        self.assertTrue(document_follow_up("这份简历怎么样？"))
        self.assertTrue(document_follow_up("刚才上传的 PDF 里写了什么"))
        self.assertTrue(document_follow_up(EXACT_FOLLOW_UP))
        self.assertTrue(document_follow_up("简历里有什么项目经验？"))
        self.assertTrue(document_follow_up("这个怎么样？"))
        self.assertFalse(document_follow_up("今天天气怎么样？"))
        self.assertFalse(document_follow_up("这个文档怎么删除？"))
        self.assertFalse(document_follow_up("知识库的文档怎么删除？"))
        self.assertFalse(document_follow_up("这份礼物怎么样？"))
        self.assertFalse(document_follow_up("今天中午吃什么？"))
        self.assertFalse(document_follow_up(""))
        self.assertTrue(is_broad_summary("总结一下这份简历"))
        self.assertTrue(is_broad_summary("这份简历怎么样？"))
        self.assertTrue(is_broad_summary("这份简历有哪些亮点"))
        self.assertTrue(is_broad_summary("帮我概括这份简历的主要内容"))
        self.assertTrue(is_broad_summary("帮我看看这份简历"))
        self.assertTrue(is_broad_summary("这份简历如何"))
        self.assertTrue(is_broad_summary(EXACT_FOLLOW_UP))
        self.assertFalse(is_broad_summary("今天天气怎么样，简要说明"))
        self.assertFalse(is_broad_summary("这份简历里有没有 Kubernetes 经验？"))
        self.assertFalse(is_broad_summary("这份简历是哪一年毕业的？"))
        self.assertFalse(is_broad_summary("这份简历工作几年了？"))
        self.assertFalse(is_broad_summary("这份简历如何体现项目管理能力？"))
        self.assertFalse(is_broad_summary("这份简历里提到的项目用了什么技术？"))
        self.assertFalse(is_broad_summary("今天天气怎么样？"))

    def test_document_intent_separates_identity_status_and_content(self) -> None:
        for text in ("刚刚上传的文件你没法知道吗", "我刚发了哪个文件"):
            intent = classify_document_intent(text)
            self.assertTrue(intent.identity, text)
            self.assertTrue(intent.needs_status, text)
            self.assertFalse(intent.needs_content, text)
            self.assertFalse(intent.ambiguous, text)
        for text in ("上传成功了吗", "刚才上传的文件处理好了吗", "入库了吗"):
            intent = classify_document_intent(text)
            self.assertTrue(intent.status, text)
            self.assertTrue(intent.needs_status, text)
            self.assertFalse(intent.needs_content, text)
        for text in ("总结一下这份简历", "刚刚上传的内容有啥，简要说明"):
            intent = classify_document_intent(text)
            self.assertTrue(intent.overview, text)
            self.assertFalse(intent.identity, text)
        for text in ("这份简历里有没有 Kubernetes 经验？", "简历里有哪些项目经历"):
            intent = classify_document_intent(text)
            self.assertTrue(intent.content, text)
            self.assertFalse(intent.overview, text)
        filename = classify_document_intent("我刚上传的文件名是什么？")
        self.assertTrue(filename.identity)
        self.assertFalse(filename.needs_content)
        timing = classify_document_intent("刚才上传的文件什么时候好？")
        self.assertTrue(timing.status)
        self.assertFalse(timing.needs_content)
        progress = classify_document_intent("这个文件上传进度怎么样？")
        self.assertTrue(progress.status)
        self.assertFalse(progress.needs_content)
        project_content = classify_document_intent(
            "我刚上传的文件里有哪些项目你知道吗")
        self.assertTrue(project_content.content)
        self.assertFalse(project_content.identity)
        mixed_status_content = classify_document_intent(
            "这份文档解析了哪些内容，完成了吗？")
        self.assertTrue(mixed_status_content.status)
        self.assertTrue(mixed_status_content.needs_content)
        combined = classify_document_intent("我刚发的文件上传成功了吗？里面写了什么")
        self.assertTrue(combined.status)
        self.assertTrue(combined.needs_content)
        self.assertTrue(classify_document_intent("刚才那个文件呢").ambiguous)
        self.assertTrue(classify_document_intent("这个文档好了吗").status)
        self.assertTrue(classify_document_intent("文件处理好了吗").status)
        self.assertFalse(classify_document_intent("项目进度怎么样？").document_related)
        self.assertFalse(classify_document_intent("饭好了吗？").document_related)
        self.assertFalse(classify_document_intent("这个文档怎么删除？").document_related)
        self.assertFalse(classify_document_intent("今天天气怎么样？").document_related)


class RecentDocumentStoreTests(unittest.TestCase):
    def test_named_profile_uses_shared_root_and_override_has_priority(self):
        import followup
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "profiles" / "synthetic-online"
            expected = root / "plugin-data" / followup.PLUGIN_NAME / followup.STATE_FILE_NAME
            for constants in (
                SimpleNamespace(get_hermes_home=lambda: home,
                                get_default_hermes_root=lambda *, home: root),
                SimpleNamespace(get_hermes_home=lambda: home),
            ):
                with (patch.dict(os.environ, {"KB_BRIDGE_STATE_DIR": ""}),
                      patch.dict(sys.modules, {"hermes_constants": constants})):
                    self.assertEqual(followup._default_state_path(), expected)
                    store = RecentDocumentStore()
                    store.remember("synthetic-chat", DOC_ID, kb_id=KB_ID)
                    self.assertTrue(expected.is_file())
                with (patch.dict(os.environ, {"KB_BRIDGE_STATE_DIR": str(root / "override")}),
                      patch.dict(sys.modules, {"hermes_constants": constants})):
                    self.assertEqual(followup._default_state_path(),
                                     root / "override" / followup.STATE_FILE_NAME)

    def test_default_ttl_retains_50_hour_entry_and_prunes_31_day_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            chats = {name: {"doc_id": DOC_ID, "kb_id": KB_ID, "file_name": "合成.pdf",
                            "updated_at": time.time() - age}
                     for name, age in (("recent", 50 * 3600), ("old", 31 * 86400))}
            path.write_text(json.dumps({"version": 1, "chats": chats}), encoding="utf-8")
            store = RecentDocumentStore(path=path)
            self.assertEqual(store.meta("recent")["doc_id"], DOC_ID)
            self.assertIsNone(store.meta("old"))

    def test_named_profile_resolves_shared_root_with_api_and_shape_fallback(self):
        import followup
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "profiles" / "wechat-online"
            expected = root / "plugin-data" / followup.PLUGIN_NAME / followup.STATE_FILE_NAME
            for api in (False, True):
                module = SimpleNamespace(get_hermes_home=lambda: home)
                if api:
                    module.get_default_hermes_root = lambda *, home: root
                with (patch.dict(os.environ, {"KB_BRIDGE_STATE_DIR": ""}),
                      patch.dict(sys.modules, {"hermes_constants": module})):
                    self.assertEqual(followup._default_state_path(), expected)
                    store = RecentDocumentStore()
                    store.remember("synthetic-chat", DOC_ID, kb_id=KB_ID)
                    self.assertTrue(expected.exists())
                    self.assertFalse((home / "plugin-data").exists())

    def test_mapping_survives_a_gateway_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            first = RecentDocumentStore(path=path)
            first.remember("wx-a", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
            second = RecentDocumentStore(path=path)
            meta = second.meta("wx-a")
        self.assertIsNotNone(meta)
        self.assertEqual(meta["doc_id"], DOC_ID)
        self.assertEqual(meta["kb_id"], KB_ID)
        self.assertEqual(meta["file_name"], "示例简历.pdf")

    def test_expired_entry_is_dropped_on_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"version": 1, "chats": {"wx-old": {
                "doc_id": 7, "kb_id": KB_ID, "file_name": "旧.pdf",
                "updated_at": time.time() - 120,
            }}}), encoding="utf-8")
            store = RecentDocumentStore(ttl_seconds=60, path=path)
            self.assertIsNone(store.meta("wx-old"))

    def test_malformed_state_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{not json", encoding="utf-8")
            store = RecentDocumentStore(path=path)
            self.assertIsNone(store.get("wx-a"))
            store.remember("wx-a", DOC_ID)
            self.assertEqual(store.get("wx-a"), DOC_ID)

    def test_forget_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = RecentDocumentStore(path=path)
            store.remember("wx-a", DOC_ID)
            store.forget("wx-a")
            self.assertIsNone(RecentDocumentStore(path=path).get("wx-a"))

    def test_compare_and_set_keeps_a_newer_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RecentDocumentStore(path=Path(tmp) / "state.json")
            store.remember("wx-a", DOC_ID)
            store.remember("wx-a", DOC_ID + 1)
            self.assertFalse(store.remember_if_current("wx-a", DOC_ID, kb_id=KB_ID))
            self.assertFalse(store.forget_if_current("wx-a", DOC_ID))
            self.assertEqual(store.get("wx-a"), DOC_ID + 1)

    def test_transient_read_error_is_retried_instead_of_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            saved = {"version": 1, "chats": {"wx-a": {
                "doc_id": DOC_ID, "kb_id": KB_ID, "file_name": "示例简历.pdf",
                "updated_at": time.time(),
            }}}
            store = RecentDocumentStore(path=path)
            with patch.object(Path, "read_text",
                              side_effect=[PermissionError("locked"), json.dumps(saved)]):
                self.assertIsNone(store.meta("wx-a"))
                self.assertEqual(store.get("wx-a"), DOC_ID)


class HandlerGroundingTests(_BaseCase):
    def _hooks(self):
        ctx = _Ctx()
        register(ctx)
        return {name: callbacks[0] for name, callbacks in ctx.hooks.items()}

    def test_same_chat_follow_up_is_rewritten_with_grounded_excerpts(self) -> None:
        backend = _Backend()
        hooks = self._hooks()
        self.store.remember("wx-chat", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        event = _Event(text="这份简历怎么样？", message_id="follow-1")
        with self._patched(backend):
            result = asyncio.run(hooks["pre_gateway_dispatch"](
                event, gateway=_Gateway()))
        self.assertEqual(result["action"], "rewrite")
        self.assertIn(SYNTHETIC_RESUME, result["text"])
        self.assertIn("/api/integration/search",
                      [item["path"] for item in backend.requests])

    def test_exact_phrase_uses_current_document_excerpts_when_search_is_empty(self) -> None:
        second_excerpt = "示例候选人林小舟的第二个片段：熟悉 Flask 与 MySQL。"
        backend = _Backend(results=[], excerpts=[
            _excerpt(SYNTHETIC_RESUME, seq=0),
            _excerpt(second_excerpt, seq=1),
        ])
        hooks = self._hooks()
        self.store.remember("wx-chat", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        event = _Event(text=EXACT_FOLLOW_UP, message_id="follow-exact")
        with self._patched(backend):
            result = asyncio.run(hooks["pre_gateway_dispatch"](
                event, gateway=_Gateway()))
        self.assertEqual(result["action"], "rewrite")
        self.assertIn(SYNTHETIC_RESUME, result["text"])
        self.assertIn(second_excerpt, result["text"])
        self.assertIn(f"【用户问题】{EXACT_FOLLOW_UP}", result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertIn("/api/integration/search", paths)
        self.assertIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)
        search = next(item for item in backend.requests
                      if item["path"] == "/api/integration/search")
        body = json.loads((search["data"] or b"{}").decode("utf-8"))
        self.assertEqual(body["doc_ids"], [DOC_ID])

    def test_status_question_is_delivered_once_without_search(self) -> None:
        backend = _Backend()
        hooks = self._hooks()
        self.store.remember("wx-chat", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        event = _Event(text="上传成功了吗", message_id="status-1")
        with self._patched(backend):
            result = asyncio.run(hooks["pre_gateway_dispatch"](
                event, gateway=_Gateway()))
            copy = result["text"]
            delivered = asyncio.run(hooks["post_gateway_admission"](
                platform="weixin", message_id="status-1", text=copy))
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("示例简历.pdf", copy)
        self.assertIn("上传成功", copy)
        self.assertEqual(delivered, {"action": "handled", "reply": copy})
        paths = [item["path"] for item in backend.requests]
        self.assertNotIn("/api/integration/search", paths)

    def test_combined_question_keeps_status_and_content(self) -> None:
        backend = _Backend(results=[_hit()])
        hooks = self._hooks()
        self.store.remember("wx-chat", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        event = _Event(text="我刚才发的文件上传成功了吗？里面写了什么",
                       message_id="combined-1")
        with self._patched(backend):
            result = asyncio.run(hooks["pre_gateway_dispatch"](
                event, gateway=_Gateway()))
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("示例简历.pdf", result["text"])
        self.assertIn("上传成功", result["text"])
        self.assertIn(SYNTHETIC_RESUME, result["text"])
        self.assertIn("/api/integration/search",
                      [item["path"] for item in backend.requests])

    def test_ambiguous_reference_is_clarified_without_backend_read(self) -> None:
        backend = _Backend()
        hooks = self._hooks()
        self.store.remember("wx-chat", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        event = _Event(text="刚才那个文件呢", message_id="ambiguous-1")
        with self._patched(backend):
            result = asyncio.run(hooks["pre_gateway_dispatch"](
                event, gateway=_Gateway()))
        self.assertEqual(result["action"], "rewrite")
        self.assertEqual(result["text"], DOC_AMBIGUOUS_MESSAGE)
        paths = [item["path"] for item in backend.requests]
        self.assertNotIn("/api/integration/search", paths)
        self.assertFalse(any(path.startswith("/api/integration/documents/")
                             for path in paths))

    def test_processing_admission_still_wins_before_grounding(self) -> None:
        backend = _Backend(active_doc=DOC_ID, active_progress="解析文档")
        hooks = self._hooks()
        self.store.remember("wx-chat", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        event = _Event(text="这个文档好了吗？", message_id="follow-2")
        with self._patched(backend):
            result = asyncio.run(hooks["pre_gateway_dispatch"](
                event, gateway=_Gateway()))
        self.assertEqual(result["action"], "rewrite")
        self.assertEqual(result["text"], RESOURCE_PROCESSING_MESSAGE.format(
            progress="解析文档"))
        self.assertNotIn("/api/integration/search",
                         [item["path"] for item in backend.requests])

    def test_fixed_copy_is_delivered_once_without_the_model(self) -> None:
        backend = _Backend(status="failed")
        hooks = self._hooks()
        self.store.remember("wx-chat", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        event = _Event(text="这份简历有什么问题？", message_id="follow-3")
        with self._patched(backend):
            result = asyncio.run(hooks["pre_gateway_dispatch"](
                event, gateway=_Gateway()))
            copy = result["text"]
            delivered = asyncio.run(hooks["post_gateway_admission"](
                platform="weixin", message_id="follow-3", text=copy))
            duplicate = asyncio.run(hooks["post_gateway_admission"](
                platform="weixin", message_id="follow-3", text=copy))
        self.assertEqual(result["action"], "rewrite")
        self.assertEqual(copy, DOC_FAILED_MESSAGE)
        self.assertEqual(delivered, {"action": "handled", "reply": copy})
        self.assertIsNone(duplicate)

    def test_fixed_copy_still_reaches_the_model_without_a_message_id(self) -> None:
        backend = _Backend(status="failed")
        hooks = self._hooks()
        self.store.remember("wx-chat", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        event = _Event(text="这份简历有什么问题？", message_id="")
        with self._patched(backend):
            result = asyncio.run(hooks["pre_gateway_dispatch"](
                event, gateway=_Gateway()))
        self.assertEqual(result["action"], "rewrite")
        self.assertIn(DOC_FAILED_MESSAGE, result["text"])
        self.assertIn("不要编造文档内容", result["text"])


class ModelIntentClassificationTests(unittest.TestCase):
    def test_reported_phrase_is_identity_without_calling_the_model(self) -> None:
        calls: list[tuple] = []
        intent = classify_document_intent_with_model(
            "刚刚上传了什么", True, lambda *args: calls.append(args))
        self.assertTrue(intent.identity)
        self.assertTrue(intent.needs_status)
        self.assertFalse(intent.needs_content)
        self.assertFalse(intent.ambiguous)
        for text in ("我刚才上传了啥", "刚才上传了哪些文件",
                     "刚刚上传的是哪个文件"):
            self.assertTrue(exact_upload_identity(text), text)
        self.assertEqual(calls, [])

    def test_valid_model_overview_and_fact_are_kept(self) -> None:
        overview = classify_document_intent_with_model(
            "总结一下这份简历", True, lambda *_: _intent(overview=True))
        self.assertTrue(overview.overview)
        self.assertFalse(overview.content)
        fact = classify_document_intent_with_model(
            "这份简历里有没有 Kubernetes 经验？", True,
            lambda *_: _intent(content=True))
        self.assertTrue(fact.content)
        self.assertFalse(fact.overview)

    def test_invalid_or_unavailable_model_output_clarifies(self) -> None:
        invalid_values = (
            None, "bad", {}, _intent(overview=True, content=True),
            _intent(ambiguous=True, content=True),
            {"identity": "true", "status": False, "overview": False,
             "content": False, "ambiguous": False},
        )
        for value in invalid_values:
            with self.subTest(value=value):
                intent = classify_document_intent_with_model(
                    "总结一下这份简历", True, lambda *_, value=value: value)
                self.assertTrue(intent.ambiguous)
                self.assertFalse(intent.needs_content)

        def unavailable(*_args):
            raise TimeoutError("local model down")

        for text in ("总结一下这份简历", "这份简历里有没有 Kubernetes 经验？"):
            intent = classify_document_intent_with_model(text, True, unavailable)
            self.assertTrue(intent.ambiguous, text)
            self.assertFalse(intent.needs_content, text)

    def test_model_saying_none_keeps_a_bare_document_reference_local(self) -> None:
        intent = classify_document_intent_with_model(
            "刚才那个文件呢", True, lambda *_: _intent())
        self.assertTrue(intent.ambiguous)
        self.assertFalse(intent.needs_content)

    def test_model_all_false_can_leave_ordinary_chat_alone(self) -> None:
        intent = classify_document_intent_with_model(
            "这个怎么样", True, lambda *_: _intent())
        self.assertFalse(intent.document_related)

    def test_ordinary_chat_and_usage_questions_never_call_the_model(self) -> None:
        calls: list[tuple] = []
        for text in ("今天天气怎么样？", "这个文档怎么删除？"):
            intent = classify_document_intent_with_model(
                text, True, lambda *args: calls.append(args))
            self.assertFalse(intent.document_related, text)
        self.assertEqual(calls, [])

    def test_intent_payload_rejects_extra_keys_and_contradictions(self) -> None:
        self.assertIsNone(intent_from_payload({**_intent(), "doc_id": 1}))
        self.assertIsNone(intent_from_payload(_intent(overview=True, content=True)))
        self.assertIsNone(intent_from_payload(_intent(ambiguous=True, status=True)))
        self.assertEqual(intent_from_payload(_intent(identity=True)).identity, True)
        self.assertEqual(intent_from_payload({
            "status": "ok", "source": "model", "intent": _intent(content=True),
        }).content, True)
        self.assertIsNone(intent_from_payload({
            "status": "unavailable", "source": "none", "intent": None,
        }))


class ModelIntentRoutingTests(_BaseCase):
    """The bridge must classify before retrieval and never fall back to excerpts."""

    def _hooks(self):
        ctx = _Ctx()
        register(ctx)
        return {name: callbacks[0] for name, callbacks in ctx.hooks.items()}

    def _dispatch(self, backend: _Backend, text: str, message_id: str = "intent-1"):
        hooks = self._hooks()
        self.store.remember("wx-chat", DOC_ID, kb_id=KB_ID, file_name="示例简历.pdf")
        event = _Event(text=text, message_id=message_id)
        with self._patched(backend):
            return asyncio.run(hooks["pre_gateway_dispatch"](
                event, gateway=_Gateway()))

    def test_reported_phrase_is_identity_and_never_reads_excerpts(self) -> None:
        backend = _Backend(results=[_hit()], excerpts=[_excerpt()])
        result = self._dispatch(backend, "刚刚上传了什么")
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("示例简历.pdf", result["text"])
        self.assertIn("最近上传", result["text"])
        self.assertNotIn(SYNTHETIC_RESUME, result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertNotIn("/api/integration/search", paths)
        self.assertNotIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)
        # Exact identity is decided locally; it does not even spend a model call.
        self.assertNotIn("/api/integration/document-intent", paths)

    def test_model_identity_wins_before_any_retrieval(self) -> None:
        backend = _Backend(intent=_intent(identity=True))
        result = self._dispatch(backend, "帮我看下我刚才发的文件")
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("示例简历.pdf", result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertIn("/api/integration/document-intent", paths)
        self.assertNotIn("/api/integration/search", paths)
        self.assertNotIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)

    def test_model_overview_still_uses_same_document_excerpts(self) -> None:
        backend = _Backend(results=[], excerpts=[_excerpt()],
                           intent=_intent(overview=True))
        result = self._dispatch(backend, "帮我看看这份简历")
        self.assertEqual(result["action"], "rewrite")
        self.assertIn(SYNTHETIC_RESUME, result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertIn("/api/integration/search", paths)
        self.assertIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)

    def test_model_scoped_fact_never_reads_ordered_excerpts(self) -> None:
        backend = _Backend(results=[_hit()], excerpts=[_excerpt()],
                           intent=_intent(content=True))
        result = self._dispatch(backend, "这份简历里有没有 Kubernetes 经验？")
        self.assertEqual(result["action"], "rewrite")
        self.assertIn(SYNTHETIC_RESUME, result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertIn("/api/integration/search", paths)
        self.assertNotIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)

    def test_model_ambiguity_clarifies_without_reading_the_document(self) -> None:
        backend = _Backend(intent=_intent(ambiguous=True))
        result = self._dispatch(backend, "刚才那个文件呢")
        self.assertEqual(result["action"], "rewrite")
        self.assertEqual(result["text"], DOC_AMBIGUOUS_MESSAGE)
        paths = [item["path"] for item in backend.requests]
        self.assertNotIn("/api/integration/search", paths)
        self.assertFalse(any(path.startswith("/api/integration/documents/")
                             for path in paths))

    def test_unavailable_model_keeps_status_without_excerpts(self) -> None:
        backend = _Backend(intent="unavailable")
        result = self._dispatch(backend, "上传成功了吗")
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("示例简历.pdf", result["text"])
        self.assertIn("上传成功", result["text"])
        paths = [item["path"] for item in backend.requests]
        self.assertIn("/api/integration/document-intent", paths)
        self.assertNotIn("/api/integration/search", paths)

    def test_invalid_model_output_clarifies_instead_of_dumping_excerpts(self) -> None:
        backend = _Backend(results=[_hit()], excerpts=[_excerpt()],
                           intent="invalid")
        result = self._dispatch(backend, "总结一下这份简历")
        self.assertEqual(result["action"], "rewrite")
        self.assertEqual(result["text"], DOC_AMBIGUOUS_MESSAGE)
        paths = [item["path"] for item in backend.requests]
        self.assertNotIn("/api/integration/search", paths)
        self.assertNotIn(
            f"/api/integration/documents/{DOC_ID}/excerpts", paths)

    def test_model_endpoint_error_is_conservative(self) -> None:
        backend = _Backend(intent_error=RuntimeError("model down"))
        result = self._dispatch(backend, "总结一下这份简历")
        self.assertEqual(result["text"], DOC_AMBIGUOUS_MESSAGE)
        self.assertNotIn("/api/integration/search",
                         [item["path"] for item in backend.requests])

    def test_model_all_false_keeps_a_bare_document_reference_local(self) -> None:
        backend = _Backend(intent=_intent())
        result = self._dispatch(backend, "刚才那个文件呢")
        self.assertEqual(result["action"], "rewrite")
        self.assertEqual(result["text"], DOC_AMBIGUOUS_MESSAGE)

    def test_model_all_false_can_preserve_ordinary_chat(self) -> None:
        backend = _Backend(intent=_intent())
        result = self._dispatch(backend, "这个怎么样")
        self.assertIsNone(result)
        self.assertNotIn("/api/integration/search",
                         [item["path"] for item in backend.requests])

    def test_intent_payload_contains_only_text_and_boolean(self) -> None:
        backend = _Backend(intent=_intent(identity=True))
        result = self._dispatch(backend, "帮我看下我刚才发的文件")
        self.assertIn("示例简历.pdf", result["text"])
        request = next(item for item in backend.requests
                       if item["path"] == "/api/integration/document-intent")
        raw = (request["data"] or b"").decode("utf-8")
        body = json.loads(raw)
        self.assertEqual(set(body), {"text", "has_recent_upload"})
        self.assertIs(body["has_recent_upload"], True)
        for secret in ("示例简历.pdf", SYNTHETIC_RESUME, str(DOC_ID), f"#{KB_ID}"):
            self.assertNotIn(secret, raw)

    def test_ordinary_chat_never_calls_the_intent_endpoint(self) -> None:
        for text in ("今天天气怎么样？", "这个文档怎么删除？"):
            with self.subTest(text=text):
                backend = _Backend()
                result = self._dispatch(backend, text)
                self.assertIsNone(result)
                self.assertNotIn(
                    "/api/integration/document-intent",
                    [item["path"] for item in backend.requests])


class ReplyGuardTests(unittest.TestCase):
    def _dump(self) -> str:
        return json.dumps({
            "name": "mcp__enterprise_kb__knowledge_search",
            "description": "按问题检索授权知识库的真实原文",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        }, ensure_ascii=False)

    def test_tool_schema_dump_is_replaced_by_truthful_notice(self) -> None:
        dump = self._dump()
        self.assertTrue(looks_like_tool_schema_dump(dump))
        self.assertEqual(
            on_transform_llm_output(response_text=dump, platform="weixin"),
            SAFE_FALLBACK)
        self.assertEqual(sanitize_reply(dump), SAFE_FALLBACK)

    def test_fenced_schema_dump_is_detected(self) -> None:
        fenced = "```json\n" + self._dump() + "\n```"
        self.assertTrue(looks_like_tool_schema_dump(fenced))
        self.assertEqual(sanitize_reply(fenced), SAFE_FALLBACK)

    def test_compact_function_schema_is_detected(self) -> None:
        dump = ('{"type":"function","function":{"name":"document_status",'
                '"parameters":{"type":"object","properties":{"doc_id":{"type":"integer"}},'
                '"required":["doc_id"]}}}')
        self.assertTrue(looks_like_tool_schema_dump(dump))

    def test_raw_tool_call_json_is_not_delivered_as_an_answer(self) -> None:
        call = ('{"name":"mcp__enterprise_kb__document_status",'
                '"arguments":{"doc_id":5001}}')
        self.assertTrue(looks_like_tool_schema_dump(call))
        self.assertEqual(sanitize_reply(call), SAFE_FALLBACK)

    def test_chinese_tool_descriptions_do_not_evade_the_guard(self) -> None:
        dump = json.dumps({
            "name": "mcp__enterprise_kb__document_import",
            "description": (
                "提交文档导入，立即返回 doc_id、task_id 和排队状态，不同步等待解析。"
                "kb_id 必填；inbox_file 与 upload_id 必须且只能提供一个。"
                "inbox_file 是服务端可信收件目录内的相对标识，绝对路径、..、URL 会被拒绝；"
                "upload_id 由受信附件适配器先通过受控上传接口取得。"
                "source 与 source_message_id 同时提供时形成稳定幂等键，重复投递只入库一次。"),
            "parameters": {
                "type": "object",
                "properties": {"kb_id": {"type": "integer"}},
                "required": ["kb_id"],
            },
        }, ensure_ascii=False)
        self.assertTrue(looks_like_tool_schema_dump(dump))
        self.assertEqual(sanitize_reply(dump), SAFE_FALLBACK)

    def test_truncated_fenced_schema_dump_is_detected(self) -> None:
        truncated = ('```json\n{"name":"mcp__enterprise_kb__knowledge_search",'
                     '"description":"检索","parameters":{"type":"object",'
                     '"properties":{"query"')
        self.assertTrue(looks_like_tool_schema_dump(truncated))
        self.assertEqual(sanitize_reply(truncated), SAFE_FALLBACK)

    def test_raw_call_to_an_unhinted_tool_is_detected(self) -> None:
        call = '{"name":"some_other_tool","arguments":{"x":1}}'
        self.assertTrue(looks_like_tool_schema_dump(call))

    def test_normal_chinese_answer_is_untouched(self) -> None:
        answer = "这份示例简历显示候选人熟悉 Python 与 SQL，适合后端岗位。"
        self.assertFalse(looks_like_tool_schema_dump(answer))
        self.assertIsNone(
            on_transform_llm_output(response_text=answer, platform="weixin"))
        self.assertEqual(sanitize_reply(answer), answer)

    def test_prose_with_a_small_json_snippet_is_untouched(self) -> None:
        answer = '示例接口返回：\n{"name": "demo", "value": 1}\n如需更多可以继续问。'
        self.assertFalse(looks_like_tool_schema_dump(answer))
        self.assertEqual(sanitize_reply(answer), answer)

    def test_other_platforms_and_empty_replies_are_untouched(self) -> None:
        self.assertIsNone(on_transform_llm_output(
            response_text=self._dump(), platform="cli"))
        self.assertIsNone(on_transform_llm_output(
            response_text="", platform="weixin"))


if __name__ == "__main__":
    unittest.main()
