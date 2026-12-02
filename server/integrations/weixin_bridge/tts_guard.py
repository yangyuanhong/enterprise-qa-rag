"""Weixin TTS reply guard: keep replies in text and never surface tool internals.

The 2026-11-29 20:47 Weixin turn (session ``20261129_052215_c8a1c2eb``) called
``text_to_speech`` for a Chinese voice transcript.  Edge TTS used its English
default voice (``en-US-AriaNeural``) and raised ``NoAudioReceived`` for the
Chinese text; the model then sent a 1011-character English troubleshooting
message quoting ``text``/``output_path``/``speed``/``instructions`` to the user.

The 2026-11-30 10:43 turn in the same session found the second failure mode:
Edge TTS *succeeded*, but the model copied the tool's success JSON into its
reply (Windows ``file_path``, ``provider``, ``delivery_profile``, byte limits)
instead of telling the user the voice was attached.  The gateway still found
the tool's ``MEDIA:`` tag, so this guard now owns the hand-off deterministically:

* ``pre_llm_call`` records the turn's user text and injects a one-turn Chinese
  reminder.  An empty/internal continuation call never erases the latest
  explicit voice request; a genuinely newer user message replaces it.
* ``pre_tool_call`` blocks a spontaneous ``text_to_speech`` call when the user
  did not explicitly ask for voice, returning a Chinese directive as the tool
  result so the model answers in text instead.
* ``transform_tool_result`` records a successful audio path, strips the
  path/provider/limit fields from the model's view, and returns a short Chinese
  instruction plus the ``MEDIA:`` protocol tag the gateway's own media
  auto-append understands (so a different output guard cannot drop the file).
* ``transform_llm_output`` is the last line of defence: it strips TTS internals,
  keeps any useful Chinese prose (or restores the spoken text when the model
  lost it), and appends exactly one ``MEDIA:<path>`` tag for the recorded file.
  A missing/unreadable file becomes a truthful Chinese notice instead of a
  claim that an attachment was sent.  WeChat cannot edit messages, so the
  adapter delivers the final text only; no stream-hold is needed here.

The 2026-12-01 22:53 turn in the same session found the third shape: the final
reply was only the progress promise ``好的，我为您合成语音。请稍等片刻。`` and
the model never called ``text_to_speech`` (the gateway log records
``text_response(finish_reason=stop)``, not an interim commentary).  A
progress-only reply is not an answer, so ``transform_llm_output`` replaces it
with the truthful text/attachment outcome; a reply that also carries the poem
or any other substantive prose is left alone.

The guard never logs user text, never logs the local audio path, and never
touches non-Weixin sessions.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

WECHAT_PLATFORM = "weixin"
VOICE_TOOL = "text_to_speech"

_STATE_TTL_SECONDS = 3600.0
_MAX_STATES = 512
_MAX_SPOKEN_CHARS = 800

SAFE_TTS_FALLBACK = "语音回复暂时不可用，我先用文字回复。你的消息我已经收到，请继续用文字提问。"

_BLOCK_MESSAGE = (
    "用户没有要求语音回复。请直接用简体中文文字回答用户；"
    "不要提及本提示、工具名、参数或错误。"
)
_TOOL_FAILURE_INSTRUCTION = (
    "语音合成暂不可用。请直接用简体中文文字回答用户，"
    "不要提及工具名、参数、输出路径、错误码或调试步骤。"
)
_TOOL_SUCCESS_INSTRUCTION = (
    "语音已生成，会作为附件发送给用户。请用简体中文简短说明已发送；"
    "不要提及文件路径、提供商、参数、文件大小或调试信息。"
)

_TURN_CONTEXT = (
    "【微信语音回复规则】除非用户本条消息明确要求“语音/朗读/说出来/发语音”，否则不要主动发起"
    "语音合成；直接以简体中文文字回答。语音合成成功时，不要在回答里粘贴工具返回的路径、提供商、"
    "文件大小或参数；语音附件由系统发送，你只需用简体中文简短说明。不要只回复“好的，我为您合成"
    "语音，请稍等片刻”之类的进度句；需要语音就直接调用 text_to_speech。语音合成失败时不要把工具名、"
    "参数、输出路径、错误码或调试步骤发给用户，改用简体中文文字回答。"
)

# Strong evidence of an internal TTS failure, not a user-facing answer.
_STRONG_LEAK_MARKERS = (
    "noaudioreceived",
    "tts chunk",
    "tts generation failed",
    "tts_tool",
    "edge_tts",
    "voice-design guidance",
)
# The success payload's own field names. A single one can appear in a normal
# English answer, so metadata detection also requires an audio path or two hits.
_METADATA_STRONG_MARKERS = (
    "delivery profile",
    "delivery_file_count",
    "voice_compatible",
    "target file size",
    "max file size",
    "combined_chunks",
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
_METADATA_WEAK_MARKERS = ("file_path", "file path", "provider", "chunk_count")
_INTERNAL_LINE_MARKERS = (_STRONG_LEAK_MARKERS + _METADATA_STRONG_MARKERS
                          + _WEAK_LEAK_MARKERS + _METADATA_WEAK_MARKERS)
_GUARD_ECHO_MARKERS = ("用户没有要求语音回复", "不要提及本提示")

# A progress-only reply promises audio instead of answering: the 2026-12-01
# 22:53 Weixin turn ended with "好的，我为您合成语音。请稍等片刻。" as its final
# text and never called the tool, so the user got neither an answer nor audio.
# These patterns run only on the whole final reply; a poem/answer line keeps it
# from matching.
_TTS_PROGRESS_ACTION_RE = re.compile(
    r"(?:为|给)(?:你|您)?[^，。！？\n]{0,6}?(?:合成|生成|制作|转换|处理)[^，。！？\n]{0,4}?(?:语音|音频)"
    r"|(?:正在|马上|立刻|即刻|这就)?(?:合成|生成|制作|转换|处理)(?:一段|一个)?(?:语音|音频)"
    r"|(?:语音|音频)(?:正在|马上|已经|已)?(?:合成|生成|制作|转换|处理)"
)
_TTS_PROGRESS_WAIT_RE = re.compile(
    r"请稍等|请稍候|稍等片刻|稍等一下|等一下|稍等|稍候|等待片刻|片刻|一会儿|马上就好|马上|立刻|即刻|这就"
)
_TTS_PROGRESS_FILLER_RE = re.compile(
    r"^\s*(?:(?:好的|好|嗯|收到|没问题|可以|行|ok|okay|我|这边|先|就|来|啦|呀|哦|啊|呢"
    r"|正在|已经|已|这|马上|立刻|即刻)[，,。.!！、\s]*)+",
    re.IGNORECASE,
)

_AUDIO_EXTENSIONS = frozenset({
    ".mp3", ".wav", ".m4a", ".ogg", ".opus", ".flac", ".aac", ".amr", ".silk",
})
_AUDIO_PATH_RE = re.compile(r"\.(?:mp3|wav|m4a|ogg|opus|flac|aac|amr|silk)\b", re.IGNORECASE)
_MEDIA_TAG_RE = re.compile(r"MEDIA:([^\r\n]+)", re.IGNORECASE)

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
    turn_id: str = ""
    explicit_voice: bool = False
    tts_text: str = ""
    tts_paths: tuple[str, ...] = ()
    tts_ok: bool = False
    tts_failed: bool = False
    tts_emitted: bool = False


_STATES: dict[str, _TurnState] = {}


def reset_state() -> None:
    """Clear the in-process turn cache (tests and gateway reloads)."""
    _STATES.clear()


def _platform_value(value: Any) -> str:
    platform = getattr(value, "value", value)
    return str(platform or "").strip().lower()


def _same_turn(state: _TurnState, turn_id: str) -> bool:
    """False only when both sides carry different non-empty turn ids.

    Older callers/tests may omit ``turn_id``; in that case the session-scoped
    state is still the best available turn identity.
    """
    requested = str(turn_id or "").strip()
    return not (state.turn_id and requested and state.turn_id != requested)


def _remember(session_id: str, platform: str, user_message: str,
              turn_id: str = "") -> None:
    key = str(session_id or "").strip()
    if not key:
        return
    now = time.monotonic()
    for expired in [k for k, v in _STATES.items() if now - v.updated_at > _STATE_TTL_SECONDS]:
        _STATES.pop(expired, None)

    message = str(user_message or "").strip()
    turn = str(turn_id or "").strip()
    existing = _STATES.get(key)
    # A same-turn empty/internal continuation must not erase the latest explicit
    # user intent (and any audio path already recorded for this turn).
    if (existing is not None and existing.platform == platform
            and _same_turn(existing, turn)
            and (not message or (existing.user_message == message
                                 and (not turn or not existing.turn_id or existing.turn_id == turn)))):
        existing.updated_at = now
        if turn:
            existing.turn_id = turn
        return

    if len(_STATES) >= _MAX_STATES:
        oldest = min(_STATES, key=lambda k: _STATES[k].updated_at)
        _STATES.pop(oldest, None)
    _STATES[key] = _TurnState(
        platform=platform,
        user_message=message,
        updated_at=now,
        turn_id=turn,
        explicit_voice=explicit_voice_request(message),
    )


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


def _looks_like_tts_metadata(text: str) -> bool:
    """True for the tool's success JSON copied into prose (path/provider/limits)."""
    lowered = str(text or "").lower()
    if not lowered:
        return False
    strong_hits = sum(1 for marker in _METADATA_STRONG_MARKERS if marker in lowered)
    if not strong_hits:
        return False
    # The success payload always names an audio file. Without one, require two
    # independent field names so a normal "delivery profile" answer is untouched.
    if _AUDIO_PATH_RE.search(lowered):
        return True
    if len(_CJK_RE.findall(lowered)) >= 6:
        return False
    return strong_hits >= 2


