"""豆包语音合成 3.0（Volcengine seed TTS）服务。

只服务 WeChatAgent ``speech-synthesis 1.7.1`` 的自定义 OpenAI 兼容
``POST /v1/audio/speech``：固定官方上游、专用本地令牌、回环 peer、请求/响应
上限和脱敏错误。上游协议依据已实测脚本
``brainstorming/tools/tts/volc30_say.py``：

* ``POST https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice}/streaming``
* ``X-Api-Key`` + ``X-Api-Resource-Id: volc.seedtts3.default``
* ``text`` 在顶层；返回 SSE ``data: {"audio": "<base64>"}`` 或逐行 JSON。
* 即使请求 pcm，上游实际可能返回 MP3；一律按字节魔数判断，不盲信请求参数。

本模块不发起任何真实请求；调用方负责在测试中 mock ``_open_upstream``。
"""
from __future__ import annotations

import base64
import binascii
import hmac
import io
import ipaddress
import json
import logging
import math
import os
import re
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass

from werkzeug.exceptions import RequestEntityTooLarge

from config import Config

logger = logging.getLogger(__name__)

MODEL = "doubao-tts-3.0"
UPSTREAM_HOST = "https://voice.cn-beijing.volces.com"
UPSTREAM_PATH = "/api/v3/text-to-speech/{voice}/streaming"
RESOURCE_ID = "volc.seedtts3.default"
DEFAULT_LANGUAGE = "zh"
UPSTREAM_SAMPLE_RATE = 24000
# speech-synthesis 1.7.1 的 WAV 播放契约：16 kHz、单声道、16-bit PCM。
# 输出容器统一由 wave 模块生成，避免 ffmpeg 写 pipe 时留下 0xFFFFFFFF 长度。
WAV_SAMPLE_RATE = 16000
WAV_CHANNELS = 1
WAV_SAMPLE_WIDTH = 2
SUPPORTED_FORMATS = ("mp3", "wav")
_MIME = {"mp3": "audio/mpeg", "wav": "audio/wav"}
_MIN_SPEED = 0.5
_MAX_SPEED = 2.0
# 只允许安全字符；URL 构建时还会整体 percent-encode，避免路径穿越。
_VOICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_RAW_BASE64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")


class DoubaoTtsError(Exception):
    """可安全返回给调用方的错误；message 不含密钥或上游响应正文。"""

    def __init__(self, message: str, status: int = 502,
                 code: str = "upstream_error") -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


@dataclass(frozen=True)
class SpeechRequest:
    """校验后的 OpenAI 语音请求。"""

    text: str
    voice: str
    response_format: str
    speed: float


def _fail(message: str, status: int = 502,
          code: str = "upstream_error") -> None:
    raise DoubaoTtsError(message, status, code)


def _safe_code(value: object) -> str:
    """把上游错误码收敛成可安全写日志的短串，绝不记录 message/body。"""
    if value is None:
        return "unknown"
    text = str(value)[:80]
    cleaned = "".join(
        char if (char.isalnum() or char in "._-") else "?" for char in text)
    return cleaned or "unknown"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒绝跟随 3xx，避免 ``X-Api-Key`` 被 urllib 带到重定向目标。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        logger.warning("doubao_tts refused upstream redirect status=%s", code)
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _open_upstream(request, timeout: float):
    """唯一网络出口：固定上游调用禁用重定向。"""
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)


def is_loopback(address: str | None) -> bool:
    """判断 socket peer 是否为回环地址；不读取任何转发头。"""
    if not address:
        return False
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    if parsed.version == 6 and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    return parsed.is_loopback


def _detect_audio_format(data: bytes) -> str:
    """按实际字节魔数判断容器，避免把 MP3 当 PCM 写进 WAV。"""
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if len(data) >= 3 and data[:3] == b"ID3":
        return "mp3"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return "mp3"
    return "pcm"


