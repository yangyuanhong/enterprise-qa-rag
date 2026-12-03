"""Offline checks for the OpenAI-compatible Doubao TTS route.

The route is used by WeChatAgent's speech-synthesis 1.7.1 plugin as a custom
OpenAI-compatible ``/audio/speech`` service.  Everything here is offline:

* no live Volcengine request (the default fixture fails if ``_open_upstream`` is used);
* no real ``ffmpeg`` process (the default fixture fails if ``subprocess.run``
  is used);
* no real ``DOUBAO_TTS_*`` credentials (test values are patched in);
* no direct reads or writes of ``server/.env`` by the tests; importing
  ``config`` still performs the application's normal dotenv load.

Run from ``server/``:

    .\\.venv\\Scripts\\python.exe -m unittest tests.test_doubao_tts -v
"""
from __future__ import annotations

import base64
import io
import json
import struct
import subprocess
import sys
import unittest
import wave
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from flask import Flask

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.openai_tts import openai_tts_bp  # noqa: E402
from config import Config  # noqa: E402
from services import doubao_tts  # noqa: E402
from services.doubao_tts import (  # noqa: E402
    DoubaoTtsError,
    DoubaoTtsService,
)

TOKEN = "test-doubao-local-token-not-real"
API_KEY = "test-doubao-api-key-not-real"
VOICE = "multi_female_tuanzi_v3_uranus_bigtts"
URL = "/v1/audio/speech"
UPSTREAM_URL = (
    "https://voice.cn-beijing.volces.com/api/v3/text-to-speech/"
    f"{VOICE}/streaming"
)


def make_wav_bytes(seconds: float = 0.1, rate: int = 16000,
                   channels: int = 1) -> bytes:
    """Build a valid 16-bit PCM WAV for pass-through tests."""
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        frames = int(rate * seconds)
        if channels == 1:
            wav.writeframes(b"\x00\x00" * frames)
        else:
            wav.writeframes(b"\x00\x00\x01\x00" * frames)
    return out.getvalue()


def wav_data_chunk(data: bytes) -> tuple[int, int]:
    """Return the WAV data payload offset and its declared byte size."""
    offset = 12
    while offset + 8 <= len(data):
        chunk_id = data[offset:offset + 4]
        size = struct.unpack_from("<I", data, offset + 4)[0]
        if chunk_id == b"data":
            return offset + 8, size
        offset += 8 + size + (size & 1)
    raise AssertionError("WAV data chunk not found")


def make_streaming_wav(seconds: float = 0.1, rate: int = 16000) -> bytes:
    """Return a WAV with the unknown 0xFFFFFFFF sizes ffmpeg writes to pipes."""
    wav = bytearray(make_wav_bytes(seconds=seconds, rate=rate))
    struct.pack_into("<I", wav, 4, 0xFFFFFFFF)
    payload_offset, _ = wav_data_chunk(wav)
    struct.pack_into("<I", wav, payload_offset - 4, 0xFFFFFFFF)
    return bytes(wav)


def sse_json(*objects: object) -> bytes:
    lines = [f"data: {json.dumps(obj, ensure_ascii=False)}" for obj in objects]
    return ("\n\n".join(lines) + "\n\n").encode("utf-8")


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def valid_body(**overrides) -> dict:
    body = {
        "model": "doubao-tts-3.0",
        "input": "你好，测试语音。",
        "voice": VOICE,
        "response_format": "wav",
    }
    body.update(overrides)
    return body


class FakeUpstream:
    """Minimal context-managed HTTP response for the network seam."""

    def __init__(self, payload: bytes, status: int = 200) -> None:
        self._stream = io.BytesIO(payload)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def close(self) -> None:
        self._stream.close()


