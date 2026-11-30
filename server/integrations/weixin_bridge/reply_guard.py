"""Weixin reply guard: a tool-schema dump is never delivered as the answer.

A small local model (Ollama, ``qwen3-vl:8b-instruct``) can answer a document follow-up with
the *tool schema* it was given instead of an answer — typically after a long-lived session
plus a truncated prompt. WeChat cannot edit a sent message, so this guard catches the shape
before delivery and replaces it with a truthful Chinese notice.

Detection is structural, not language-based: the reply must be JSON that parses to a tool
schema (``name`` + ``parameters``/``input_schema``) or to a raw tool call (``name`` +
``arguments``). A reply truncated mid-JSON (the exact Ollama failure) is caught by schema
markers plus a tool name. A normal Chinese answer that happens to contain a JSON snippet is
left untouched.
"""
from __future__ import annotations

import json
import re
from typing import Any

WECHAT_PLATFORM = "weixin"

SAFE_FALLBACK = (
    "抱歉，我这次没能整理出可用的回答。"
    "请稍后再问一次，或把问题说得更具体一些（例如想了解哪一段、哪一项）。"
)

_SCHEMA_KEYS = (
    '"parameters"', '"properties"', '"input_schema"', '"required"',
    '"additionalproperties"', '"arguments"', '"tool_calls"', '"function_call"',
)
_FUNCTION_TYPE_RE = re.compile(r'"type"\s*:\s*"function"')
_TOOL_HINTS = (
    "mcp__enterprise_kb__", "document_status", "document_import",
    "knowledge_search", "chunk_get", "kb_list", "tool_call", "tools",
)
_CALL_ARGUMENT_KEYS = frozenset({"arguments", "tool_calls", "function_call"})
_SCHEMA_MARKER_KEYS = frozenset({
    "parameters", "input_schema", "properties", "required", "additionalproperties",
})


def _json_body(text: str) -> str:
    """The candidate JSON body, un-wrapped from a (possibly truncated) ``` fence."""
    body = str(text or "").strip()
    if body.startswith("```"):
        lines = body.splitlines()
        if lines:
            lines = lines[1:]  # drop the opening fence/language line, closing fence or not
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        body = "\n".join(lines).strip()
    return body


def _is_schema_payload(value: Any) -> bool:
    """True for a parsed tool schema or raw tool call (recursing into wrappers)."""
    if isinstance(value, list):
        return any(_is_schema_payload(item) for item in value)
    if not isinstance(value, dict):
        return False
    keys = {str(key).lower() for key in value}
    if keys & _SCHEMA_MARKER_KEYS:
        return True
    if "name" in keys and (keys & _CALL_ARGUMENT_KEYS):
        return True
    for wrapper in ("function", "tool_calls", "function_call"):
        if wrapper in keys and _is_schema_payload(value.get(wrapper)):
            return True
    return False


def looks_like_tool_schema_dump(text: str) -> bool:
    """True only for a reply that is essentially a tool/function JSON schema or call."""
    body = _json_body(text)
    if not body or body[0] not in "{[":
        return False
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None:
        return _is_schema_payload(parsed)
    # Truncated JSON: no parse, so fall back to several schema markers plus a known tool.
    lowered = body.lower()
    key_hits = sum(1 for key in _SCHEMA_KEYS if key in lowered)
    if _FUNCTION_TYPE_RE.search(lowered):
        key_hits += 1
    if key_hits < 2:
        return False
    return any(hint in lowered for hint in _TOOL_HINTS) or '"name"' in lowered


def sanitize_reply(text: Any) -> str:
    """Replace a schema dump with the fixed notice; return the original text otherwise."""
    original = str(text or "")
    if looks_like_tool_schema_dump(original):
        return SAFE_FALLBACK
    return original


def on_transform_llm_output(response_text: Any = "", platform: str = "", **_kwargs: Any):
    """Final Weixin guard: never send a tool-schema dump to the user."""
    platform_name = str(getattr(platform, "value", platform) or "").strip().lower()
    if platform_name != WECHAT_PLATFORM or not isinstance(response_text, str):
        return None
    if not response_text.strip() or not looks_like_tool_schema_dump(response_text):
        return None
    return SAFE_FALLBACK


def register_reply_guard(ctx: Any) -> None:
    """Register the output guard on the Hermes plugin context."""
    ctx.register_hook("transform_llm_output", on_transform_llm_output)
