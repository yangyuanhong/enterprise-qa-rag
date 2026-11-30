"""Weixin TTS reply guard: keep replies in text and never surface tool internals.

The 2026-11-29 20:47 Weixin turn (session ``20261129_052215_c8a1c2eb``) called
``text_to_speech`` for a Chinese voice transcript.  Edge TTS used its English
default voice (``en-US-AriaNeural``) and raised ``NoAudioReceived`` for the
Chinese text; the model then sent a 1011-character English troubleshooting
message quoting ``text``/``output_path``/``speed``/``instructions`` to the user.

This guard is deliberately narrow and Weixin-only:

* ``pre_llm_call`` records the turn's user text and injects a one-turn Chinese
  reminder.  Long-lived gateway sessions keep the system prompt they were
  created with, so a SOUL.md rule added later is not necessarily active there.
* ``pre_tool_call`` blocks a spontaneous ``text_to_speech`` call when the user
  did not explicitly ask for voice, returning a Chinese directive as the tool
  result so the model answers in text instead.
* ``transform_tool_result`` replaces a raw TTS error with a Chinese, user-safe
  instruction.
* ``transform_llm_output`` is the last line of defence: if a reply still leaks
  TTS internals it keeps any useful Chinese prose and otherwise returns a short
  Chinese fallback.  WeChat cannot edit messages, so the adapter delivers the
  final text only; no stream-hold is needed here.

The guard never logs user text and never touches non-Weixin sessions.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

WECHAT_PLATFORM = "weixin"
VOICE_TOOL = "text_to_speech"

_STATE_TTL_SECONDS = 3600.0
_MAX_STATES = 512

SAFE_TTS_FALLBACK = "语音回复暂时不可用，我先用文字回复。你的消息我已经收到，请继续用文字提问。"

_BLOCK_MESSAGE = (
    "用户没有要求语音回复。请直接用简体中文文字回答用户；"
    "不要提及本提示、工具名、参数或错误。"
)
_TOOL_FAILURE_INSTRUCTION = (
    "语音合成暂不可用。请直接用简体中文文字回答用户，"
    "不要提及工具名、参数、输出路径、错误码或调试步骤。"
)

_TURN_CONTEXT = (
    "【微信语音回复规则】除非用户本条消息明确要求“语音/朗读/说出来/发语音”，否则不要主动发起"
    "语音合成；直接以简体中文文字回答。语音合成失败时不要把工具名、参数、输出路径、错误码或"
    "调试步骤发给用户，改用简体中文文字回答。"
)

# Strong evidence of an internal TTS failure, not a user-facing Chinese answer.
_STRONG_LEAK_MARKERS = (
    "noaudioreceived",
    "tts chunk",
    "tts generation failed",
    "tts_tool",
    "edge_tts",
    "voice-design guidance",
)
# Weak markers only count together: a normal answer about TTS may mention one.
_WEAK_LEAK_MARKERS = (
    "text_to_speech",
    "output_path",
    "speed",
    "instructions",
    "provider configuration",
    "verify that your parameters",
)
_INTERNAL_LINE_MARKERS = _STRONG_LEAK_MARKERS + _WEAK_LEAK_MARKERS
_GUARD_ECHO_MARKERS = ("用户没有要求语音回复", "不要提及本提示")

_VOICE_MARKERS = (
    "语音", "朗读", "读出来", "读一下", "读给我听", "念一下", "念给", "念给我听",
    "说出来", "说给我听", "用声音", "发语音", "语音回复", "语音说", "唱一下", "唱给",
    "音频", "录音", "生成语音", "语音文件",
    "voice", "speak", "say it", "read aloud", "read it out", "text to speech", "tts",
    "audio reply", "voice reply",
)
_NEGATIVE_VOICE_MARKERS = (
    "不要语音", "别发语音", "不用语音", "不要朗读", "别朗读", "不用朗读",
    "不要用语音", "别用语音", "文字就行", "用文字", "不要念", "别念",
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s*")


@dataclass
class _TurnState:
    platform: str
    user_message: str
    updated_at: float


_STATES: dict[str, _TurnState] = {}


def reset_state() -> None:
    """Clear the in-process turn cache (tests and gateway reloads)."""
    _STATES.clear()


def _platform_value(value: Any) -> str:
    platform = getattr(value, "value", value)
    return str(platform or "").strip().lower()


def _remember(session_id: str, platform: str, user_message: str) -> None:
    key = str(session_id or "").strip()
    if not key:
        return
    now = time.monotonic()
    for expired in [k for k, v in _STATES.items() if now - v.updated_at > _STATE_TTL_SECONDS]:
        _STATES.pop(expired, None)
    if len(_STATES) >= _MAX_STATES:
        oldest = min(_STATES, key=lambda k: _STATES[k].updated_at)
        _STATES.pop(oldest, None)
    _STATES[key] = _TurnState(platform=_platform_value(platform),
                              user_message=str(user_message or ""), updated_at=now)


def _state_for(session_id: str) -> Optional[_TurnState]:
    key = str(session_id or "").strip()
    state = _STATES.get(key)
    if state is None:
        return None
    if time.monotonic() - state.updated_at > _STATE_TTL_SECONDS:
        _STATES.pop(key, None)
        return None
    return state


def explicit_voice_request(text: str) -> bool:
    """True only when the user's own message asks for a spoken reply."""
    lowered = str(text or "").strip().lower()
    if not lowered:
        return False
    if any(marker in lowered for marker in _NEGATIVE_VOICE_MARKERS):
        return False
    return any(marker in lowered for marker in _VOICE_MARKERS)