class DoubaoBase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True)
        self.app.register_blueprint(openai_tts_bp, url_prefix="/v1")
        self.client = self.app.test_client()

        for name, value in {
            "DOUBAO_TTS_LOCAL_TOKEN": TOKEN,
            "DOUBAO_TTS_API_KEY": API_KEY,
            "DOUBAO_TTS_MAX_INPUT_CHARS": 500,
            "DOUBAO_TTS_MAX_REQUEST_BYTES": 65536,
            "DOUBAO_TTS_MAX_RESPONSE_BYTES": 12 * 1024 * 1024,
            "DOUBAO_TTS_TIMEOUT_SECONDS": 15.0,
            "VOICE_FFMPEG_PATH": "ffmpeg",
            "VOICE_SAMPLE_RATE": 16000,
        }.items():
            patcher = patch.object(Config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        # Fail the test instead of making a live request or starting ffmpeg.
        guard = patch.object(doubao_tts, "_open_upstream",
                             side_effect=AssertionError("live network call blocked"))
        guard.start()
        self.addCleanup(guard.stop)
        ffmpeg_guard = patch.object(doubao_tts.subprocess, "run",
                                    side_effect=AssertionError("real ffmpeg blocked"))
        ffmpeg_guard.start()
        self.addCleanup(ffmpeg_guard.stop)

    def post(self, body: dict | None = None, *, token: str | None = TOKEN,
             remote: str = "127.0.0.1", headers: dict | None = None,
             data: bytes | None = None,
             content_type: str = "application/json"):
        request_headers = {}
        if token is not None:
            request_headers["Authorization"] = f"Bearer {token}"
        if headers:
            request_headers.update(headers)
        kwargs = {
            "headers": request_headers,
            "environ_base": {"REMOTE_ADDR": remote},
        }
        if data is not None:
            kwargs["data"] = data
            kwargs["content_type"] = content_type
        else:
            kwargs["json"] = body
        return self.client.post(URL, **kwargs)

    def fake_upstream(self, payload: bytes):
        return patch.object(doubao_tts, "_open_upstream",
                            return_value=FakeUpstream(payload))

    def assert_wav(self, data: bytes, *, rate: int = 16000,
                   channels: int = 1) -> int:
        """Assert a finite WAV whose declared frames match the actual payload."""
        self.assertEqual(data[:4], b"RIFF")
        self.assertEqual(data[8:12], b"WAVE")
        self.assertEqual(struct.unpack_from("<I", data, 4)[0], len(data) - 8)
        payload_offset, declared_size = wav_data_chunk(data)
        self.assertEqual(declared_size, len(data) - payload_offset)
        with wave.open(io.BytesIO(data), "rb") as wav:
            self.assertEqual(wav.getnchannels(), channels)
            self.assertEqual(wav.getsampwidth(), 2)
            self.assertEqual(wav.getframerate(), rate)
            frames = wav.getnframes()
            self.assertEqual(frames * channels * 2, declared_size)
            self.assertEqual(len(wav.readframes(frames)), declared_size)
        return frames

    def assert_error(self, response, status: int) -> dict:
        self.assertEqual(response.status_code, status)
        raw = response.get_data(as_text=True)
        self.assertNotIn(API_KEY, raw)
        self.assertNotIn(TOKEN, raw)
        payload = response.get_json()
        self.assertIsInstance(payload, dict)
        self.assertIn("error", payload)
        self.assertIsInstance(payload["error"].get("message"), str)
        return payload


class DoubaoAuthTests(DoubaoBase):
    def test_unset_local_token_fails_closed(self) -> None:
        with patch.object(Config, "DOUBAO_TTS_LOCAL_TOKEN", ""):
            response = self.post(valid_body())
        self.assert_error(response, 503)

    def test_missing_or_wrong_bearer_is_rejected(self) -> None:
        self.assert_error(self.post(valid_body(), token=None), 401)
        self.assert_error(self.post(valid_body(), token="wrong-value"), 401)
        self.assert_error(
            self.post(valid_body(),
                      headers={"Authorization": "Basic abc"}),
            401,
        )
        self.assertEqual(self.post(valid_body(), token=None).headers.get(
            "WWW-Authenticate"), "Bearer")

    def test_non_loopback_peer_is_rejected_even_with_valid_token(self) -> None:
        self.assert_error(self.post(valid_body(), remote="203.0.113.9"), 403)

    def test_forwarded_headers_cannot_spoof_loopback(self) -> None:
        response = self.post(
            valid_body(),
            remote="203.0.113.9",
            headers={
                "X-Forwarded-For": "127.0.0.1",
                "X-Real-IP": "127.0.0.1",
                "Forwarded": "for=127.0.0.1",
            },
        )
        self.assert_error(response, 403)

    def test_ipv6_and_ipv4_mapped_loopback_are_accepted(self) -> None:
        wav = make_wav_bytes()
        payload = sse_json({"audio": b64(wav)})
        for remote in ("::1", "::ffff:127.0.0.1", "127.0.0.2"):
            with self.subTest(remote=remote), self.fake_upstream(payload):
                response = self.post(valid_body(), remote=remote)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "audio/wav")

    def test_token_comparison_is_constant_time(self) -> None:
        wav = make_wav_bytes()
        with patch.object(doubao_tts.hmac, "compare_digest",
                          return_value=True) as compare, \
                self.fake_upstream(sse_json({"audio": b64(wav)})):
            response = self.post(valid_body(), token="any-value")
        self.assertEqual(response.status_code, 200)
        compare.assert_called_once()

    def test_missing_upstream_api_key_is_unavailable(self) -> None:
        with patch.object(Config, "DOUBAO_TTS_API_KEY", ""):
            response = self.post(valid_body())
        self.assert_error(response, 503)


