"""Weixin attachment bridge: ingest Hermes Weixin image/document attachments into EnterpriseQABase.

Behaviour contract
------------------
The bridge is a Hermes plugin hook (``pre_gateway_dispatch``). It only ever acts on a **trusted
gateway attachment event** — a non-internal ``MessageEvent`` whose ``source.platform`` is ``weixin``,
whose ``message_type`` is a photo/document and whose ``media_urls`` hold local files the Weixin
adapter already cached. Model output and tool results never reach this hook, so a fabricated event
cannot trigger an import.

For each distinct attachment the bridge:

1. stages the file via the configured path — the authenticated upload endpoint
   (``POST /api/integration/uploads`` → ``upload_id``) by default, or a scoped inbox directory
   (``KB_BRIDGE_INBOX_DIR``) when ``KB_BRIDGE_MODE=inbox``;
2. imports it with ``document_import`` using the stable message-based key
   ``source + source_message_id = "<KB_BRIDGE_SOURCE>:<weixin message_id>:<index>"`` so a
   re-delivered message resolves to the same rows and distinct attachments in one message stay
   distinct;
3. records a concise, secret-free status (filename → doc_id/task_id/phase, or the error code) and,
   by default, appends that status to ``event.text`` so the agent's normal turn can acknowledge it
   and hand off to the existing ``document_status`` / ``document_list`` MCP tools;
4. for a later ambiguous follow-up in the *same chat*, grounds the turn in that chat's latest
   document (bounded same-document excerpts, or a fixed truthful copy when the document is
   processing/failed/unreadable) so a small local model cannot answer from its tool schema.

Idempotency is authoritative on the server (``(client_name, idempotency_key)`` uniqueness); the
bridge additionally keeps a short-TTL in-memory set so a duplicate event inside one gateway run does
not re-upload bytes. A message with no stable ``message_id`` is still imported but reports the
server's ``no_stable_idempotency_key`` warning instead of silently claiming dedup.

Security / opt-in
-----------------
* ``KB_BRIDGE_ENABLED`` (default off) plus ``KB_BRIDGE_KB_ID`` plus ``KB_INTEGRATION_TOKEN`` must
  all be present before the bridge does anything — otherwise it is a no-op (fail closed).
* The integration token is read scope-aware via ``agent.secret_scope.get_secret`` and is never
  logged, never echoed, and never returned to the model.
* No live gateway restart or real WeChat message is performed by this module; verification uses
  synthetic events and a mocked backend (see ``tests/test_bridge.py``).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

# Relative import works inside the Hermes plugin package; the absolute fallback keeps the
# standalone unit tests (which add this directory to sys.path) importable as ``bridge``.
try:  # pragma: no cover - standalone import path
    from .followup import RecentDocumentStore, document_follow_up, resolve_follow_up
    from .ocr_response import (
        DEFAULT_MESSAGE_LIMIT,
        DEFAULT_OCR_TIMEOUT_SECONDS,
        DEFAULT_POLL_INTERVAL_SECONDS,
        FAILED_MESSAGE,
        INFRASTRUCTURE_MESSAGE,
        run_ocr_response,
        split_bounded,
    )
    from .reply_guard import register_reply_guard
    from .tts_guard import register_tts_guard
except ImportError:  # pragma: no cover - package import path
    from followup import RecentDocumentStore, document_follow_up, resolve_follow_up
    from ocr_response import (
        DEFAULT_MESSAGE_LIMIT,
        DEFAULT_OCR_TIMEOUT_SECONDS,
        DEFAULT_POLL_INTERVAL_SECONDS,
        FAILED_MESSAGE,
        INFRASTRUCTURE_MESSAGE,
        run_ocr_response,
        split_bounded,
    )
    from reply_guard import register_reply_guard
    from tts_guard import register_tts_guard

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:5000"
DEFAULT_SOURCE = "hermes-weixin"
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_ATTACHMENTS = 20
DEDUP_TTL_SECONDS = 300.0

# EnterpriseQABase server-side allowlist (server/config.py ALLOWED_EXTENSIONS).
ALLOWED_EXTENSIONS = frozenset({"txt", "md", "pdf", "docx", "csv", "png", "jpg", "jpeg"})
IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg"})

# MessageType values the bridge accepts (image/document only; video/voice/sticker are not bridged).
MESSAGE_TYPE_PHOTO = "photo"
MESSAGE_TYPE_DOCUMENT = "document"

# Import failures that mean the integration service itself is unusable (down, disabled, misconfigured
# or rejecting the credential). They are not evidence about the photo, so answer with the
# "service unavailable" copy instead of the generic OCR-failed copy. Unknown/attachment errors keep
# the generic copy (an unsupported file is still a failed import, not an outage).
_OCR_INFRASTRUCTURE_CODES = frozenset({
    "service_unreachable", "timeout", "integration_disabled",
    "integration_misconfigured", "unauthorized", "missing_token",
    "bad_response", "http_error", "api_error", "internal_error", "enqueue_failed",
})

# Hermes media-cache prefixes: `doc_<uuid12>_<name>` and `img_<uuid12><ext>` (gateway/platforms/base.py).
_CACHE_PREFIX_RE = re.compile(r"^(?:doc|img)_[0-9a-f]{12}_")
# Only characters that are invalid on Windows/Linux paths are replaced. Unicode (Chinese)
# letters and ordinary punctuation stay intact; the old ASCII-only whitelist turned
# `杨元鸿-个人简历.pdf` into `-____.pdf` and `个人简历.pdf` into `pdf`.
_INVALID_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_SPACE_RE = re.compile(r"\s+")
MAX_UPLOAD_NAME_CHARS = 120

# WeChat-only resource admission copy. These are intentionally truthful, not a model answer.
RESOURCE_PROCESSING_MESSAGE = "文档正在处理中（{progress}），请稍后再问。"
RESOURCE_BUSY_MESSAGE = "当前正在处理文档，资源忙，请稍后重新发送。"
RESOURCE_UNAVAILABLE_MESSAGE = "资源调度暂时不可用，请稍后再试。"
_DOC_KEYWORDS = (
    "文档", "文件", "pdf", "上传", "处理", "解析", "进度", "好了吗",
    "完成", "入库", "识别", "索引",
)
_RESOURCE_BUSY_CODES = frozenset({
    "resource_busy", "resource_timeout", "resource_queue_full",
})


class BridgeError(RuntimeError):
    """A staged/imported failure carrying the server's stable ``error_code`` (never a secret)."""

    def __init__(self, message: str, code: str = "bridge_error") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class AdmissionQueue:
    """Bounded count of messages already waiting for indexing; no silent unbounded buffer."""

    def __init__(self, limit: int) -> None:
        self._limit = max(1, int(limit))
        self._lock = threading.Lock()
        self._active = 0

    def try_enter(self) -> bool:
        with self._lock:
            if self._active >= self._limit:
                return False
            self._active += 1
            return True

    def leave(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)