def looks_like_internal_tts_error(text: str) -> bool:
    """True for an English TTS failure/troubleshooting dump, not a normal answer."""
    lowered = str(text or "").lower()
    if not lowered:
        return False
    if any(marker in lowered for marker in _STRONG_LEAK_MARKERS):
        return True
    hits = sum(1 for marker in _WEAK_LEAK_MARKERS if marker in lowered)
    return hits >= 2


def _chinese_lines(text: str) -> str:
    lines: list[str] = []
    for raw_line in str(text or "").splitlines():
        low = raw_line.lower()
        if any(marker in low for marker in _INTERNAL_LINE_MARKERS):
            continue
        if not _CJK_RE.search(raw_line):
            continue
        line = _LIST_PREFIX_RE.sub("", raw_line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def sanitize_tts_reply(text: str) -> str:
    """Keep useful Chinese prose, drop TTS troubleshooting, or return the fallback."""
    if not looks_like_internal_tts_error(text) and not any(
            marker in str(text or "") for marker in _GUARD_ECHO_MARKERS):
        return str(text or "")
    candidate = _chinese_lines(text)
    if len(_CJK_RE.findall(candidate)) >= 6 and not looks_like_internal_tts_error(candidate):
        return candidate
    return SAFE_TTS_FALLBACK


def _result_is_failure(result: Any) -> bool:
    if isinstance(result, dict):
        return result.get("success") is False or bool(result.get("error"))
    if not isinstance(result, str):
        return False
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        return parsed.get("success") is False or bool(parsed.get("error"))
    lowered = result.lower()
    return "error" in lowered or "failed" in lowered


def on_pre_llm_call(session_id: str = "", platform: str = "", user_message: Any = "", **_kwargs: Any) -> Optional[dict]:
    """Record the Weixin turn and inject the one-turn Chinese reply rule."""
    if _platform_value(platform) != WECHAT_PLATFORM:
        return None
    _remember(session_id, platform, str(user_message or ""))
    return {"context": _TURN_CONTEXT}


def on_pre_tool_call(tool_name: str = "", args: Optional[dict] = None, session_id: str = "",
                     **_kwargs: Any) -> Optional[dict]:
    """Block spontaneous Weixin TTS; explicit voice requests still pass through."""
    if tool_name != VOICE_TOOL:
        return None
    state = _state_for(session_id)
    if state is None or state.platform != WECHAT_PLATFORM:
        return None
    if not state.user_message.strip() or explicit_voice_request(state.user_message):
        return None
    return {"action": "block", "message": _BLOCK_MESSAGE}


def on_transform_tool_result(tool_name: str = "", result: Any = None, status: str = "",
                             session_id: str = "", **_kwargs: Any) -> Optional[str]:
    """Replace a raw TTS failure with a Chinese, user-safe directive."""
    if tool_name != VOICE_TOOL:
        return None
    state = _state_for(session_id)
    if state is None or state.platform != WECHAT_PLATFORM:
        return None
    if status != "error" and not _result_is_failure(result):
        return None
    return json.dumps({"success": False, "error": "voice_unavailable",
                       "instruction": _TOOL_FAILURE_INSTRUCTION}, ensure_ascii=False)


def on_transform_llm_output(response_text: Any = "", platform: str = "", **_kwargs: Any) -> Optional[str]:
    """Strip TTS internals from a Weixin final reply; fall back to a Chinese notice."""
    if _platform_value(platform) != WECHAT_PLATFORM or not isinstance(response_text, str):
        return None
    if not response_text.strip():
        return None
    if not looks_like_internal_tts_error(response_text) and not any(
            marker in response_text for marker in _GUARD_ECHO_MARKERS):
        return None
    return sanitize_tts_reply(response_text)


def register_tts_guard(ctx: Any) -> None:
    """Register the four guard hooks on the Hermes plugin context."""
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("transform_tool_result", on_transform_tool_result)
    ctx.register_hook("transform_llm_output", on_transform_llm_output)
