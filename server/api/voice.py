"""语音消息接口（T21）。

* ``POST /api/voice/ask``：multipart 上传录音（audio + session_id + kb_id），服务端
  校验/归一化/转写后复用 ``AgentService.stream_answer`` 流式回答；回答完成后为助手
  合成 TTS（可选），并把用户/助手语音都持久化到对应消息上。SSE 事件与文本问答
  一致，另在开头补发一条 ``{"type":"voice","role":"user","text":...}`` 便于前端立即
  展示转写文本。
* ``GET /api/voice/audio/<message_id>``：按消息归属校验所有权后返回语音文件；
  越界、缺失或非本人消息一律 404，不泄露是否存在。
"""
from __future__ import annotations

import json
import os

from flask import Blueprint, Response, g, request, send_from_directory, stream_with_context

from config import Config
from extensions import db
from models import ChatMessage, ChatSession
from services.agent_service import AgentService
from services.chat_state import ChatGenerationRegistry
from services.voice_service import VoiceError, VoiceService
from utils.decorators import login_required
from utils.response import error

voice_bp = Blueprint("voice", __name__)

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _get_own_session(session_id: int):
    """获取属于当前用户的会话。"""
    return ChatSession.query.filter_by(id=session_id, user_id=g.current_user.id).first()


def _parse_event(raw: str) -> dict:
    """解析一条 SSE 字符串（``data: {...}\\n\\n``）为事件字典。"""
    return json.loads(raw[len("data: "):].strip())


def _attach_tts(message_id: int, session_id: int) -> None:
    """为已落库的助手消息合成 TTS 并回写；失败保持纯文本，不影响回答。"""
    assistant = db.session.get(ChatMessage, message_id)
    if assistant is None or assistant.session_id != session_id:
        return
    audio = VoiceService.attach_assistant_audio(assistant.content or "")
    if audio is None:
        return
    assistant.audio_path = audio["path"]
    assistant.audio_mime = audio["mime"]
    assistant.audio_duration_ms = audio["duration_ms"]
    try:
        db.session.commit()
    except Exception:  # noqa: BLE001 会话可能刚被删除
        db.session.rollback()
        VoiceService.delete_audio_file(audio["path"])


def _cleanup_if_orphan(session_id: int, relative_path: str) -> None:
    """如果归一化 WAV 未被任何消息引用（早退/失败），删除以避免孤儿文件。"""
    referenced = (ChatMessage.query
                  .filter_by(session_id=session_id, audio_path=relative_path)
                  .first())
    if referenced is None:
        VoiceService.delete_audio_file(relative_path)


def _voice_stream(session_id: int, transcript: str, delegated, relative_path: str):
    """把转写文本先发出去，再转发文本问答 SSE；done 前合成助手语音。"""
    yield AgentService._sse({"type": "voice", "role": "user", "text": transcript})
    for raw in delegated:
        event = _parse_event(raw)
        if event.get("type") == "done" and event.get("status") == ChatMessage.STATUS_COMPLETED:
            message_id = event.get("message_id")
            if message_id:
                _attach_tts(int(message_id), session_id)
        yield raw
    _cleanup_if_orphan(session_id, relative_path)


@voice_bp.post("/ask")
@login_required
def voice_ask():
    """语音提问：转写后走既有 RAG 问答链路，SSE 返回。"""
    if not VoiceService.enabled():
        return error("语音消息未启用，请在服务端开启 VOICE_ENABLED")
    file = request.files.get("audio")
    if file is None or not getattr(file, "filename", ""):
        return error("请先录制语音")

    session_id = request.form.get("session_id", type=int)
    kb_id = request.form.get("kb_id", type=int)
    session = _get_own_session(session_id or 0)
    if session is None:
        return error("会话不存在")
    if ChatGenerationRegistry.is_generating(session.id):
        return error("该会话正在生成回答，请稍候")

    try:
        prepared = VoiceService.prepare_audio(file)
    except VoiceError as exc:
        return error(str(exc))
    try:
        transcript = VoiceService.transcribe(prepared.wav_path)
    except VoiceError as exc:
        VoiceService.delete_audio_file(prepared.relative_path)
        return error(str(exc))
    if not transcript:
        VoiceService.delete_audio_file(prepared.relative_path)
        return error("未能识别到语音内容，请重新录制")

    user_audio = {
        "path": prepared.relative_path,
        "mime": "audio/wav",
        "duration_ms": prepared.duration_ms,
    }
    delegated = AgentService.stream_answer(
        session.id, transcript, kb_id or None, user_audio=user_audio)
    return Response(
        stream_with_context(
            _voice_stream(session.id, transcript, delegated, prepared.relative_path)),
        mimetype="text/event-stream",
        headers=_SSE_HEADERS,
    )


@voice_bp.get("/audio/<int:message_id>")
@login_required
def get_audio(message_id):
    """按所有权返回语音文件；非本人消息或越界路径一律 404。"""
    message = db.session.get(ChatMessage, message_id)
    if message is None or not message.audio_path:
        return error("语音不存在", code=404, http_status=404)
    session = db.session.get(ChatSession, message.session_id)
    if session is None or session.user_id != g.current_user.id:
        return error("语音不存在", code=404, http_status=404)

    root = os.path.realpath(Config.VOICE_DIR)
    try:
        candidate = os.path.realpath(os.path.join(root, message.audio_path))
    except (OSError, ValueError):
        return error("语音不存在", code=404, http_status=404)
    if os.path.commonpath([root, candidate]) != root or not os.path.isfile(candidate):
        return error("语音不存在", code=404, http_status=404)
    mimetype = message.audio_mime or None
    return send_from_directory(root, os.path.relpath(candidate, root),
                               mimetype=mimetype, conditional=True)