def _pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    """把单声道 16-bit 裸 PCM 包成头部尺寸有限且正确的 WAV。"""
    if len(pcm) < 2:
        _fail("Speech synthesis upstream returned invalid audio.",
              502, "upstream_audio")
    if len(pcm) % 2:
        pcm = pcm[:-1]
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(WAV_CHANNELS)
        wav.setsampwidth(WAV_SAMPLE_WIDTH)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return out.getvalue()


def _is_supported_pcm_wav(data: bytes, *, rate: int | None = None,
                          channels: int | None = None) -> bool:
    """判断 WAV 是否为有限长度、16-bit PCM 且块对齐正确。

    这里刻意不接受 RIFF/data 长度为 ``0xFFFFFFFF`` 的流式 WAV：插件会把它
    当成真实长度，算出 134217 秒之类的时长。可疑 WAV 一律交给 ffmpeg 归一化。
    """
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return False
    riff_size = struct.unpack_from("<I", data, 4)[0]
    if riff_size != len(data) - 8:
        return False

    offset = 12
    fmt = None
    has_data = False
    data_size = 0
    while offset + 8 <= len(data):
        chunk_id = data[offset:offset + 4]
        size = struct.unpack_from("<I", data, offset + 4)[0]
        start = offset + 8
        end = start + size
        if end > len(data):
            return False
        if chunk_id == b"fmt ":
            if fmt is not None or size < 16:
                return False
            fmt = struct.unpack_from("<HHIIHH", data, start)
        elif chunk_id == b"data":
            if has_data or size == 0:
                return False
            has_data = True
            data_size = size
        offset = end + (size & 1)
    if offset != len(data) or fmt is None or not has_data:
        return False

    (audio_format, actual_channels, actual_rate,
     byte_rate, block_align, bits) = fmt
    if rate is not None and actual_rate != rate:
        return False
    if channels is not None and actual_channels != channels:
        return False
    return (
        audio_format == 1
        and actual_channels in (1, 2)
        and 8000 <= actual_rate <= 48000
        and bits == 16
        and block_align == actual_channels * 2
        and byte_rate == actual_rate * block_align
        and data_size % block_align == 0
    )