def looks_like_internal_tts_error(text: str) -> bool:
    """True for an English TTS failure/troubleshooting dump, not a normal answer."""
    lowered = str(text or "").lower()
    if not lowered:
        return False
    if _looks_like_tts_metadata(lowered):
        return True
    if any(marker in lowered for marker in _STRONG_LEAK_MARKERS):
        return True
    hits = sum(1 for marker in _WEAK_LEAK_MARKERS if marker in lowered)
    return hits >= 2


def looks_like_tts_progress(text: str) -> bool:
    """True only for a short promise to synthesize audio, not a useful answer.

    The gateway delivers the model's final text verbatim, so the exact incident
    ("好的，我为您合成语音。请稍等片刻。") must be recognized as a whole reply.
    Removing the action/wait phrases must leave nothing substantive; a poem,
    an explanation, or any other answer content makes this return False.
    """
    raw = " ".join(str(text or "").split()).strip()
    if not raw or len(raw) > 60:
        return False
    if not _TTS_PROGRESS_ACTION_RE.search(raw) or not _TTS_PROGRESS_WAIT_RE.search(raw):
        return False
    if not any(marker in raw for marker in ("你", "您", "我", "请稍")):
        return False
    remainder = raw
    for _ in range(8):
        reduced = _TTS_PROGRESS_ACTION_RE.sub("", remainder)
        reduced = _TTS_PROGRESS_WAIT_RE.sub("", reduced)
        reduced = _TTS_PROGRESS_FILLER_RE.sub("", reduced)
        reduced = re.sub(r"[\s，,。.!！、：:；;…~～\"'“”‘’()（）\[\]【】-]", "", reduced)
        if reduced == remainder:
            break
        remainder = reduced
    return len(_CJK_RE.findall(remainder)) <= 1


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