class DoubaoValidationTests(DoubaoBase):
    def test_plugin_payload_reaches_fixed_upstream(self) -> None:
        wav = make_wav_bytes()
        mp3 = b"ID3-test-upstream-mp3"
        captured: dict = {}

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["method"] = request.get_method()
            captured["headers"] = {
                key.lower(): value for key, value in request.header_items()}
            captured["body"] = json.loads(request.data.decode("utf-8"))
            captured["timeout"] = timeout
            return FakeUpstream(sse_json({"event": "ready"},
                                         {"audio": b64(mp3)}))

        converted = make_wav_bytes()
        with patch.object(doubao_tts, "_open_upstream",
                          side_effect=fake_urlopen), \
                patch.object(DoubaoTtsService, "_transcode_with_ffmpeg",
                             return_value=converted) as transcode:
            response = self.post(valid_body())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "audio/wav")
        self.assertEqual(response.data, converted)
        transcode.assert_called_once_with(mp3, "mp3", "wav")

        self.assertEqual(captured["url"], UPSTREAM_URL)
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["headers"]["x-api-key"], API_KEY)
        self.assertEqual(captured["headers"]["x-api-resource-id"],
                         "volc.seedtts3.default")
        self.assertEqual(captured["body"]["text"], "你好，测试语音。")
        self.assertNotIn("req_params", captured["body"])
        self.assertEqual(captured["body"]["audio_params"]["format"], "mp3")
        self.assertEqual(captured["body"]["audio_params"]["sample_rate"], 24000)
        # The alias is local; the upstream URL carries the validated voice.
        self.assertNotIn("doubao-tts-3.0", captured["url"])
        self.assertEqual(captured["timeout"], Config.DOUBAO_TTS_TIMEOUT_SECONDS)

    def test_model_alias_is_required(self) -> None:
        response = self.post(valid_body(model="tts-1"))
        payload = self.assert_error(response, 400)
        self.assertIn("doubao-tts-3.0", payload["error"]["message"])

    def test_input_is_required_and_bounded(self) -> None:
        for body in (valid_body(input=""), valid_body(input="   "),
                     valid_body(input=123), {"model": "doubao-tts-3.0",
                                             "voice": VOICE}):
            with self.subTest(body=body):
                self.assert_error(self.post(body), 400)
        with patch.object(Config, "DOUBAO_TTS_MAX_INPUT_CHARS", 5):
            self.assert_error(self.post(valid_body(input="123456")), 400)

    def test_voice_validation_blocks_paths_and_controls(self) -> None:
        bad_voices = [
            "",
            "../../etc/passwd",
            "multi_female/../../x",
            "multi female",
            "multi_female_tuanzi\n",
            "a" * 129,
            "音色",
        ]
        with patch.object(DoubaoTtsService, "synthesize") as synthesize:
            for voice in bad_voices:
                with self.subTest(voice=voice):
                    self.assert_error(
                        self.post(valid_body(voice=voice)), 400)
            synthesize.assert_not_called()

    def test_response_format_is_mp3_or_wav_only(self) -> None:
        for fmt in ("ogg", "pcm", "opus", ""):
            with self.subTest(fmt=fmt):
                self.assert_error(
                    self.post(valid_body(response_format=fmt)), 400)

    def test_speed_is_bounded_and_numeric(self) -> None:
        for speed in (0.49, 2.01, True, "1", None):
            with self.subTest(speed=speed):
                self.assert_error(self.post(valid_body(speed=speed)), 400)

        for speed in (0.5, 1.0, 2.0):
            with self.subTest(speed=speed), \
                    self.fake_upstream(sse_json({"audio": b64(make_wav_bytes())})):
                response = self.post(valid_body(speed=speed))
            self.assertEqual(response.status_code, 200)

    def test_invalid_json_and_content_type(self) -> None:
        self.assert_error(self.post(data=b"{", content_type="application/json"),
                          400)
        self.assert_error(
            self.post(data=json.dumps(valid_body()).encode(),
                      content_type="text/plain"),
            415,
        )

    def test_request_body_is_bounded(self) -> None:
        with patch.object(Config, "DOUBAO_TTS_MAX_REQUEST_BYTES", 64):
            self.assert_error(self.post(data=b"x" * 65), 413)

    def test_unknown_fields_are_ignored_for_compatibility(self) -> None:
        with self.fake_upstream(sse_json({"audio": b64(make_wav_bytes())})):
            response = self.post(valid_body(instructions="温柔一点", extra=1))
        self.assertEqual(response.status_code, 200)

    def test_speed_maps_to_upstream_speech_rate(self) -> None:
        wav = make_wav_bytes()
        for speed, expected in ((0.5, -50), (1.5, 50), (2.0, 100), (1.0, None)):
            captured: dict = {}

            def fake_urlopen(request, timeout=None):
                captured["body"] = json.loads(request.data.decode("utf-8"))
                return FakeUpstream(sse_json({"audio": b64(wav)}))

            with self.subTest(speed=speed), \
                    patch.object(doubao_tts, "_open_upstream",
                                 side_effect=fake_urlopen):
                response = self.post(valid_body(speed=speed))
            self.assertEqual(response.status_code, 200)
            audio_params = captured["body"]["audio_params"]
            if expected is None:
                self.assertNotIn("speech_rate", audio_params)
            else:
                self.assertEqual(audio_params["speech_rate"], expected)