_RECENT_DOCS = RecentDocumentStore()
_MODEL_LEASES: dict[str, tuple[str, str]] = {}
_MODEL_LEASES_LOCK = threading.Lock()


@dataclass(frozen=True)
class Attachment:
    """One attachment to bridge: a local cached file plus the metadata needed to import it."""

    path: Path
    filename: str  # sanitized basename (extension-preserving) used as the upload/inbox name
    kind: str  # "image" | "document"
    index: int  # 1-based position within the event (makes multi-attachment keys distinct)
    content_sha256: str = ""


@dataclass(frozen=True)
class Settings:
    """Resolved bridge configuration. ``enabled`` is the opt-in gate (all-or-nothing)."""

    enabled: bool
    token: str
    kb_id: int
    base_url: str
    mode: str  # "upload" | "inbox"
    inbox_dir: str
    source: str
    notify: bool
    timeout_seconds: float
    max_attachments: int
    mcp_namespace: str = "enterprise_kb"
    ocr_timeout_seconds: float = DEFAULT_OCR_TIMEOUT_SECONDS
    ocr_poll_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    ocr_message_limit: int = DEFAULT_MESSAGE_LIMIT
    resource_admission: bool = True
    resource_queue_limit: int = 8
    resource_queue_timeout_seconds: float = 120.0
    resource_poll_seconds: float = 1.0
    resource_model_wait_seconds: float = 20.0
    resource_lease_ttl_seconds: float = 300.0

    @property
    def configured(self) -> bool:
        return self.enabled and bool(self.token) and self.kb_id > 0


def _read_secret(name: str, default: str = "") -> str:
    """Read a secret env var scope-aware inside Hermes, falling back to ``os.environ`` outside it.

    ``agent.secret_scope.get_secret`` may raise ``UnscopedSecretError`` under an active multiplex
    gateway when no profile scope is bound. The bridge token is a single EnterpriseQABase
    deployment-level secret (one KB backend, not per-profile), so the fallback is safe and is the
    same value Hermes' own single-profile path would return.
    """
    try:
        from agent.secret_scope import UnscopedSecretError, get_secret
    except ImportError:  # pragma: no cover - running outside Hermes (unit tests)
        return (os.environ.get(name) or default).strip()
    try:
        value = get_secret(name, None)
    except UnscopedSecretError:
        value = os.environ.get(name)
    return (value or default or "").strip()


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
        return parsed if parsed > 0 else default
    except (TypeError, ValueError):
        return default


def _setting(ctx: Any, key: str, env: str, default: Any, cast: Any) -> Any:
    """Plugin ``settings.<key>`` first (config.yaml), then env, then default."""
    value = None
    getter = getattr(ctx, "get_config", None)
    if callable(getter):
        try:
            value = getter(key)
        except Exception:  # a misconfigured path must not break the bridge
            value = None
    if value is None or value == "":
        value = os.environ.get(env)
    if value is None or value == "":
        return default
    try:
        return cast(value)
    except (TypeError, ValueError):
        return default


