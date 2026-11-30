"""Weixin image-only OCR response: ordered bounded delivery of the OCR original text.

This module is the pure, adapter-agnostic half of the OCR response. It never touches the
gateway, the Weixin adapter, real HTTP, or real credentials: delivery and typing are injected
callbacks, so the whole flow is testable with synthetic events and a mocked backend.

Contract
--------
* Only ``photo`` messages with no caption are OCR-answered (detection lives in ``bridge.py``,
  which owns the event shape).
* The OCR original text is read from the authenticated backend's bounded OCR endpoint
  (``GET /api/integration/documents/<id>/ocr``) — never reconstructed from search results.
* The reply is delivered as *ordered, bounded* messages: the OCR text is sent as one final
  message when it fits the transport cap, and split only when it does not. The separate progress
  message is opt-in (``send_progress``) because image-only OCR should not produce a second bubble;
  the native typing indicator still covers the wait.
* ``set_typing`` / ``stop_typing`` model the native typing indicator: typing starts before the
  wait and ``stop_typing`` always runs in cleanup (even on failure).
* The backend's stable ``ocr_status`` is mapped to fixed Chinese copy, so a no-readable-text
  photo/sticker, an invalid/corrupt image and an infrastructure failure read differently.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# Weixin adapter MAX_MESSAGE_LENGTH (runtime/hermes/plugins/weixin/adapter.py) — keep the
# bridge-side split in sync so one message never exceeds the transport limit.
DEFAULT_MESSAGE_LIMIT = 2000
DEFAULT_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_OCR_TIMEOUT_SECONDS = 180.0

PROGRESS_MESSAGE = "正在识别图片文字，请稍候…"

EMPTY_MESSAGE = "图片中没有识别到文字（可能是贴纸或纯图片）。"
INVALID_IMAGE_MESSAGE = "图片无法识别：文件损坏或格式不支持，请重新发送清晰的图片。"
INFRASTRUCTURE_MESSAGE = "图片识别服务暂时不可用，请稍后再试。"
FAILED_MESSAGE = "图片识别失败，请稍后再试。"
UNAVAILABLE_MESSAGE = "已复用较早入库的图片。知识库中可检索该图片的内容，保存 OCR 原文需要补录原图。"
NOT_IMAGE_MESSAGE = "该消息不是可识别的图片。"

# Backend ``ocr_status`` values that end polling (no more waiting).
OCR_STATUS_TERMINAL = frozenset({
    "available", "empty", "invalid_image", "infrastructure",
    "failed", "unavailable", "not_image",
    # Older backends can still return the error-classifier fallback; it is a terminal failure,
    # not something to poll for, otherwise the bridge waits out the whole OCR timeout.
    "other",
})

_FIXED_MESSAGES = {
    "empty": EMPTY_MESSAGE,
    "invalid_image": INVALID_IMAGE_MESSAGE,
    "infrastructure": INFRASTRUCTURE_MESSAGE,
    "failed": FAILED_MESSAGE,
    "other": FAILED_MESSAGE,
    "unavailable": UNAVAILABLE_MESSAGE,
    "not_image": NOT_IMAGE_MESSAGE,
}


def split_bounded(text: str, limit: int = DEFAULT_MESSAGE_LIMIT) -> list[str]:
    """Split *text* into ordered, bounded messages.

    Prefers newline boundaries so a line is never cut mid-way; a single line longer than
    *limit* is hard-split. Every returned chunk is ``<= limit`` characters (counted as code
    points) and is non-empty. Character order is preserved; only the newline that becomes a
    message boundary is dropped, which is natural because each chunk is a separate message.
    """
    text = str(text or "")
    if not text:
        return []
    limit = max(1, int(limit))
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = line if not current else f"{current}\n{line}"
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    return [chunk for chunk in chunks if chunk]


def result_messages(status: str, text: str = "",
                    limit: int = DEFAULT_MESSAGE_LIMIT) -> list[str]:
    """Map a backend ``ocr_status`` to the ordered reply messages (no progress message)."""
    status = (status or "failed").strip()
    if status == "available":
        chunks = split_bounded((text or "").strip(), limit)
        return chunks if chunks else [EMPTY_MESSAGE]
    return [_FIXED_MESSAGES.get(status, FAILED_MESSAGE)]


async def _poll_until_terminal(
    fetch_ocr: Callable[[int], Awaitable[dict]],
    doc_id: int,
    poll_interval: float,
    timeout: float,
) -> dict:
    """Poll ``fetch_ocr(doc_id)`` until a terminal ``ocr_status`` or the timeout elapses.

    A transport/backend failure while polling is classified as ``infrastructure`` (the user
    cannot tell a down backend from a down OCR engine, and neither is their photo's fault).
    """
    deadline = time.monotonic() + max(0.1, float(timeout))
    interval = max(0.05, float(poll_interval))
    while True:
        try:
            payload = await fetch_ocr(doc_id)
        except Exception as exc:  # noqa: BLE001 - backend/network failure, not the user's fault
            logger.warning("weixin-ocr: backend poll failed for doc=%s: %s", doc_id, exc)
            return {"doc_id": doc_id, "ocr_status": "infrastructure", "text": ""}
        status = (payload or {}).get("ocr_status")
        if status in OCR_STATUS_TERMINAL:
            return payload or {"doc_id": doc_id, "ocr_status": "failed", "text": ""}
        if time.monotonic() >= deadline:
            return {"doc_id": doc_id, "ocr_status": "failed", "text": ""}
        await asyncio.sleep(interval)


async def run_ocr_response(
    fetch_ocr: Callable[[int], Awaitable[dict]],
    doc_id: int,
    *,
    send: Callable[[str], Awaitable[Any]],
    set_typing: Optional[Callable[[], Awaitable[Any]]] = None,
    stop_typing: Optional[Callable[[], Awaitable[Any]]] = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    timeout: float = DEFAULT_OCR_TIMEOUT_SECONDS,
    limit: int = DEFAULT_MESSAGE_LIMIT,
    send_progress: bool = False,
) -> list[str]:
    """Run the full OCR response and return the delivered message texts in order.

    Flow: ``set_typing()`` → poll to a terminal status → send the result messages (OCR text
    split into bounded chunks, or fixed Chinese copy) → ``stop_typing()`` always runs in cleanup.
    ``send_progress=True`` is available for callers that want the old separate progress bubble;
    image-only OCR leaves it off so a single final message is the normal result.
    """
    delivered: list[str] = []
    try:
        if set_typing is not None:
            await set_typing()
        if send_progress:
            await send(PROGRESS_MESSAGE)
            delivered.append(PROGRESS_MESSAGE)
        payload = await _poll_until_terminal(fetch_ocr, doc_id, poll_interval, timeout)
        for message in result_messages(payload.get("ocr_status"), payload.get("text") or "",
                                       limit=limit):
            await send(message)
            delivered.append(message)
    finally:
        if stop_typing is not None:
            try:
                await stop_typing()
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask the reply
                logger.warning("weixin-ocr: stop_typing failed: %s", exc)
    return delivered