class DoubaoTtsService:
    """无状态服务：鉴权、校验、上游调用、SSE 解析和音频格式转换。"""

    @classmethod
    def verify_local_request(cls, req) -> None:
        """专用 Bearer + 回环 peer；任一条件不满足都 fail closed。"""
        if not Config.DOUBAO_TTS_LOCAL_TOKEN:
            _fail("Speech service is not configured.",
                  503, "not_configured")
        # 只看 waitress 提供的 socket peer。应用没有 ProxyFix；即使以后加了
        # 本地反向代理，也绝不把 X-Forwarded-For/X-Real-IP 当作回环证据。
        if not is_loopback(req.remote_addr):
            _fail("Speech endpoint is only available to loopback clients.",
                  403, "forbidden")

        header = req.headers.get("Authorization", "")
        scheme, _, raw_token = header.partition(" ")
        token = raw_token.strip()
        if scheme.lower() != "bearer" or not token:
            _fail("Invalid or missing bearer token.",
                  401, "unauthorized")
        expected = Config.DOUBAO_TTS_LOCAL_TOKEN
        if not hmac.compare_digest(
                expected.encode("utf-8"), token.encode("utf-8")):
            _fail("Invalid or missing bearer token.",
                  401, "unauthorized")
        if not Config.DOUBAO_TTS_API_KEY:
            _fail("Speech service is not configured.",
                  503, "not_configured")

    @classmethod
    def read_request_json(cls, req) -> dict:
        """在内存上限内读取 JSON 对象，不把超大请求交给 Flask 缓存。"""
        limit = int(Config.DOUBAO_TTS_MAX_REQUEST_BYTES)
        length = req.content_length
        if length is not None and length > limit:
            _fail("Request body is too large.",
                  413, "request_too_large")
        if not req.is_json:
            _fail("Content-Type must be application/json.",
                  415, "unsupported_media_type")
        try:
            raw = req.stream.read(limit + 1)
        except RequestEntityTooLarge:
            _fail("Request body is too large.",
                  413, "request_too_large")
        if len(raw) > limit:
            _fail("Request body is too large.",
                  413, "request_too_large")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            _fail("Request body must be valid JSON.",
                  400, "invalid_request")
        if not isinstance(body, dict):
            _fail("Request body must be a JSON object.",
                  400, "invalid_request")
        return body

    @classmethod
    def validate(cls, body: dict) -> SpeechRequest:
        """校验 OpenAI 字段；只接受本机支持的模型/音色/格式/语速。"""
        model = body.get("model")
        if not isinstance(model, str) or model.strip() != MODEL:
            _fail(f"model must be '{MODEL}'.",
                  400, "invalid_model")

        text = body.get("input")
        if not isinstance(text, str) or not text.strip():
            _fail("input is required and must be a non-empty string.",
                  400, "invalid_input")
        text = text.strip()
        if "\x00" in text:
            _fail("input contains unsupported control characters.",
                  400, "invalid_input")
        if len(text) > Config.DOUBAO_TTS_MAX_INPUT_CHARS:
            _fail(
                "input is too long (max "
                f"{Config.DOUBAO_TTS_MAX_INPUT_CHARS} characters).",
                400, "input_too_long")

        voice = body.get("voice")
        if not isinstance(voice, str):
            _fail("voice is required.", 400, "invalid_voice")
        # 不 trim：原始字段里的换行/空格/控制字符一律拒绝，避免归一化后
        # 把不同的输入折叠成同一个上游音色。
        if not _VOICE_RE.fullmatch(voice):
            _fail("voice contains invalid characters.",
                  400, "invalid_voice")

        response_format = body.get("response_format", "mp3")
        if (not isinstance(response_format, str)
                or response_format.strip().lower() not in SUPPORTED_FORMATS):
            _fail("response_format must be 'mp3' or 'wav'.",
                  400, "invalid_response_format")
        response_format = response_format.strip().lower()

        speed = body.get("speed", 1.0)
        if isinstance(speed, bool) or not isinstance(speed, (int, float)):
            _fail("speed must be a number between 0.5 and 2.0.",
                  400, "invalid_speed")
        speed = float(speed)
        if not math.isfinite(speed) or not (_MIN_SPEED <= speed <= _MAX_SPEED):
            _fail("speed must be between 0.5 and 2.0.",
                  400, "invalid_speed")

        return SpeechRequest(
            text=text, voice=voice,
            response_format=response_format, speed=speed)

    @classmethod
    def _build_upstream_request(cls, speech: SpeechRequest):
        voice = urllib.parse.quote(speech.voice, safe="")
        url = (UPSTREAM_HOST
               + UPSTREAM_PATH.format(voice=voice))
        audio_params = {
            "format": "mp3",
            "sample_rate": UPSTREAM_SAMPLE_RATE,
        }
        if speech.speed != 1.0:
            # 上游 speech_rate 范围 -50..100（百分比）；校验已限制 0.5..2.0。
            audio_params["speech_rate"] = max(
                -50, min(100, int(round((speech.speed - 1.0) * 100))))
        payload = {
            "user": {"uid": "wechatagent"},
            "text": speech.text,
            "language_code": DEFAULT_LANGUAGE,
            "audio_params": audio_params,
        }
        return urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "X-Api-Key": Config.DOUBAO_TTS_API_KEY,
                "X-Api-Resource-Id": RESOURCE_ID,
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
                "User-Agent": "WeChatAgent-Doubao-TTS/1.0",
            },
            method="POST",
        )

    @classmethod
    def synthesize(cls, speech: SpeechRequest) -> bytes:
        """调用固定上游并返回拼接后的原始音频字节。"""
        if not Config.DOUBAO_TTS_API_KEY:
            _fail("Speech service is not configured.",
                  503, "not_configured")
        timeout = float(Config.DOUBAO_TTS_TIMEOUT_SECONDS)
        deadline = time.monotonic() + timeout
        request = cls._build_upstream_request(speech)
        try:
            with _open_upstream(request, timeout) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    _fail("Speech synthesis upstream returned an error.",
                          502, "upstream_status")
                raw = cls._read_response(response, deadline)
        except DoubaoTtsError:
            raise
        except urllib.error.HTTPError as exc:
            logger.warning("doubao_tts upstream HTTP status=%s", exc.code)
            exc.close()
            _fail("Speech synthesis upstream returned an error.",
                  502, "upstream_http")
        except TimeoutError:
            logger.warning("doubao_tts upstream timeout")
            _fail("Speech synthesis timed out.",
                  504, "upstream_timeout")
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                logger.warning("doubao_tts upstream timeout")
                _fail("Speech synthesis timed out.",
                      504, "upstream_timeout")
            logger.warning("doubao_tts upstream network error")
            _fail("Speech synthesis upstream is unavailable.",
                  502, "upstream_network")
        except OSError:
            logger.warning("doubao_tts upstream network error")
            _fail("Speech synthesis upstream is unavailable.",
                  502, "upstream_network")
        except Exception:  # noqa: BLE001 上游异常类型不稳定，统一脱敏
            logger.warning("doubao_tts upstream failure")
            _fail("Speech synthesis upstream failed.",
                  502, "upstream_error")
        return cls._extract_audio(raw)

    @classmethod
    def _read_response(cls, response, deadline: float) -> bytes:
        limit = int(Config.DOUBAO_TTS_MAX_RESPONSE_BYTES)
        chunks: list[bytes] = []
        total = 0
        while True:
            if time.monotonic() > deadline:
                _fail("Speech synthesis timed out.",
                      504, "upstream_timeout")
            chunk = response.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                _fail("Speech synthesis response is too large.",
                      502, "upstream_too_large")
            chunks.append(chunk)
        if not chunks:
            _fail("Speech synthesis upstream returned no data.",
                  502, "upstream_empty")
        return b"".join(chunks)

    @classmethod
    def _extract_audio(cls, raw: bytes) -> bytes:
        """解析 SSE/逐行 JSON 中的 base64 audio；也接受直接返回的音频。"""
        stripped = raw.lstrip()
        if _detect_audio_format(stripped) in ("mp3", "wav"):
            return stripped

        chunks: list[bytes] = []
        total = 0
        for line in raw.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line or line in ("[DONE]", "done"):
                continue

            if line.startswith("{"):
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                if item.get("event") == "error" or item.get("error"):
                    error = item.get("error")
                    code = error.get("code") if isinstance(error, dict) else None
                    logger.warning(
                        "doubao_tts upstream error event code=%s",
                        _safe_code(code))
                    _fail("Speech synthesis upstream returned an error.",
                          502, "upstream_error")
                payload = item.get("audio") or item.get("data")
                if not isinstance(payload, str) or not payload:
                    continue
                chunk = cls._decode_audio(payload)
            else:
                # 兼容 SSE 直接携带 base64、而不是 JSON 的上游变体。要求
                # 去空白后长度是 4 的倍数，避免把 event 文本误当音频。
                compact = "".join(line.split())
                if (len(compact) < 8 or len(compact) % 4
                        or not _RAW_BASE64_RE.fullmatch(compact)):
                    continue
                chunk = cls._decode_audio(compact, strict=True)

            if not chunk:
                continue
            total += len(chunk)
            if total > Config.DOUBAO_TTS_MAX_RESPONSE_BYTES:
                _fail("Speech synthesis response is too large.",
                      502, "upstream_too_large")
            chunks.append(chunk)

        if not chunks:
            _fail("Speech synthesis upstream returned no audio.",
                  502, "upstream_no_audio")
        return b"".join(chunks)

    @staticmethod
    def _decode_audio(payload: str, *, strict: bool = False) -> bytes:
        try:
            return base64.b64decode(payload, validate=strict)
        except (binascii.Error, ValueError):
            _fail("Speech synthesis upstream returned invalid audio.",
                  502, "upstream_audio")

    @classmethod
    def convert_audio(cls, data: bytes, target_format: str) -> tuple[bytes, str]:
        """按实际源格式返回目标容器；WAV 固定 16k 单声道有限长度。"""
        if target_format not in SUPPORTED_FORMATS:
            _fail("Unsupported response_format.", 400, "invalid_response_format")
        source = _detect_audio_format(data)
        if target_format == "wav" and _is_supported_pcm_wav(
                data, rate=WAV_SAMPLE_RATE, channels=WAV_CHANNELS):
            return data, _MIME["wav"]
        if target_format == "mp3" and source == "mp3":
            return data, _MIME["mp3"]
        converted = cls._transcode_with_ffmpeg(data, source, target_format)
        return converted, _MIME[target_format]

    @classmethod
    def _transcode_with_ffmpeg(cls, data: bytes, source_format: str,
                               target_format: str) -> bytes:
        """用固定参数调用 ffmpeg，stdin/stdout 传音频，不落临时文件。

        WAV 目标不让 ffmpeg 直接写 ``-f wav``：写入不可 seek 的 pipe 时，
        ffmpeg 会留下 ``0xFFFFFFFF`` 的 RIFF/data 长度。这里让它输出裸
        s16le，再用 ``wave`` 写有限、准确的头部。
        """
        if target_format not in SUPPORTED_FORMATS:
            _fail("Unsupported response_format.", 400, "invalid_response_format")

        command = [
            Config.VOICE_FFMPEG_PATH,
            "-hide_banner", "-loglevel", "error",
        ]
        if source_format == "pcm":
            command += [
                "-f", "s16le",
                "-ar", str(UPSTREAM_SAMPLE_RATE),
                "-ac", "1",
            ]
        command += ["-i", "pipe:0", "-vn"]
        if target_format == "wav":
            command += [
                "-ac", str(WAV_CHANNELS),
                "-ar", str(WAV_SAMPLE_RATE),
                "-c:a", "pcm_s16le",
                "-f", "s16le",
                "pipe:1",
            ]
        else:
            command += [
                "-ac", "1", "-ar", str(UPSTREAM_SAMPLE_RATE),
                "-c:a", "libmp3lame", "-b:a", "128k",
                "-f", "mp3", "pipe:1",
            ]

        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        # 转码单独限时 5s：默认上游 15s + 转码 5s 不超过插件默认 20s 超时。
        transcode_timeout = min(
            5.0, float(Config.DOUBAO_TTS_TIMEOUT_SECONDS))
        try:
            proc = subprocess.run(
                command,
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=transcode_timeout,
                creationflags=creationflags,
            )
        except FileNotFoundError:
            logger.error("doubao_tts ffmpeg executable not found")
            _fail("Speech audio conversion is unavailable.",
                  503, "conversion_unavailable")
        except subprocess.TimeoutExpired:
            logger.warning("doubao_tts ffmpeg timeout")
            _fail("Speech audio conversion timed out.",
                  504, "conversion_timeout")
        except OSError:
            logger.warning("doubao_tts ffmpeg failed to start")
            _fail("Speech audio conversion is unavailable.",
                  503, "conversion_unavailable")

        if proc.returncode != 0 or not proc.stdout:
            logger.warning("doubao_tts ffmpeg exit=%s", proc.returncode)
            _fail("Speech audio conversion failed.",
                  502, "conversion_failed")
        if len(proc.stdout) > Config.DOUBAO_TTS_MAX_RESPONSE_BYTES:
            _fail("Speech audio conversion output is too large.",
                  502, "conversion_too_large")

        if target_format == "wav":
            output = _pcm_to_wav(proc.stdout, WAV_SAMPLE_RATE)
            if not _is_supported_pcm_wav(
                    output, rate=WAV_SAMPLE_RATE, channels=WAV_CHANNELS):
                logger.warning("doubao_tts produced invalid WAV")
                _fail("Speech audio conversion failed.",
                      502, "conversion_failed")
        else:
            output = proc.stdout
            if _detect_audio_format(output) != "mp3":
                logger.warning("doubao_tts ffmpeg returned non-MP3 audio")
                _fail("Speech audio conversion failed.",
                      502, "conversion_failed")
        if len(output) > Config.DOUBAO_TTS_MAX_RESPONSE_BYTES:
            _fail("Speech audio conversion output is too large.",
                  502, "conversion_too_large")
        return output