def _payload_dict(result: Any) -> Optional[dict]:
    if isinstance(result, dict):
        return result
    if not isinstance(result, str):
        return None
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _audio_paths(payload: dict) -> tuple[str, ...]:
    """Existing audio files named by a successful TTS payload, in stable order."""
    raw_paths: list[str] = []
    for key in ("file_path", "path", "audio_path"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            raw_paths.append(value)
    for key in ("file_paths", "paths", "audio_paths"):
        value = payload.get(key)
        if isinstance(value, (list, tuple)):
            raw_paths.extend(item for item in value if isinstance(item, str) and item.strip())
    media_tag = payload.get("media_tag")
    if isinstance(media_tag, str):
        for match in _MEDIA_TAG_RE.finditer(media_tag):
            raw_paths.append(match.group(1))

    paths: list[str] = []
    for raw in raw_paths:
        candidate = str(raw).strip().strip("\"'").strip()
        if candidate.lower().startswith("media:"):
            candidate = candidate[6:].strip()
        candidate = candidate.rstrip(" \t,}").strip()
        if not candidate:
            continue
        if Path(candidate).suffix.lower() not in _AUDIO_EXTENSIONS:
            continue
        if not os.path.isfile(candidate):
            continue
        if candidate not in paths:
            paths.append(candidate)
    return tuple(paths)


def _speech_excerpt(text: str) -> str:
    spoken = " ".join(str(text or "").split()).strip()
    if len(spoken) > _MAX_SPOKEN_CHARS:
        spoken = spoken[:_MAX_SPOKEN_CHARS].rstrip() + "…"
    return spoken


def _voice_confirmation(state: _TurnState) -> str:
    """User-facing receipt that does not expose a path or tool metadata."""
    lead = "已按你的要求生成语音，语音就在这条消息的附件里。"
    spoken = _speech_excerpt(state.tts_text)
    return f"{lead}\n\n{spoken}" if spoken else lead


def _voice_failure_text(state: _TurnState) -> str:
    """Truthful failure copy; keeps the requested content when it is known."""
    spoken = _speech_excerpt(state.tts_text)
    if spoken:
        return f"语音附件暂时不可用，先把刚才要朗读的内容用文字发给你：\n\n{spoken}"
    return SAFE_TTS_FALLBACK


def _with_media_tag(text: str, paths: tuple[str, ...]) -> str:
    result = str(text or "").rstrip()
    for path in paths:
        tag = f"MEDIA:{path}"
        if tag not in result:
            result = f"{result}\n{tag}".strip()
    return result


def _success_instruction(paths: tuple[str, ...] = ()) -> str:
    """A path-free instruction, plus the protocol tag the gateway's own media
    auto-append understands if another output transform wins first."""
    payload: dict[str, Any] = {"success": True, "instruction": _TOOL_SUCCESS_INSTRUCTION}
    if paths:
        payload["media_tag"] = f"MEDIA:{paths[0]}"
        if len(paths) > 1:
            payload["media_tags"] = [f"MEDIA:{path}" for path in paths]
    return json.dumps(payload, ensure_ascii=False)


def on_pre_llm_call(session_id: str = "", platform: str = "", user_message: Any = "",
                    turn_id: str = "", **_kwargs: Any) -> Optional[dict]:
    """Record the Weixin turn and inject the one-turn Chinese reply rule."""
    if _platform_value(platform) != WECHAT_PLATFORM:
        return None
    _remember(session_id, platform, str(user_message or ""), turn_id)
    return {"context": _TURN_CONTEXT}


def _wrapped_voice_text(args: Any) -> Optional[str]:
    """Text of a ``tool_call`` wrapper whose every target is ``text_to_speech``.

    Hermes' progressive-disclosure bridge calls the real tool with the hook skipped,
    so the wrapper itself must be checked here; otherwise a spontaneous TTS call
    could bypass the explicit-request gate.
    """
    if not isinstance(args, dict):
        return None
    raw = args.get("calls")
    entries = raw if isinstance(raw, list) else [args] if "name" in args else []
    if not entries:
        return None
    texts: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            return None
        if entry["name"] != VOICE_TOOL:
            continue  # a mixed batch still carries a TTS intent; gate it here
        value = entry.get("arguments")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                return None
        texts.append(str(value.get("text") or "").strip() if isinstance(value, dict) else "")
    return texts[0] if texts else None


def on_pre_tool_call(tool_name: str = "", args: Optional[dict] = None, session_id: str = "",
                     turn_id: str = "", **_kwargs: Any) -> Optional[dict]:
    """Block spontaneous Weixin TTS; explicit voice requests still pass through."""
    wrapped_text = _wrapped_voice_text(args) if tool_name == "tool_call" else None
    if tool_name != VOICE_TOOL and wrapped_text is None:
        return None
    state = _state_for(session_id)
    if state is None or state.platform != WECHAT_PLATFORM or not _same_turn(state, turn_id):
        return {"action": "block", "message": _BLOCK_MESSAGE} if wrapped_text is not None else None
    if not state.user_message.strip() or state.explicit_voice:
        if state.explicit_voice:
            state.tts_text = (wrapped_text if wrapped_text is not None
                              else str((args or {}).get("text") or "")).strip()
            state.tts_paths = ()
            state.tts_ok = False
            state.tts_failed = False
            state.tts_emitted = False
        return None
    return {"action": "block", "message": _BLOCK_MESSAGE}


def on_transform_tool_result(tool_name: str = "", result: Any = None, status: str = "",
                             session_id: str = "", turn_id: str = "", args: Optional[dict] = None,
                             **_kwargs: Any) -> Optional[str]:
    """Record a successful audio path and hide all TTS internals from the model."""
    if tool_name != VOICE_TOOL:
        return None
    state = _state_for(session_id)
    if state is None or state.platform != WECHAT_PLATFORM or not _same_turn(state, turn_id):
        return None
    if status != "error" and not _result_is_failure(result):
        payload = _payload_dict(result)
        paths = _audio_paths(payload or {})
        if paths and state.explicit_voice:
            if not state.tts_text:
                state.tts_text = str((args or {}).get("text") or "").strip()
            state.tts_paths = paths
            state.tts_ok = True
            state.tts_failed = False
            state.tts_emitted = False
            logger.info("weixin-tts: recorded %d audio file(s) for delivery", len(paths))
            return _success_instruction(paths)
        if paths:
            # The call was allowed without a recorded explicit request (e.g. the
            # plugin loaded mid-turn).  Still keep the path/metadata out of the
            # model's context; without a recorded intent we do not auto-attach.
            return _success_instruction()
        if state.explicit_voice:
            # A "success" with no readable audio file is still a failure for the user.
            state.tts_ok = False
            state.tts_failed = True
            state.tts_paths = ()
            return json.dumps({"success": False, "error": "voice_unavailable",
                               "instruction": _TOOL_FAILURE_INSTRUCTION}, ensure_ascii=False)
        return None
    state.tts_ok = False
    state.tts_failed = True
    state.tts_paths = ()
    return json.dumps({"success": False, "error": "voice_unavailable",
                       "instruction": _TOOL_FAILURE_INSTRUCTION}, ensure_ascii=False)


def on_transform_llm_output(response_text: Any = "", platform: str = "", session_id: str = "",
                            turn_id: str = "", **_kwargs: Any) -> Optional[str]:
    """Strip TTS internals, restore the latest intent, and emit the attachment once."""
    if _platform_value(platform) != WECHAT_PLATFORM or not isinstance(response_text, str):
        return None
    text = response_text
    state = _state_for(session_id)
    active = state is not None and state.platform == WECHAT_PLATFORM and _same_turn(state, turn_id)
    leaked = (looks_like_internal_tts_error(text)
              or any(marker in text for marker in _GUARD_ECHO_MARKERS))
    progress_only = looks_like_tts_progress(text)

    if not active:
        if progress_only:
            return SAFE_TTS_FALLBACK
        return sanitize_tts_reply(text) if leaked else None
    if state.tts_failed:
        if leaked or not text.strip() or progress_only:
            return _voice_failure_text(state)
        return None
    if not state.tts_ok:
        if progress_only:
            return _voice_failure_text(state)
        return sanitize_tts_reply(text) if (leaked and text.strip()) else None

    paths = _audio_paths({"file_paths": list(state.tts_paths)})
    if not paths:
        state.tts_ok = False
        state.tts_failed = True
        logger.warning("weixin-tts: recorded audio file(s) are no longer readable; text fallback")
        if leaked or not text.strip() or progress_only:
            return _voice_failure_text(state)
        return None

    if leaked or not text.strip() or progress_only:
        candidate = _chinese_lines(text)
        if (not progress_only
                and len(_CJK_RE.findall(candidate)) >= 6
                and not looks_like_internal_tts_error(candidate)):
            body = candidate
        else:
            body = _voice_confirmation(state)
    else:
        body = text

    if not state.tts_emitted:
        body = _with_media_tag(body, paths)
        state.tts_emitted = True
        logger.info("weixin-tts: emitted %d audio attachment(s) with sanitized reply", len(paths))
    return body


def register_tts_guard(ctx: Any) -> None:
    """Register the four guard hooks on the Hermes plugin context."""
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("transform_tool_result", on_transform_tool_result)
    ctx.register_hook("transform_llm_output", on_transform_llm_output)