class DoubaoUpstreamTests(DoubaoBase):
    def test_sse_base64_chunks_are_concatenated_for_mp3(self) -> None:
        payload = sse_json(
            {"event": "ready"},
            {"audio": b64(b"ID3a")},
            {"data": b64(b"ID3b")},
        ) + b"data: [DONE]\n\n"
        with self.fake_upstream(payload):
            response = self.post(valid_body(response_format="mp3"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "audio/mpeg")
        self.assertEqual(response.data, b"ID3aID3b")

    def test_plain_json_lines_are_supported(self) -> None:
        payload = (
            b'{"audio": "' + b64(b"ID3a").encode() + b'"}\n'
            b'{"data": "' + b64(b"ID3b").encode() + b'"}\n'
        )
        with self.fake_upstream(payload):
            response = self.post(valid_body(response_format="mp3"))
        self.assertEqual(response.data, b"ID3aID3b")

    def test_sse_direct_base64_data_is_supported(self) -> None:
        payload = (
            b"event: audio\n"
            b"data: " + b64(b"ID3a").encode() + b"\n\n"
            b"event: audio\n"
            b"data: " + b64(b"ID3b").encode() + b"\n\n"
            b"data: [DONE]\n\n"
        )
        with self.fake_upstream(payload):
            response = self.post(valid_body(response_format="mp3"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"ID3aID3b")

    def test_upstream_error_event_is_sanitized(self) -> None:
        payload = sse_json({
            "event": "error",
            "error": {"code": "BadThing", "message": "upstream-secret-detail"},
        })
        with self.assertLogs(level="WARNING") as logs, \
                self.fake_upstream(payload):
            response = self.post(valid_body())
        body = self.assert_error(response, 502)
        self.assertNotIn("upstream-secret-detail", json.dumps(body))
        self.assertNotIn("BadThing", json.dumps(body))
        logged = "\n".join(logs.output)
        self.assertNotIn(API_KEY, logged)
        self.assertNotIn(TOKEN, logged)
        self.assertNotIn("upstream-secret-detail", logged)

    def test_upstream_http_error_is_sanitized(self) -> None:
        error = HTTPError(
            UPSTREAM_URL, 401, "Unauthorized", hdrs=None,
            fp=io.BytesIO(b'{"message":"upstream-secret-detail"}'),
        )
        with patch.object(doubao_tts, "_open_upstream",
                          side_effect=error):
            response = self.post(valid_body())
        self.assert_error(response, 502)

    def test_upstream_timeout_is_504(self) -> None:
        with patch.object(doubao_tts, "_open_upstream",
                          side_effect=TimeoutError("slow")):
            response = self.post(valid_body())
        self.assert_error(response, 504)

    def test_missing_audio_is_502(self) -> None:
        with self.fake_upstream(sse_json({"event": "ready"})):
            response = self.post(valid_body())
        self.assert_error(response, 502)

    def test_upstream_response_is_bounded(self) -> None:
        with patch.object(Config, "DOUBAO_TTS_MAX_RESPONSE_BYTES", 8), \
                self.fake_upstream(b"x" * 9):
            response = self.post(valid_body())
        self.assert_error(response, 502)

    def test_16k_mono_wav_is_returned_raw(self) -> None:
        wav = make_wav_bytes(rate=16000)
        with patch.object(DoubaoTtsService, "_transcode_with_ffmpeg") as transcode, \
                self.fake_upstream(sse_json({"audio": b64(wav)})):
            response = self.post(valid_body())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, wav)
        self.assertEqual(self.assert_wav(response.data), 1600)
        transcode.assert_not_called()

    def test_unknown_size_wav_is_never_returned_raw(self) -> None:
        streamed = make_streaming_wav()
        converted = make_wav_bytes()
        with patch.object(DoubaoTtsService, "_transcode_with_ffmpeg",
                          return_value=converted) as transcode, \
                self.fake_upstream(sse_json({"audio": b64(streamed)})):
            response = self.post(valid_body())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, converted)
        transcode.assert_called_once_with(streamed, "wav", "wav")

    def test_non_16k_or_stereo_wav_is_normalized(self) -> None:
        converted = make_wav_bytes(rate=16000)
        for label, wav in (("24k", make_wav_bytes(rate=24000)),
                           ("stereo", make_wav_bytes(channels=2))):
            with self.subTest(label=label), \
                    patch.object(DoubaoTtsService, "_transcode_with_ffmpeg",
                                 return_value=converted) as transcode, \
                    self.fake_upstream(sse_json({"audio": b64(wav)})):
                response = self.post(valid_body())
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, converted)
            transcode.assert_called_once_with(wav, "wav", "wav")

    def test_mp3_is_returned_raw_when_requested(self) -> None:
        mp3 = b"ID3raw"
        with patch.object(DoubaoTtsService, "_transcode_with_ffmpeg") as transcode, \
                self.fake_upstream(sse_json({"audio": b64(mp3)})):
            response = self.post(valid_body(response_format="mp3"))
        self.assertEqual(response.data, mp3)
        transcode.assert_not_called()

    def test_raw_pcm_fallback_is_normalized_to_16k_mono_wav(self) -> None:
        pcm = b"\x00\x01" * 2400  # 0.1 s at 24 kHz mono 16-bit
        converted = b"\x00\x01" * 1600  # 0.1 s at 16 kHz
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=converted, stderr=b"")
        with patch.object(doubao_tts.subprocess, "run",
                          return_value=completed) as run, \
                self.fake_upstream(sse_json({"audio": b64(pcm)})):
            response = self.post(valid_body())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.assert_wav(response.data), 1600)
        command = run.call_args.args[0]
        self.assertIn("-f", command)
        self.assertIn("s16le", command)
        self.assertIn("24000", command)
        self.assertIn("16000", command)

    def test_mp3_is_transcoded_to_wav_for_plugin(self) -> None:
        mp3 = b"ID3needs-conversion"
        converted = make_wav_bytes()
        with patch.object(DoubaoTtsService, "_transcode_with_ffmpeg",
                          return_value=converted) as transcode, \
                self.fake_upstream(sse_json({"audio": b64(mp3)})):
            response = self.post(valid_body())
        self.assertEqual(response.data, converted)
        transcode.assert_called_once_with(mp3, "mp3", "wav")

    def test_wav_is_transcoded_to_mp3_when_requested(self) -> None:
        wav = make_wav_bytes()
        converted = b"ID3converted"
        with patch.object(DoubaoTtsService, "_transcode_with_ffmpeg",
                          return_value=converted) as transcode, \
                self.fake_upstream(sse_json({"audio": b64(wav)})):
            response = self.post(valid_body(response_format="mp3"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, converted)
        transcode.assert_called_once_with(wav, "wav", "mp3")

    def test_ffmpeg_missing_is_sanitized_503(self) -> None:
        with patch.object(Config, "DOUBAO_TTS_API_KEY", API_KEY), \
                patch.object(doubao_tts.subprocess, "run",
                             side_effect=FileNotFoundError("ffmpeg")), \
                self.fake_upstream(sse_json({"audio": b64(b"ID3needs-conversion")})):
            response = self.post(valid_body())
        self.assert_error(response, 503)
        self.assertNotIn("ffmpeg", response.get_data(as_text=True).lower())


class DoubaoConversionTests(DoubaoBase):
    def test_transcode_command_uses_raw_pcm_for_wav(self) -> None:
        raw_pcm = b"\x00\x01" * 1600
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=raw_pcm, stderr=b"")
        with patch.object(doubao_tts.subprocess, "run",
                          return_value=completed) as run:
            result = DoubaoTtsService._transcode_with_ffmpeg(
                b"ID3source", "mp3", "wav")
        self.assertEqual(self.assert_wav(result), 1600)
        command = run.call_args.args[0]
        self.assertIn("-f", command)
        self.assertIn("s16le", command)
        self.assertNotIn("wav", command)
        self.assertIn("pcm_s16le", command)
        self.assertIn("pipe:0", command)
        self.assertIn("pipe:1", command)

    def test_wav_declares_finite_length_matching_actual_frames(self) -> None:
        raw_pcm = b"\x00\x01" * 1600  # 0.1 s at 16 kHz mono s16le
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=raw_pcm, stderr=b"")
        with patch.object(doubao_tts.subprocess, "run",
                          return_value=completed):
            wav = DoubaoTtsService._transcode_with_ffmpeg(
                b"ID3source", "mp3", "wav")
        frames = self.assert_wav(wav, rate=16000, channels=1)
        self.assertEqual(frames, 1600)
        self.assertAlmostEqual(frames / 16000, 0.1)
        # Regression guard for the observed 134217.73 s streamed-WAV header.
        self.assertLess(frames / 16000, 1.0)

    def test_transcode_timeout_is_504(self) -> None:
        with patch.object(doubao_tts.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("ffmpeg", 1)):
            with self.assertRaises(DoubaoTtsError) as ctx:
                DoubaoTtsService._transcode_with_ffmpeg(
                    b"ID3source", "mp3", "wav")
        self.assertEqual(ctx.exception.status, 504)

    def test_transcode_failure_is_502(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=1, stdout=b"", stderr=b"bad")
        with patch.object(doubao_tts.subprocess, "run",
                          return_value=completed):
            with self.assertRaises(DoubaoTtsError) as ctx:
                DoubaoTtsService._transcode_with_ffmpeg(
                    b"ID3source", "mp3", "wav")
        self.assertEqual(ctx.exception.status, 502)

    def test_transcode_output_is_bounded(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"x" * 9, stderr=b"")
        with patch.object(Config, "DOUBAO_TTS_MAX_RESPONSE_BYTES", 8), \
                patch.object(doubao_tts.subprocess, "run",
                             return_value=completed):
            with self.assertRaises(DoubaoTtsError) as ctx:
                DoubaoTtsService._transcode_with_ffmpeg(
                    b"ID3source", "mp3", "wav")
        self.assertEqual(ctx.exception.status, 502)

    def test_transcode_rejects_empty_or_too_short_pcm(self) -> None:
        for stdout in (b"", b"\x00"):
            with self.subTest(stdout=stdout):
                completed = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=stdout, stderr=b"")
                with patch.object(doubao_tts.subprocess, "run",
                                  return_value=completed):
                    with self.assertRaises(DoubaoTtsError) as ctx:
                        DoubaoTtsService._transcode_with_ffmpeg(
                            b"ID3source", "mp3", "wav")
                self.assertEqual(ctx.exception.status, 502)