def load_settings(ctx: Any = None) -> Settings:
    """Resolve configuration from plugin settings + env. Never raises; misconfig = disabled."""
    enabled = _coerce_bool(_setting(ctx, "enabled", "KB_BRIDGE_ENABLED", False, str), default=False)
    kb_id = _coerce_int(_setting(ctx, "kb_id", "KB_BRIDGE_KB_ID", 0, int), 0)
    mode = str(_setting(ctx, "mode", "KB_BRIDGE_MODE", "upload", str) or "upload").strip().lower()
    if mode not in {"upload", "inbox"}:
        mode = "upload"
    source = str(_setting(ctx, "source", "KB_BRIDGE_SOURCE", DEFAULT_SOURCE, str) or "").strip() or DEFAULT_SOURCE
    inbox_dir = str(_setting(ctx, "inbox_dir", "KB_BRIDGE_INBOX_DIR", "", str) or "").strip()
    base_url = str(_setting(ctx, "base_url", "KB_API_BASE_URL", DEFAULT_BASE_URL, str) or "").strip() \
        or DEFAULT_BASE_URL
    token = _read_secret("KB_INTEGRATION_TOKEN")
    return Settings(
        enabled=enabled,
        token=token,
        kb_id=kb_id,
        base_url=base_url.rstrip("/"),
        mode=mode,
        inbox_dir=inbox_dir,
        source=source,
        notify=_coerce_bool(_setting(ctx, "notify", "KB_BRIDGE_NOTIFY", True, str), default=True),
        mcp_namespace=re.sub(r"[^a-zA-Z0-9_]", "_", _setting(
            ctx, "mcp_namespace", "KB_BRIDGE_MCP_NAMESPACE", "enterprise_kb", str)),
        timeout_seconds=_coerce_float(
            _setting(ctx, "timeout_seconds", "KB_BRIDGE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS, float),
            DEFAULT_TIMEOUT_SECONDS),
        max_attachments=max(1, _coerce_int(
            _setting(ctx, "max_attachments", "KB_BRIDGE_MAX_ATTACHMENTS", DEFAULT_MAX_ATTACHMENTS, int),
            DEFAULT_MAX_ATTACHMENTS)),
        ocr_timeout_seconds=_coerce_float(
            _setting(ctx, "ocr_timeout_seconds", "KB_BRIDGE_OCR_TIMEOUT_SECONDS",
                     DEFAULT_OCR_TIMEOUT_SECONDS, float),
            DEFAULT_OCR_TIMEOUT_SECONDS),
        ocr_poll_seconds=_coerce_float(
            _setting(ctx, "ocr_poll_seconds", "KB_BRIDGE_OCR_POLL_SECONDS",
                     DEFAULT_POLL_INTERVAL_SECONDS, float),
            DEFAULT_POLL_INTERVAL_SECONDS),
        ocr_message_limit=max(1, _coerce_int(
            _setting(ctx, "ocr_message_limit", "KB_BRIDGE_OCR_MESSAGE_LIMIT",
                     DEFAULT_MESSAGE_LIMIT, int),
            DEFAULT_MESSAGE_LIMIT)),
        resource_admission=_coerce_bool(
            _setting(ctx, "resource_admission", "KB_BRIDGE_RESOURCE_ADMISSION",
                     True, str), default=True),
        resource_queue_limit=max(1, _coerce_int(
            _setting(ctx, "resource_queue_limit", "KB_BRIDGE_RESOURCE_QUEUE_LIMIT",
                     8, int), 8)),
        resource_queue_timeout_seconds=_coerce_float(
            _setting(ctx, "resource_queue_timeout_seconds",
                     "KB_BRIDGE_RESOURCE_QUEUE_TIMEOUT_SECONDS", 120.0, float),
            120.0),
        resource_poll_seconds=_coerce_float(
            _setting(ctx, "resource_poll_seconds", "KB_BRIDGE_RESOURCE_POLL_SECONDS",
                     1.0, float), 1.0),
        resource_model_wait_seconds=_coerce_float(
            _setting(ctx, "resource_model_wait_seconds",
                     "KB_BRIDGE_RESOURCE_MODEL_WAIT_SECONDS", 20.0, float), 20.0),
        resource_lease_ttl_seconds=_coerce_float(
            _setting(ctx, "resource_lease_ttl_seconds",
                     "KB_BRIDGE_RESOURCE_LEASE_TTL_SECONDS", 300.0, float), 300.0),
    )


def _platform_value(event: Any) -> str:
    """Normalize ``event.source.platform`` (enum with ``.value`` or a bare string) to a lowercase id."""
    source = getattr(event, "source", None)
    platform = getattr(source, "platform", None)
    value = getattr(platform, "value", None) if platform is not None else None
    if value is None:
        value = platform if isinstance(platform, str) else ""
    return str(value or "").strip().lower()


def _message_type(event: Any) -> str:
    message_type = getattr(event, "message_type", None)
    value = getattr(message_type, "value", None) if message_type is not None else None
    return str(value or message_type or "").strip().lower()


def is_weixin_attachment_event(event: Any) -> bool:
    """True only for a trusted Weixin image/document gateway event with local media files."""
    if getattr(event, "internal", False):
        return False
    if _platform_value(event) != "weixin":
        return False
    if _message_type(event) not in {MESSAGE_TYPE_PHOTO, MESSAGE_TYPE_DOCUMENT}:
        return False
    return bool(getattr(event, "media_urls", None))


def is_weixin_text_event(event: Any) -> bool:
    """True for a trusted Weixin text/transcript event that will start an agent turn."""
    if getattr(event, "internal", False):
        return False
    if _platform_value(event) != "weixin":
        return False
    if _message_type(event) in {MESSAGE_TYPE_PHOTO, MESSAGE_TYPE_DOCUMENT}:
        return False
    return bool((getattr(event, "text", "") or "").strip())


def is_image_only_event(event: Any) -> bool:
    """True only for a trusted Weixin *photo* message with no caption text (OCR-eligible)."""
    if getattr(event, "internal", False):
        return False
    if _platform_value(event) != "weixin":
        return False
    if _message_type(event) != MESSAGE_TYPE_PHOTO:
        return False
    if not getattr(event, "media_urls", None):
        return False
    return not (getattr(event, "text", "") or "").strip()


def _sanitize_filename(raw: str) -> str:
    """Reduce a cache basename to a safe, extension-preserving, human-readable name.

    Non-ASCII names are normal in WeChat documents. Keep Unicode letters (e.g. Chinese)
    and ordinary punctuation; replace only path separators / Windows-invalid characters.
    Never strip leading underscores from the stem: doing so collapsed `个人简历.pdf` to
    `pdf` and produced the unhelpful `-____.pdf` seen in follow-up metadata.
    """
    name = Path(str(raw or "").replace("\\", "/")).name
    name = _CACHE_PREFIX_RE.sub("", name)
    name = unicodedata.normalize("NFC", name)
    name = _INVALID_NAME_RE.sub("_", name)
    name = _SPACE_RE.sub(" ", name).strip(" .")
    if name in {"", ".", ".."}:
        return "attachment"
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    if len(ext) > 16:
        ext = ext[:16]
    stem = stem.rstrip(" .") or "attachment"
    budget = MAX_UPLOAD_NAME_CHARS - (len(ext) + 1 if ext else 0)
    if budget > 0:
        stem = stem[:budget].rstrip(" .") or "attachment"
    return f"{stem}.{ext}" if ext else stem


def _multipart_upload_body(filename: str, content: bytes, boundary: str) -> bytes:
    """Build a multipart upload body with an RFC 5987 UTF-8 filename.

    HTTP header bytes are nominally Latin-1; a raw UTF-8 Chinese filename can be mangled by
    a different server/proxy even though Werkzeug tolerates it. Send an ASCII fallback plus
    ``filename*=UTF-8''...`` so the readable name survives the round trip.
    """
    raw = str(filename or "attachment")
    fallback = raw.encode("ascii", "replace").decode("ascii")
    fallback = fallback.replace('"', "_").replace("\r", "_").replace("\n", "_")
    fallback = _SPACE_RE.sub(" ", fallback).strip() or "attachment"
    quoted = urllib.parse.quote(raw, safe="")
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{fallback}"; '
        f"filename*=UTF-8''{quoted}\r\n"
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _classify(message_type: str, mime: str, ext: str) -> Optional[str]:
    """Map an attachment to "image"/"document", or None when it must not be bridged."""
    if message_type == MESSAGE_TYPE_PHOTO or (mime or "").startswith("image/"):
        return "image" if ext in IMAGE_EXTENSIONS else None
    if message_type == MESSAGE_TYPE_DOCUMENT:
        return "document" if ext in ALLOWED_EXTENSIONS else None
    return None


def collect_attachments(event: Any, settings: Settings) -> list[Attachment]:
    """Validate and normalize the event's attachments; unsupported/suspect files are skipped."""
    media_urls = list(getattr(event, "media_urls", None) or [])
    media_types = list(getattr(event, "media_types", None) or [])
    message_type = _message_type(event)
    attachments: list[Attachment] = []
    seen_hashes: set[str] = set()
    for index, url in enumerate(media_urls):
        if len(attachments) >= settings.max_attachments:
            break
        path = Path(str(url or ""))
        if not path.is_file():
            logger.debug("weixin-bridge: skipping missing media file %s", path.name)
            continue
        ext = path.suffix.lower().lstrip(".")
        mime = media_types[index] if index < len(media_types) else ""
        kind = _classify(message_type, str(mime or ""), ext)
        if kind is None:
            logger.debug("weixin-bridge: skipping unsupported attachment ext=%s type=%s", ext or "?", message_type)
            continue
        content_sha256 = _sha256_file(path)
        if content_sha256 in seen_hashes:
            # Same bytes quoted twice in one message (e.g. ref_msg): bridge it once.
            logger.debug("weixin-bridge: skipping duplicate content within one message")
            continue
        seen_hashes.add(content_sha256)
        filename = _sanitize_filename(path.name)
        if ext not in ALLOWED_EXTENSIONS:
            continue
        attachments.append(Attachment(
            path=path, filename=filename, kind=kind, index=index + 1, content_sha256=content_sha256))
    return attachments


class DedupStore:
    """Short-TTL in-memory seen-key set; the server's unique key is the authoritative dedup."""

    def __init__(self, ttl_seconds: float = DEDUP_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._seen: dict[str, float] = {}

    def seen(self, key: str) -> bool:
        now = time.monotonic()
        if key in self._seen and now - self._seen[key] < self._ttl:
            return True
        self._seen.pop(key, None)
        return False

    def mark(self, key: str) -> None:
        self._seen[key] = time.monotonic()

    def prune(self) -> None:
        now = time.monotonic()
        self._seen = {k: v for k, v in self._seen.items() if now - v < self._ttl}


_DEDUP = DedupStore()
# Stable dedup key -> last imported doc_id, so a short-TTL in-memory dedup hit can still
# hand the OCR response the document id without re-uploading bytes.
_DOC_ID_BY_KEY: dict[str, int] = {}


class IntegrationClient:
    """Minimal stdlib HTTP client for the EnterpriseQABase integration API (Bearer token)."""

    def __init__(self, settings: Settings) -> None:
        self.base_url = settings.base_url
        self.token = settings.token
        self.timeout = settings.timeout_seconds

    def _request(self, method: str, path: str, *, body: Optional[bytes] = None,
                 content_type: Optional[str] = None) -> dict:
        if not self.token:
            raise BridgeError("integration token is not configured", "missing_token")
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(self.base_url + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = self._read_error(exc)
            code = (payload.get("data") or {}).get("error_code") or "http_error"
            raise BridgeError(payload.get("msg") or "integration request failed", str(code)) from exc
        except urllib.error.URLError as exc:
            raise BridgeError("knowledge base service unreachable", "service_unreachable") from exc
        except TimeoutError as exc:
            raise BridgeError("knowledge base service timeout", "timeout") from exc
        except json.JSONDecodeError as exc:
            raise BridgeError("knowledge base returned a non-JSON response", "bad_response") from exc
        if not isinstance(payload, dict) or payload.get("code") != 0:
            code = (payload.get("data") or {}).get("error_code") if isinstance(payload, dict) else "api_error"
            raise BridgeError(payload.get("msg") if isinstance(payload, dict) else "api error", str(code or "api_error"))
        return payload.get("data") or {}

    @staticmethod
    def _read_error(exc: urllib.error.HTTPError) -> dict:
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
            return payload if isinstance(payload, dict) else {}
        except Exception:  # noqa: BLE001 - non-JSON error body
            return {}

    def upload(self, filename: str, content: bytes) -> str:
        boundary = "----bridge" + uuid.uuid4().hex
        body = _multipart_upload_body(filename, content, boundary)
        data = self._request(
            "POST", "/api/integration/uploads", body=body,
            content_type=f"multipart/form-data; boundary={boundary}")
        upload_id = str(data.get("upload_id") or "").strip()
        if not upload_id:
            raise BridgeError("upload endpoint returned no upload_id", "bad_response")
        return upload_id

    def import_document(self, kb_id: int, *, upload_id: str = "", inbox_file: str = "",
                        source: str = "", source_message_id: str = "") -> dict:
        form: dict[str, str] = {"kb_id": str(kb_id)}
        if upload_id:
            form["upload_id"] = upload_id
        elif inbox_file:
            form["inbox_file"] = inbox_file
        else:
            raise BridgeError("no upload_id or inbox_file supplied", "invalid_request")
        if source:
            form["source"] = source
        if source_message_id:
            form["source_message_id"] = source_message_id
        body = urllib.parse.urlencode(form).encode("utf-8")
        return self._request(
            "POST", "/api/integration/documents/import", body=body,
            content_type="application/x-www-form-urlencoded")

    def get_document_ocr(self, doc_id: int) -> dict:
        """Read a document's bounded OCR original text (authorized by the Bearer token)."""
        return self._request("GET", f"/api/integration/documents/{int(doc_id)}/ocr")

    def get_document(self, doc_id: int) -> dict:
        """Read one document's authoritative metadata (the backend enforces kb scope)."""
        return self._request("GET", f"/api/integration/documents/{int(doc_id)}")

    def search_document(self, kb_id: int, doc_id: int, query: str,
                        limit: int = 4) -> dict:
        """Search only inside one document of the configured knowledge base."""
        body = json.dumps({
            "query": str(query or "")[:1000],
            "kb_id": int(kb_id),
            "doc_ids": [int(doc_id)],
            "limit": max(1, min(20, int(limit))),
        }, ensure_ascii=False).encode("utf-8")
        return self._request(
            "POST", "/api/integration/search", body=body,
            content_type="application/json")

    def get_document_excerpts(self, doc_id: int, limit: int = 4) -> dict:
        """Read bounded excerpts from one authorized document's active version.

        This is the broad-summary fallback: retrieval thresholds can reject every chunk of
        a perfectly indexed document, while the same document's ordered excerpts are real
        source text. The backend enforces kb scope and returns only this doc_id.
        """
        query = urllib.parse.urlencode({"limit": max(1, min(8, int(limit)))})
        return self._request(
            "GET", f"/api/integration/documents/{int(doc_id)}/excerpts?{query}")

    def get_resource_status(self, kb_id: int) -> dict:
        """Read authorized image/PDF processing state and the shared lease status."""
        query = urllib.parse.urlencode({"kb_id": int(kb_id)})
        return self._request("GET", f"/api/integration/resources/status?{query}")

    def acquire_resource(self, owner: str, *, wait_seconds: float,
                         ttl_seconds: float) -> dict:
        """Acquire a WeChat-local-model lease from the backend's exclusive scheduler."""
        body = json.dumps({
            "kind": "weixin_model",
            "owner": str(owner),
            "wait_seconds": float(wait_seconds),
            "ttl_seconds": float(ttl_seconds),
        }, ensure_ascii=False).encode("utf-8")
        return self._request(
            "POST", "/api/integration/resources/lease", body=body,
            content_type="application/json")

    def release_resource(self, lease_id: str, owner: str) -> dict:
        """Release a previously acquired local-model lease (idempotent server side)."""
        body = json.dumps({
            "lease_id": str(lease_id),
            "owner": str(owner),
        }, ensure_ascii=False).encode("utf-8")
        return self._request(
            "POST", "/api/integration/resources/release", body=body,
            content_type="application/json")


def _message_id(event: Any) -> str:
    """The Weixin message id (stable dedup anchor); empty string when unavailable."""
    return str(getattr(event, "message_id", None) or "").strip()


def _dedup_key(settings: Settings, message_id: str, attachment: Attachment) -> Optional[str]:
    """The stable server-side key ``source:message_id:index``; None without a stable message id."""
    if not message_id:
        return None
    return f"{settings.source}:{message_id}:{attachment.index}"


def _inbox_target(settings: Settings, attachment: Attachment) -> str:
    """Copy the attachment into the scoped inbox and return its relative identifier."""
    inbox_dir = Path(settings.inbox_dir)
    if not inbox_dir.is_absolute():
        raise BridgeError("inbox directory must be an absolute path", "inbox_not_configured")
    if not inbox_dir.is_dir():
        raise BridgeError("inbox directory does not exist", "inbox_not_configured")
    name = f"{time.strftime('%Y%m%d')}-{uuid.uuid4().hex[:12]}-{attachment.filename}"
    target = (inbox_dir / name).resolve()
    if not target.is_relative_to(inbox_dir.resolve()):
        raise BridgeError("inbox target escapes the inbox directory", "invalid_request")
    shutil.copy2(attachment.path, target)
    return name


def _stage_and_import(client: IntegrationClient, settings: Settings,
                      attachment: Attachment, source_message_id: str) -> dict:
    """Stage one attachment (upload or inbox) then import it; returns the import payload.

    ``source``/``source_message_id`` are passed only as a pair: with no stable message id the server
    imports without a key and returns its ``no_stable_idempotency_key`` warning, exactly as the
    T12 contract prescribes.
    """
    if settings.mode == "inbox":
        inbox_file = _inbox_target(settings, attachment)
        upload_id = ""
    else:
        content = attachment.path.read_bytes()
        upload_id = client.upload(attachment.filename, content)
        inbox_file = ""
    source = settings.source if source_message_id else ""
    return client.import_document(
        settings.kb_id, upload_id=upload_id, inbox_file=inbox_file,
        source=source, source_message_id=source_message_id)


def ingest(event: Any, settings: Settings) -> list[dict]:
    """Bridge every attachment in ``event``; returns one secret-free status dict per attachment.

    Never raises: each attachment failure is captured as a status row with the server error code.
    """
    if not settings.configured:
        return []
    client = IntegrationClient(settings)
    message_id = _message_id(event)
    rows: list[dict] = []
    for attachment in collect_attachments(event, settings):
        key = _dedup_key(settings, message_id, attachment)
        if key is not None and _DEDUP.seen(key):
            doc_id = _DOC_ID_BY_KEY.get(key)
            rows.append({"status": "deduplicated", "file_name": attachment.filename,
                         "doc_id": doc_id})
            if doc_id is not None:
                _RECENT_DOCS.remember(_chat_id(event), doc_id, kb_id=settings.kb_id,
                                      file_name=attachment.filename)
            continue
        source_message_id = f"{message_id}:{attachment.index}" if message_id else ""
        try:
            payload = _stage_and_import(client, settings, attachment, source_message_id)
            row = {
                "status": "queued" if not payload.get("deduplicated") else "deduplicated",
                "file_name": attachment.filename,
                "doc_id": payload.get("doc_id"),
                "task_id": payload.get("task_id"),
                "phase": payload.get("status") or payload.get("document_status"),
            }
            if payload.get("warnings"):
                row["warnings"] = payload["warnings"]
            rows.append(row)
            if row.get("doc_id") is not None:
                _RECENT_DOCS.remember(_chat_id(event), row["doc_id"], kb_id=settings.kb_id,
                                      file_name=attachment.filename)
            if key is not None:
                _DEDUP.mark(key)
                if row.get("doc_id") is not None:
                    _DOC_ID_BY_KEY[key] = row["doc_id"]
        except BridgeError as exc:
            rows.append({"status": "error", "file_name": attachment.filename,
                         "code": exc.code, "message": exc.message})
        except Exception as exc:  # noqa: BLE001 - one bad attachment must not stop the rest
            logger.warning("weixin-bridge: import failed for %s: %s", attachment.filename, exc)
            rows.append({"status": "error", "file_name": attachment.filename, "code": "internal_error"})
    return rows


def build_status_text(rows: list[dict], mcp_namespace: str = "enterprise_kb", *, receipt_only: bool = False) -> str:
    """Concise, secret-free status summary (empty string when there is nothing to report)."""
    if not rows:
        return ""
    lines = ["[知识库导入]"]
    for index, row in enumerate(rows, start=1):
        name = f"附件 {index}"
        status = row.get("status")
        if status == "deduplicated":
            if row.get("doc_id") is not None:
                lines.append(f"- {name} → 已重复（文档 #{row.get('doc_id')}）")
            else:
                lines.append(f"- {name} → 已重复，跳过")
        elif status == "queued":
            lines.append(f"- {name} → 已提交入库（文档 #{row.get('doc_id')}，任务 #{row.get('task_id')}）")
        elif status == "error":
            lines.append(f"- {name} → 导入失败（{row.get('code') or 'internal_error'}）")
        else:
            lines.append(f"- {name} → {status}")
    if receipt_only:
        return "\n".join(lines)
    prefix = f"mcp__{mcp_namespace}__"
    lines.append(
        f'请用简体中文回复。查询状态时调用 {prefix}document_status，参数为 {{"doc_id": 文档编号}}。'
        f"查询内容时调用 {prefix}knowledge_search，传入 query 和整数列表 doc_ids。"
        "原始附件已经交给知识库，请勿调用 vision_analyze 或尝试读取缓存文件。"
    )
    return "\n".join(lines)


def handle_event(event: Any, settings: Settings, *, receipt_only: bool = False) -> Optional[str]:
    """Sync core: bridge the event's attachments and return the status text to append (or None)."""
    if not settings.configured:
        return None
    rows = ingest(event, settings)
    _DEDUP.prune()
    if rows:
        logger.info("weixin-bridge: handled %d attachment(s) for platform=weixin", len(rows))
    return build_status_text(rows, settings.mcp_namespace, receipt_only=receipt_only) if settings.notify and rows else None


def _first_doc_id(rows: list[dict]) -> Optional[int]:
    """The first import row's doc_id (server dedup responses include it), or None."""
    for row in rows or []:
        doc_id = row.get("doc_id")
        if doc_id is not None:
            try:
                return int(doc_id)
            except (TypeError, ValueError):
                continue
    return None


def _first_ingest_error(rows: list[dict]) -> dict:
    """The first import error row (stable code + secret-free message), or an empty dict."""
    for row in rows or []:
        if row.get("status") == "error":
            return {"code": str(row.get("code") or ""),
                    "message": str(row.get("message") or "")}
    return {}


def _resolve_adapter(gateway: Any, source: Any) -> Any:
    """Resolve the adapter that answers *source*; None when unavailable. Reads only the two
    gateway delivery seams, matching how the gateway resolves the answering bot."""
    if gateway is None:
        return None
    for name in ("_delivery_adapter_for", "_adapter_for_source"):
        resolver = getattr(gateway, name, None)
        if not callable(resolver):
            continue
        try:
            adapter = resolver(source)
        except Exception:  # noqa: BLE001 - adapter resolution must never break dispatch
            adapter = None
        if adapter is not None:
            return adapter
    return None


def _chat_id(event: Any) -> str:
    source = getattr(event, "source", None)
    return str(getattr(source, "chat_id", "") or "")


def _adapter_send(adapter: Any, chat_id: str,
                  limit: int = DEFAULT_MESSAGE_LIMIT) -> Optional[Any]:
    """An async ``send(text)`` bound to the adapter, preserving one OCR message when it fits.

    The Weixin adapter's public ``send`` applies a short-chat heuristic that can turn a 2-6 line
    OCR result into several bubbles even though it fits ``MAX_MESSAGE_LENGTH``. When the adapter
    exposes its one-chunk text sender and token store, send the already-bounded text through that
    seam instead; otherwise fall back to the public ``send`` used by every other adapter.
    """
    sender = getattr(adapter, "send", None)
    if not callable(sender):
        return None

    chunk_sender = getattr(adapter, "_send_text_chunk", None)
    token_store = getattr(adapter, "_token_store", None)
    formatter = getattr(adapter, "format_message", None)
    cap = max(1, int(limit))
    cap_getter = getattr(adapter, "max_message_length_for_chat", None)
    if callable(cap_getter):
        try:
            cap = min(cap, max(1, int(cap_getter(chat_id) or cap)))
        except Exception:  # noqa: BLE001 - an adapter cap probe must not break delivery
            pass

    if callable(chunk_sender) and hasattr(token_store, "get"):
        async def send(text: str) -> None:
            content = formatter(text) if callable(formatter) else str(text)
            content = str(content or "")
            if not content:
                return
            for chunk in split_bounded(content, cap):
                try:
                    context_token = token_store.get(
                        getattr(adapter, "_account_id", ""), chat_id)
                except Exception:  # noqa: BLE001 - tokenless send is the adapter's own fallback
                    context_token = None
                await chunk_sender(
                    chat_id=chat_id, chunk=chunk, context_token=context_token,
                    client_id=f"hermes-weixin-{uuid.uuid4().hex}")

        return send

    async def send(text: str) -> None:
        await sender(chat_id, text)

    return send


def _adapter_typing(adapter: Any, chat_id: str, method: str) -> Optional[Any]:
    """An async callback for the adapter's ``send_typing``/``stop_typing``, or None."""
    fn = getattr(adapter, method, None)
    if not callable(fn):
        return None

    async def callback() -> None:
        await fn(chat_id)

    return callback


def _indexing_rows(status: dict | None) -> list[dict]:
    rows = (status or {}).get("indexing") or []
    return [row for row in rows if row.get("doc_id") is not None]


def _active_indexing(status: dict | None) -> bool:
    lease = ((status or {}).get("scheduler") or {}).get("lease") or {}
    return bool(_indexing_rows(status)) or lease.get("kind") == "index"


def _about_processing_doc(text: str, recent_doc: int | None, status: dict | None) -> bool:
    """Conservative follow-up check: recent upload is active AND the text names doc work."""
    if recent_doc is None:
        return False
    active_ids = {int(row["doc_id"]) for row in _indexing_rows(status)
                  if str(row.get("doc_id", "")).lstrip("-").isdigit()}
    if int(recent_doc) not in active_ids:
        return False
    lowered = (text or "").lower()
    return document_follow_up(text) or any(keyword in lowered for keyword in _DOC_KEYWORDS)


def _processing_copy(status: dict | None, recent_doc: int | None) -> str:
    rows = _indexing_rows(status)
    chosen = next((row for row in rows if recent_doc is not None
                   and str(row.get("doc_id")) == str(recent_doc)), rows[0] if rows else None)
    progress = str((chosen or {}).get("progress") or "处理中").strip()[:60] or "处理中"
    return RESOURCE_PROCESSING_MESSAGE.format(progress=progress)


def _handled_text(event: Any, pending_receipts: dict | None, text: str) -> Optional[dict]:
    """Deliver one truthful copy through the existing receipt path (no model, no duplicate)."""
    message_id = _message_id(event)
    if pending_receipts is None or not message_id:
        return None
    now = time.monotonic()
    for key, expiry in list(pending_receipts.items()):
        if expiry <= now:
            del pending_receipts[key]
    pending_receipts[(message_id, text)] = now + DEDUP_TTL_SECONDS
    return {"action": "rewrite", "text": text}


async def _admit_text_event(event: Any, settings: Settings, pending_receipts: dict | None,
                            resource_queue: "AdmissionQueue | None") -> tuple[Optional[dict], bool]:
    """Queue or truthfully reject a WeChat text turn while image/PDF indexing holds the GPU.

    No model is started here. A document-specific follow-up gets one processing copy; ordinary
    text waits (bounded by the configured queue/timeout) until indexing releases the lease.
    Returns ``(hook_result, grounding_allowed)``: grounding is allowed only after a successful
    status probe found the scheduler idle, so a probe outage cannot start extra Ollama work.
    """
    text = (getattr(event, "text", "") or "").strip()
    if not text or text.startswith("/") or not settings.resource_admission:
        return None, True
    client = IntegrationClient(settings)
    try:
        status = await asyncio.to_thread(client.get_resource_status, settings.kb_id)
    except Exception as exc:  # noqa: BLE001 - preserve ordinary replies when status is unavailable
        logger.warning("weixin-resource: status probe failed: %s", exc)
        return None, False
    if not _active_indexing(status):
        return None, True

    recent_doc = _RECENT_DOCS.get(_chat_id(event))
    if _about_processing_doc(text, recent_doc, status):
        return _handled_text(event, pending_receipts, _processing_copy(status, recent_doc)), False
    if resource_queue is None or not resource_queue.try_enter():
        return _handled_text(event, pending_receipts, RESOURCE_BUSY_MESSAGE), False
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.1, settings.resource_queue_timeout_seconds)
        while _active_indexing(status):
            if loop.time() >= deadline:
                return _handled_text(
                    event, pending_receipts, _processing_copy(status, recent_doc)), False
            await asyncio.sleep(max(0.05, settings.resource_poll_seconds))
            try:
                status = await asyncio.to_thread(
                    client.get_resource_status, settings.kb_id)
            except Exception as exc:  # noqa: BLE001 - do not let a probe gap start a local model
                logger.warning("weixin-resource: status probe failed while queued: %s", exc)
                return _handled_text(
                    event, pending_receipts, RESOURCE_UNAVAILABLE_MESSAGE), False
        return None, True
    finally:
        resource_queue.leave()


async def _ground_document_follow_up(event: Any, settings: Settings,
                                     pending_receipts: dict | None) -> Optional[dict]:
    """Ground a same-chat document follow-up in the chat's latest imported document.

    Runs only after admission let the turn through, so indexing never races this read and the
    GPU queue/lease behaviour is unchanged. The backend returns authorized metadata and
    same-document excerpts; a processing/failed/unreadable document yields a fixed truthful
    copy instead of letting the model invent an answer.
    """
    text = (getattr(event, "text", "") or "").strip()
    if not text or text.startswith("/"):
        return None
    try:
        resolved = await asyncio.to_thread(
            resolve_follow_up, IntegrationClient(settings), _RECENT_DOCS,
            _chat_id(event), text,
            expected_kb_id=settings.kb_id,
            processing_template=RESOURCE_PROCESSING_MESSAGE)
    except Exception as exc:  # noqa: BLE001 - a grounding failure must not break dispatch
        logger.warning("weixin-followup: grounding failed: %s", type(exc).__name__)
        return None
    action = (resolved or {}).get("action")
    copy = str((resolved or {}).get("text") or "")
    if action == "handled" and copy:
        delivered = _handled_text(event, pending_receipts, copy)
        if delivered is not None:
            return delivered
        # No stable message id means no receipt slot. Still never let the model invent an
        # answer: hand it the fixed copy as a one-turn instruction instead.
        return {"action": "rewrite", "text": (
            f"【系统说明】{copy}\n"
            "请直接用简体中文把这条说明转告用户；不要编造文档内容，也不要输出工具定义。\n\n"
            f"【用户问题】{text}")}
    if action == "rewrite" and copy:
        return {"action": "rewrite", "text": copy}
    return None


def _make_handler(ctx: Any, pending_receipts: dict | None = None,
                  pending_ocr: dict | None = None,
                  resource_queue: "AdmissionQueue | None" = None):
    """Build the async ``pre_gateway_dispatch`` hook bound to the plugin's ``ctx``."""

    async def handler(event: Any, gateway: Any = None, session_store: Any = None, **kwargs: Any) -> Optional[dict]:
        settings = load_settings(ctx)
        if not settings.configured:
            return None
        attachment = is_weixin_attachment_event(event)
        text_event = is_weixin_text_event(event)
        if not attachment and not text_event:
            return None
        authorize = getattr(gateway, "_is_user_authorized_for_source", None)
        if authorize is None or not authorize(event.source):
            return None
        message_id = _message_id(event)
        # Image-only (photo, no caption): stage it and answer with the OCR original text after
        # extraction, instead of running the agent turn.
        if attachment and is_image_only_event(event) and message_id and pending_ocr is not None:
            return await _start_ocr_response(event, gateway, settings, message_id, pending_ocr)
        if text_event:
            admitted, grounding_allowed = await _admit_text_event(
                event, settings, pending_receipts, resource_queue)
            if admitted is not None:
                return admitted
            if not grounding_allowed:
                return None
            return await _ground_document_follow_up(
                event, settings, pending_receipts)
        receipt_only = pending_receipts is not None and bool(message_id) and not (event.text or "").strip()
        try:
            # Blocking file + HTTP I/O runs off the gateway loop; the hook returns None (normal
            # dispatch) so the agent's own turn still runs and can acknowledge via MCP tools.
            status_text = await asyncio.to_thread(handle_event, event, settings, receipt_only=receipt_only)
        except Exception as exc:  # noqa: BLE001 - the hook must never break gateway dispatch
            logger.warning("weixin-bridge: handler failed: %s", exc)
            return None
        if not status_text:
            return None
        # A caption on an uploaded file starts an agent turn too; apply the same admission after
        # the import so it cannot race the just-started image/PDF index task.
        if (getattr(event, "text", "") or "").strip():
            admitted, _ = await _admit_text_event(
                event, settings, pending_receipts, resource_queue)
            if admitted is not None:
                event.media_urls = []
                event.media_types = []
                return admitted
        # Dispatch rewrites the text only. Clear the attachment from the event
        # so the OCR handoff does not also send the raw image to the model.
        event.media_urls = []
        event.media_types = []
        if receipt_only:
            now = time.monotonic()
            for key, expiry in list(pending_receipts.items()):
                if expiry <= now:
                    del pending_receipts[key]
            pending_receipts[(message_id, status_text)] = now + DEDUP_TTL_SECONDS
        new_text = f"{status_text}\n{event.text}".strip() if getattr(event, "text", "") else status_text
        return {"action": "rewrite", "text": new_text}

    return handler


async def _start_ocr_response(event: Any, gateway: Any, settings: Settings,
                              message_id: str, pending_ocr: dict) -> Optional[dict]:
    """Stage an image-only message and register its OCR job for ``post_gateway_admission``."""
    try:
        rows = await asyncio.to_thread(ingest, event, settings)
    except Exception as exc:  # noqa: BLE001 - one bad image must not break dispatch
        logger.warning("weixin-bridge: OCR ingest failed: %s", exc)
        rows = []
    _DEDUP.prune()
    now = time.monotonic()
    for key, job in list(pending_ocr.items()):
        if now - job.get("created", now) > DEDUP_TTL_SECONDS:
            del pending_ocr[key]
    pending_ocr[message_id] = {
        "doc_id": _first_doc_id(rows),
        "ingest_error": _first_ingest_error(rows),
        "adapter": _resolve_adapter(gateway, event.source),
        "chat_id": _chat_id(event),
        "settings": settings,
        "created": now,
    }
    # Never let the raw image reach the model: the OCR response owns this message.
    event.media_urls = []
    event.media_types = []
    return None


async def _deliver_ocr(job: dict) -> dict:
    """Run the OCR response for a registered image-only job and return the hook result.

    The native typing indicator covers the wait. With a live adapter, the final OCR text is sent
    directly as one bounded message (or only the chunks a long result needs) and the gateway is
    told nothing needs re-sending. Without an adapter, the ordered final messages are joined into
    one ``handled`` reply; the gateway's adapter performs any unavoidable transport split.
    """
    settings = job["settings"]
    doc_id = job.get("doc_id")
    if doc_id is None:
        # The image never became a document. Preserve the ingress error instead of collapsing every
        # cause into the generic copy: a down/disabled integration service is an outage, not a bad
        # photo, and the operator needs the stable code in the local log to fix it.
        error = job.get("ingest_error") or {}
        code = str(error.get("code") or "")
        if code:
            logger.warning("weixin-ocr: image import failed (code=%s)", code)
        reply = INFRASTRUCTURE_MESSAGE if code in _OCR_INFRASTRUCTURE_CODES else FAILED_MESSAGE
        return {"action": "handled", "reply": reply}
    client = IntegrationClient(settings)

    async def fetch_ocr(did: int) -> dict:
        return await asyncio.to_thread(client.get_document_ocr, did)

    adapter = job.get("adapter")
    chat_id = job.get("chat_id") or ""
    if adapter is not None:
        send = _adapter_send(adapter, chat_id, limit=settings.ocr_message_limit)
        if send is not None:
            await run_ocr_response(
                fetch_ocr, doc_id, send=send,
                set_typing=_adapter_typing(adapter, chat_id, "send_typing"),
                stop_typing=_adapter_typing(adapter, chat_id, "stop_typing"),
                poll_interval=settings.ocr_poll_seconds,
                timeout=settings.ocr_timeout_seconds,
                limit=settings.ocr_message_limit,
                send_progress=False,
            )
            return {"action": "handled", "reply": ""}

    collected: list[str] = []

    async def collect(text: str) -> None:
        collected.append(text)

    await run_ocr_response(
        fetch_ocr, doc_id, send=collect, set_typing=None, stop_typing=None,
        poll_interval=settings.ocr_poll_seconds,
        timeout=settings.ocr_timeout_seconds,
        limit=settings.ocr_message_limit,
        send_progress=False,
    )
    return {"action": "handled", "reply": "\n\n".join(collected)}


def _make_pre_llm_call(ctx: Any):
    """Acquire the shared local-model lease once per WeChat turn, before any model inference."""

    def pre_llm_call(**kwargs: Any) -> Optional[dict]:
        platform = str(kwargs.get("platform") or "").strip().lower()
        if platform != "weixin":
            return None
        if str(kwargs.get("parent_session_id") or "").strip():
            return None  # delegated child inherits the parent turn's lease
        settings = load_settings(ctx)
        if not settings.configured or not settings.resource_admission:
            return None
        text = str(kwargs.get("user_message") or "").strip()
        if not text or text.startswith("/"):
            return None
        session_id = str(kwargs.get("session_id") or "").strip()
        if not session_id:
            return None
        owner = f"weixin:{session_id}"[:160]
        client = IntegrationClient(settings)
        with _MODEL_LEASES_LOCK:
            previous = _MODEL_LEASES.pop(session_id, None)
        if previous is not None:
            try:
                client.release_resource(previous[0], previous[1])
            except Exception as exc:  # noqa: BLE001 - stale lease has a TTL
                logger.warning("weixin-resource: stale lease release failed: %s", exc)
        try:
            payload = client.acquire_resource(
                owner, wait_seconds=settings.resource_model_wait_seconds,
                ttl_seconds=settings.resource_lease_ttl_seconds)
        except BridgeError as exc:
            if exc.code in _RESOURCE_BUSY_CODES:
                return {"action": "block", "message": RESOURCE_BUSY_MESSAGE}
            logger.warning("weixin-resource: model lease failed code=%s: %s", exc.code, exc)
            return {"action": "block", "message": RESOURCE_UNAVAILABLE_MESSAGE}
        except Exception as exc:  # noqa: BLE001 - never start a local model uncoordinated
            logger.warning("weixin-resource: model lease request failed: %s", exc)
            return {"action": "block", "message": RESOURCE_UNAVAILABLE_MESSAGE}
        lease_id = str((payload or {}).get("lease_id") or "")
        if not lease_id:
            return {"action": "block", "message": RESOURCE_UNAVAILABLE_MESSAGE}
        with _MODEL_LEASES_LOCK:
            _MODEL_LEASES[session_id] = (lease_id, owner)
        return None

    return pre_llm_call


def _make_post_llm_call(ctx: Any):
    """Release the local-model lease after the turn's tool loop; TTL covers abnormal exits."""

    def post_llm_call(**kwargs: Any) -> None:
        session_id = str(kwargs.get("session_id") or "").strip()
        if not session_id:
            return None
        with _MODEL_LEASES_LOCK:
            lease = _MODEL_LEASES.pop(session_id, None)
        if lease is None:
            return None
        settings = load_settings(ctx)
        if not settings.configured:
            return None
        try:
            IntegrationClient(settings).release_resource(lease[0], lease[1])
        except Exception as exc:  # noqa: BLE001 - backend TTL reclaims a lost release
            logger.warning("weixin-resource: model lease release failed: %s", exc)
        return None

    return post_llm_call


def register(ctx: Any) -> None:
    """Stage attachments before dispatch, OCR-answer image-only photos, and return receipts."""
    pending_receipts = {}
    pending_ocr = {}

    async def reply_after_admission(platform="", message_id=None, text="", **kwargs):
        if platform != "weixin":
            return None
        job = pending_ocr.pop(str(message_id or ""), None)
        if job is not None:
            return await _deliver_ocr(job)
        expiry = pending_receipts.pop((str(message_id or ""), text), 0)
        if expiry > time.monotonic():
            return {"action": "handled", "reply": text}
        return None

    ctx.register_hook("pre_gateway_dispatch", _make_handler(
        ctx, pending_receipts, pending_ocr,
        AdmissionQueue(load_settings(ctx).resource_queue_limit)))
    ctx.register_hook("post_gateway_admission", reply_after_admission)
    ctx.register_hook("pre_llm_call", _make_pre_llm_call(ctx))
    ctx.register_hook("post_llm_call", _make_post_llm_call(ctx))
    # Schema-dump guard first: the first non-empty transform wins, and a tool-schema dump must
    # become the fixed notice rather than survive TTS sanitizing as Chinese description lines.
    register_reply_guard(ctx)
    register_tts_guard(ctx)
    logger.info("enterprise-kb-weixin-bridge: registered gateway/resource hooks")
