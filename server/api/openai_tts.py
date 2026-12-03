"""OpenAI 兼容的豆包语音合成路由：``POST /v1/audio/speech``。

WeChatAgent 的 speech-synthesis 1.7.1 自定义 API 默认在基础地址后追加
``/audio/speech``，因此蓝图在应用根上以 ``/v1`` 前缀注册，而不是放在
``/api`` 下。鉴权、回环 peer、字段和大小/时间边界全部在
``services.doubao_tts`` 内完成；本模块只把结果映射成 OpenAI 风格响应。
"""
from __future__ import annotations

import logging

from flask import Blueprint, Response, jsonify, request

from services.doubao_tts import DoubaoTtsError, DoubaoTtsService

logger = logging.getLogger(__name__)

openai_tts_bp = Blueprint("openai_tts", __name__)


def _error_type(status: int) -> str:
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


def _error_response(exc: DoubaoTtsError) -> Response:
    """OpenAI 风格错误体；只包含安全 message/code，不含上游正文。"""
    response = jsonify({
        "error": {
            "message": exc.message,
            "type": _error_type(exc.status),
            "param": None,
            "code": exc.code,
        }
    })
    response.status_code = exc.status
    response.headers["Cache-Control"] = "no-store"
    if exc.status == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    return response


@openai_tts_bp.post("/audio/speech")
def create_speech():
    """把 OpenAI 语音请求转成豆包 3.0 streaming 请求并返回音频。"""
    try:
        DoubaoTtsService.verify_local_request(request)
        body = DoubaoTtsService.read_request_json(request)
        speech = DoubaoTtsService.validate(body)
        upstream_audio = DoubaoTtsService.synthesize(speech)
        audio, mimetype = DoubaoTtsService.convert_audio(
            upstream_audio, speech.response_format)
    except DoubaoTtsError as exc:
        if exc.status >= 500:
            logger.warning(
                "doubao_tts request failed: status=%s code=%s",
                exc.status, exc.code)
        return _error_response(exc)
    except Exception:  # noqa: BLE001 统一兜底，响应不泄露内部细节
        logger.exception("doubao_tts unexpected failure")
        return _error_response(DoubaoTtsError(
            "Speech synthesis failed.", 502, "internal_error"))

    response = Response(audio, status=200, mimetype=mimetype)
    response.headers["Content-Length"] = str(len(audio))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Disposition"] = (
        f'inline; filename="speech.{speech.response_format}"')
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