class DoubaoRedirectTests(unittest.TestCase):
    def test_redirect_handler_refuses_to_follow(self) -> None:
        handler = doubao_tts._NoRedirectHandler()
        request = doubao_tts.urllib.request.Request(
            UPSTREAM_URL, headers={"X-Api-Key": API_KEY})
        self.assertIsNone(handler.redirect_request(
            request, None, 302, "Found", {},
            "https://example.invalid/redirect-target"))

    def test_opener_installs_no_redirect_handler(self) -> None:
        self.assertTrue(any(
            isinstance(handler, doubao_tts._NoRedirectHandler)
            for handler in doubao_tts._NO_REDIRECT_OPENER.handlers))

    def test_open_upstream_uses_no_redirect_opener(self) -> None:
        captured: dict = {}

        class Opener:
            def open(self, request, timeout=None):
                captured["url"] = request.full_url
                captured["api_key"] = request.get_header("X-api-key")
                captured["timeout"] = timeout
                return FakeUpstream(b"")

        request = doubao_tts.urllib.request.Request(
            UPSTREAM_URL, headers={"X-Api-Key": API_KEY})
        with patch.object(doubao_tts, "_NO_REDIRECT_OPENER", Opener()):
            response = doubao_tts._open_upstream(request, 7.5)
        self.assertIsInstance(response, FakeUpstream)
        self.assertEqual(captured["url"], UPSTREAM_URL)
        self.assertEqual(captured["api_key"], API_KEY)
        self.assertEqual(captured["timeout"], 7.5)


class DoubaoContractTests(DoubaoBase):
    def test_blueprint_is_mounted_at_v1(self) -> None:
        from api import register_blueprints
        app = Flask(__name__)
        register_blueprints(app)
        rules = {rule.rule for rule in app.url_map.iter_rules()}
        self.assertIn("/v1/audio/speech", rules)

    def test_existing_edge_tts_is_preserved(self) -> None:
        from services.voice_service import VoiceService
        source = (SERVER_DIR / "services" / "voice_service.py").read_text(
            encoding="utf-8")
        self.assertTrue(hasattr(VoiceService, "synthesize"))
        self.assertIn("edge_tts.Communicate", source)

    def test_env_example_has_empty_doubao_placeholders(self) -> None:
        text = (SERVER_DIR / ".env.example").read_text(encoding="utf-8")
        lines = [line.strip() for line in text.splitlines()]
        self.assertIn("DOUBAO_TTS_LOCAL_TOKEN=", lines)
        self.assertIn("DOUBAO_TTS_API_KEY=", lines)
        self.assertIn("DOUBAO_TTS_TIMEOUT_SECONDS=15", lines)


if __name__ == "__main__":
    unittest.main(verbosity=2)
