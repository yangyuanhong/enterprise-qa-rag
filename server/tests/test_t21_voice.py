"""T21 offline checks: voice messages (ASR/TTS/audio) and their chat integration.

Covers:
* VoiceService 校验与归一化边界（类型/大小/时长/空内容/ffmpeg 缺失/成功路径）；
* ASR 提供方路由（deepseek 委托、fake 冒烟）与 DeepSeek 转写（无密钥/成功）；
* TTS 合成：关闭/未安装依赖/合成失败时回退纯文本，成功时返回音频元数据；
* 语音问答接口端到端（fake ASR + fake agent）：转写文本事件、用户/助手语音落库、
  TTS 失败回退与成功挂载；
* 孤儿语音清理：问答早退时不留下未被引用的 WAV；
* 语音文件按所有权拉取（本人 200、他人/缺失/穿越 404）；
* 会话删除级联清理磁盘语音；
* stream_answer 的 user_audio 参数向后兼容；
* 迁移 SQL 与 init.sql 语音列契约；前端接线存在。

全部使用内存 SQLite + 临时 VOICE_DIR + mock，不连接 MySQL、Chroma、Ollama，
不访问真实上传目录，不调用 DeepSeek / edge-tts 网络接口。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t21_voice -v
"""
from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from langchain_core.messages import AIMessageChunk

SERVER_DIR = Path(__file__).resolve().parents[1]
CLIENT_DIR = SERVER_DIR.parent / "client"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.chat import chat_bp  # noqa: E402
from api.voice import voice_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import ChatMessage, ChatSession, User  # noqa: E402
from services import asr as asr_module  # noqa: E402
from services.agent_service import AgentService  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.voice_service import (  # noqa: E402
    PreparedAudio,
    VoiceError,
    VoiceService,
)


def make_wav(path: Path, seconds: float = 0.5, rate: int = 16000) -> Path:
    """生成一段静音 WAV（16k 单声道 16-bit），供语音路径测试使用。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


def parse_sse(raw: bytes | str) -> list[dict]:
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    events = []
    for part in text.split("\n\n"):
        line = part.strip()
        if line.startswith("data:"):
            events.append(json.loads(line[len("data:"):].strip()))
    return events


class FakeAgent:
    """流式返回固定 token，模拟 LangChain agent。"""

    def __init__(self, tokens: list[str]):
        self.tokens = tokens

    def stream(self, inputs, stream_mode):
        for token in self.tokens:
            yield AIMessageChunk(content=token), {"langgraph_node": "model"}


def fake_stream_answer(session_id, question, kb_id=None, doc_ids=None,
                       user_audio=None, status=ChatMessage.STATUS_COMPLETED):
    """模拟 stream_answer：落库 user（含语音）+ assistant，再发事件。"""
    user = ChatMessage(session_id=session_id, role="user", content=question)
    if user_audio:
        user.audio_path = user_audio.get("path")
        user.audio_mime = user_audio.get("mime", "")
        user.audio_duration_ms = int(user_audio.get("duration_ms") or 0)
    assistant = ChatMessage(session_id=session_id, role="assistant",
                            content="回答", status=status)
    db.session.add(user)
    db.session.add(assistant)
    db.session.commit()
    yield AgentService._sse({"type": "token", "content": "回答"})
    yield AgentService._sse({"type": "done", "message_id": assistant.id,
                             "status": status})


class T21VoiceBase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t21-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.app.register_blueprint(chat_bp, url_prefix="/api/chat")
        self.app.register_blueprint(voice_bp, url_prefix="/api/voice")

        self.user = User(username="t21_user", password=AuthService.md5("x"),
                         nickname="T21", role="user", status=1)
        db.session.add(self.user)
        db.session.commit()
        self.token = AuthService.create_token(self.user)
        self.headers = {"Authorization": f"Bearer {self.token}"}
        self.client = self.app.test_client()

        self.session = ChatSession(user_id=self.user.id, title="新对话")
        db.session.add(self.session)
        db.session.commit()

        # 隔离 VOICE_DIR，不触碰 server/uploads/voice。
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.voice_dir = Path(self.tmp.name) / "voice"
        self.voice_dir.mkdir(parents=True)
        self.voice_patch = patch.object(Config, "VOICE_DIR", str(self.voice_dir))
        self.voice_patch.start()
        self.addCleanup(self.voice_patch.stop)

        self.rewrite_patch = patch.object(Config, "QUERY_REWRITE_ENABLED", False)
        self.rewrite_patch.start()
        self.addCleanup(self.rewrite_patch.stop)

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def persisted_user(self) -> ChatMessage:
        return (ChatMessage.query.filter_by(session_id=self.session.id, role="user")
                .order_by(ChatMessage.id.desc()).first())

    def persisted_assistant(self) -> ChatMessage:
        return (ChatMessage.query.filter_by(session_id=self.session.id, role="assistant")
                .order_by(ChatMessage.id.desc()).first())


class T21VoiceServiceValidationTests(unittest.TestCase):
    """prepare_audio 的边界校验（mock ffprobe/ffmpeg，不依赖真实 FFmpeg）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.voice_dir = Path(self.tmp.name) / "voice"
        self.voice_dir.mkdir(parents=True)
        self.patch_dir = patch.object(Config, "VOICE_DIR", str(self.voice_dir))
        self.patch_dir.start()
        self.addCleanup(self.patch_dir.stop)

    def _storage(self, name="rec.webm", data=b"not-real-audio") -> object:
        from werkzeug.datastructures import FileStorage
        return FileStorage(stream=io.BytesIO(data), filename=name)

    def test_unsupported_extension_is_rejected(self) -> None:
        with self.assertRaises(VoiceError) as ctx:
            VoiceService.prepare_audio(self._storage("malware.exe"))
        self.assertIn("不支持", str(ctx.exception))

    def test_empty_upload_is_rejected(self) -> None:
        with self.assertRaises(VoiceError) as ctx:
            VoiceService.prepare_audio(self._storage("rec.webm", b""))
        self.assertIn("为空", str(ctx.exception))

    def test_oversize_upload_is_rejected(self) -> None:
        with patch.object(Config, "VOICE_MAX_BYTES", 4):
            with self.assertRaises(VoiceError) as ctx:
                VoiceService.prepare_audio(self._storage("rec.webm", b"12345"))
            self.assertIn("大小超过限制", str(ctx.exception))

    def test_too_long_duration_is_rejected(self) -> None:
        with patch.object(VoiceService, "probe_duration_ms", return_value=120_000), \
                patch.object(Config, "VOICE_MAX_DURATION_SECONDS", 60):
            with self.assertRaises(VoiceError) as ctx:
                VoiceService.prepare_audio(self._storage())
            self.assertIn("超过上限", str(ctx.exception))

    def test_too_short_duration_is_rejected(self) -> None:
        with patch.object(VoiceService, "probe_duration_ms", return_value=100), \
                patch.object(Config, "VOICE_MIN_DURATION_SECONDS", 0.3):
            with self.assertRaises(VoiceError) as ctx:
                VoiceService.prepare_audio(self._storage())
            self.assertIn("过短", str(ctx.exception))

    def test_success_returns_prepared_audio_and_cleans_temp(self) -> None:
        def fake_normalize(src, dst):
            Path(dst).write_bytes(b"wav")

        with patch.object(VoiceService, "probe_duration_ms", return_value=1500), \
                patch.object(VoiceService, "normalize_to_wav",
                             side_effect=fake_normalize) as normalize:
            prepared = VoiceService.prepare_audio(self._storage())
        self.assertIsInstance(prepared, PreparedAudio)
        self.assertEqual(prepared.duration_ms, 1500)
        normalize.assert_called_once()
        # 归一化 WAV 已落盘；临时目录被清理（voice 下只剩 wav）。
        self.assertTrue(Path(prepared.wav_path).is_file())
        leftovers = [p.name for p in self.voice_dir.iterdir()]
        self.assertEqual(leftovers, [prepared.relative_path])

    def test_missing_ffmpeg_reports_actionable_error(self) -> None:
        with patch.object(Config, "VOICE_FFMPEG_PATH", "definitely-not-ffmpeg-xyz"), \
                patch.object(VoiceService, "probe_duration_ms", return_value=1500):
            with self.assertRaises(VoiceError) as ctx:
                VoiceService.prepare_audio(self._storage())
            self.assertIn("FFmpeg", str(ctx.exception))


class T21AsrTests(unittest.TestCase):
    def test_deepseek_requires_api_key(self) -> None:
        with patch.object(asr_module, "_api_key", return_value=None):
            with self.assertRaises(asr_module.AsrError) as ctx:
                asr_module.transcribe_deepseek("whatever.wav")
            self.assertIn("密钥", str(ctx.exception))

    def test_deepseek_returns_transcript(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        wav = make_wav(Path(tmp.name) / "s.wav", seconds=0.1)

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"text": " 转写结果 "}).encode("utf-8")

        with patch.object(asr_module, "_api_key", return_value="k"), \
                patch("urllib.request.urlopen", return_value=FakeResp()):
            self.assertEqual(asr_module.transcribe_deepseek(wav), "转写结果")

    def test_deepseek_oversize_is_rejected(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        wav = make_wav(Path(tmp.name) / "s.wav", seconds=0.1)
        with patch.object(asr_module, "_api_key", return_value="k"), \
                patch.object(asr_module, "DEEPSEEK_ASR_MAX_BYTES", 1):
            with self.assertRaises(asr_module.AsrError) as ctx:
                asr_module.transcribe_deepseek(wav)
            self.assertIn("8 MiB", str(ctx.exception))


class T21TtsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.voice_dir = Path(self.tmp.name) / "voice"
        self.voice_dir.mkdir(parents=True)
        self.patch_dir = patch.object(Config, "VOICE_DIR", str(self.voice_dir))
        self.patch_dir.start()
        self.addCleanup(self.patch_dir.stop)

    def test_tts_disabled_returns_none(self) -> None:
        with patch.object(Config, "VOICE_TTS_ENABLED", False):
            self.assertIsNone(VoiceService.attach_assistant_audio("你好"))

    def test_missing_edge_tts_falls_back_to_none_and_cleans_up(self) -> None:
        with patch.object(Config, "VOICE_TTS_ENABLED", True), \
                patch.dict(sys.modules, {"edge_tts": None}):
            self.assertIsNone(VoiceService.attach_assistant_audio("你好"))
        # 没有留下半成品文件。
        self.assertEqual(list(self.voice_dir.iterdir()), [])

    def test_success_returns_audio_metadata_and_writes_file(self) -> None:
        def fake_synthesize(text, out_path):
            Path(out_path).write_bytes(b"mp3-bytes")

        with patch.object(Config, "VOICE_TTS_ENABLED", True), \
                patch.object(VoiceService, "synthesize", side_effect=fake_synthesize), \
                patch.object(VoiceService, "probe_duration_ms", return_value=2100):
            audio = VoiceService.attach_assistant_audio("你好")
        self.assertEqual(audio["mime"], "audio/mpeg")
        self.assertEqual(audio["duration_ms"], 2100)
        self.assertTrue((self.voice_dir / audio["path"]).is_file())


class T21SpeechSanitizerTests(unittest.TestCase):
    """助手 TTS 边界 Markdown 清理：只影响朗读文本，不改存储/渲染。"""

    def test_markdown_formatting_removed_and_chinese_kept(self) -> None:
        text = ("# 标题\n## **小节**\n- 第一项\n1. 第二项\n> 引用\n"
                "这是**重点**和*强调*，以及 `code`。")
        cleaned = VoiceService.sanitize_speech_text(text)
        for expected in ("标题", "小节", "第一项", "第二项", "引用",
                         "这是重点和强调，以及 code。"):
            self.assertIn(expected, cleaned)
        for unwanted in ("**", "*强调*", "`code`", "# ", "- 第一",
                         "1. 第二", "> "):
            self.assertNotIn(unwanted, cleaned)

    def test_links_images_and_citations_keep_readable_labels(self) -> None:
        cleaned = VoiceService.sanitize_speech_text(
            "[文档](https://example.com) 和 ![架构图](img.png)，引用 [1](#cite-1:v1:c0)。")
        self.assertIn("文档 和 架构图", cleaned)
        self.assertIn("引用 1", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("](", cleaned)

    def test_meaningful_literal_symbols_are_preserved(self) -> None:
        text = "3 * 4 = 12；3*4 也一样；2 ** 3 是幂；通配符 *.* 保留。"
        self.assertEqual(VoiceService.sanitize_speech_text(text), text)
        self.assertEqual(VoiceService.sanitize_speech_text(">= 5 是阈值"), ">= 5 是阈值")

    def test_code_content_is_preserved_without_backticks(self) -> None:
        text = "```python\nprint('**x**')\n```\n行内 `a * b` 保留。"
        cleaned = VoiceService.sanitize_speech_text(text)
        self.assertIn("print('**x**')", cleaned)
        self.assertIn("a * b", cleaned)
        self.assertNotIn("```", cleaned)
        self.assertNotIn("`", cleaned)
        double = VoiceService.sanitize_speech_text("双反引号 ``code`` 也去掉。")
        self.assertIn("code", double)
        self.assertNotIn("`", double)

    def test_identifiers_and_dunders_are_preserved(self) -> None:
        cleaned = VoiceService.sanitize_speech_text(
            "__init__、file_name 与 __重要__、_强调_ 都保留可读文本。")
        self.assertIn("__init__", cleaned)
        self.assertIn("file_name", cleaned)
        self.assertIn("重要", cleaned)
        self.assertIn("强调", cleaned)
        self.assertNotIn("__重要__", cleaned)
        self.assertNotIn("_强调_", cleaned)

    def test_strikethrough_and_task_markers_are_removed(self) -> None:
        cleaned = VoiceService.sanitize_speech_text("- [x] 完成任务\n~~删除~~ 文本")
        self.assertIn("完成任务", cleaned)
        self.assertIn("删除 文本", cleaned)
        self.assertNotIn("[x]", cleaned)
        self.assertNotIn("~~", cleaned)

    def test_attach_assistant_audio_sanitizes_text_passed_to_tts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            voice_dir = Path(tmp) / "voice"
            voice_dir.mkdir()
            captured: dict = {}

            def fake_synthesize(text, out_path):
                captured["text"] = text
                Path(out_path).write_bytes(b"mp3")

            with patch.object(Config, "VOICE_DIR", str(voice_dir)), \
                    patch.object(Config, "VOICE_TTS_ENABLED", True), \
                    patch.object(VoiceService, "synthesize",
                                 side_effect=fake_synthesize), \
                    patch.object(VoiceService, "probe_duration_ms",
                                 return_value=1200):
                audio = VoiceService.attach_assistant_audio(
                    "# 标题\n**重点** 与 [文档](https://example.com)，3 * 4。")

        self.assertIsNotNone(audio)
        self.assertEqual(captured["text"], "标题\n重点 与 文档，3 * 4。")
        self.assertEqual(audio["mime"], "audio/mpeg")
        self.assertEqual(audio["duration_ms"], 1200)

    def test_attach_assistant_audio_skips_tts_when_no_speech_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            voice_dir = Path(tmp) / "voice"
            voice_dir.mkdir()
            with patch.object(Config, "VOICE_DIR", str(voice_dir)), \
                    patch.object(Config, "VOICE_TTS_ENABLED", True), \
                    patch.object(VoiceService, "synthesize") as synth:
                audio = VoiceService.attach_assistant_audio("###\n***")
        self.assertIsNone(audio)
        synth.assert_not_called()


class T21VoiceEndpointTests(T21VoiceBase):
    def _prepare(self) -> Path:
        """在隔离 VOICE_DIR 里放一个真实 WAV，返回其绝对路径。"""
        return make_wav(self.voice_dir / "prepared.wav", seconds=0.2)

    def test_voice_ask_persists_user_and_assistant_audio(self) -> None:
        wav = self._prepare()

        def fake_prepare(file_storage):
            return PreparedAudio(wav_path=str(wav), relative_path="prepared.wav",
                                 duration_ms=200)

        tts_file = self.voice_dir / "tts.mp3"
        tts_file.write_bytes(b"mp3")

        def fake_attach(text):
            return {"path": "tts.mp3", "mime": "audio/mpeg", "duration_ms": 999}

        with patch.object(VoiceService, "prepare_audio", side_effect=fake_prepare), \
                patch.object(VoiceService, "transcribe", return_value="语音转写文本"), \
                patch.object(VoiceService, "attach_assistant_audio", side_effect=fake_attach), \
                patch.object(AgentService, "_build_llm", return_value=object()), \
                patch("services.agent_service.create_agent",
                      side_effect=lambda **kw: FakeAgent(["回答内容"])), \
                patch("services.agent_service.RetrievalService.search", return_value=[]):
            resp = self.client.post(
                "/api/voice/ask",
                data={"audio": (io.BytesIO(b"fake-webm"), "rec.webm"),
                      "session_id": str(self.session.id)},
                headers=self.headers, content_type="multipart/form-data")
            raw = resp.get_data()  # 流式响应必须在此消费，保证 patch 仍生效

        self.assertEqual(resp.status_code, 200)
        events = parse_sse(raw)
        self.assertEqual(events[0], {"type": "voice", "role": "user",
                                     "text": "语音转写文本"})
        self.assertTrue(any(e["type"] == "token" for e in events))
        done = [e for e in events if e["type"] == "done"]
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["status"], "completed")

        user = self.persisted_user()
        self.assertEqual(user.content, "语音转写文本")
        self.assertEqual(user.audio_path, "prepared.wav")
        self.assertEqual(user.audio_mime, "audio/wav")
        self.assertEqual(user.audio_duration_ms, 200)
        assistant = self.persisted_assistant()
        self.assertEqual(assistant.status, ChatMessage.STATUS_COMPLETED)
        self.assertEqual(assistant.audio_path, "tts.mp3")
        self.assertEqual(assistant.audio_mime, "audio/mpeg")

    def test_tts_failure_keeps_text_answer(self) -> None:
        wav = self._prepare()

        def fake_prepare(file_storage):
            return PreparedAudio(wav_path=str(wav), relative_path="prepared.wav",
                                 duration_ms=200)

        with patch.object(VoiceService, "prepare_audio", side_effect=fake_prepare), \
                patch.object(VoiceService, "transcribe", return_value="问题"), \
                patch.object(VoiceService, "attach_assistant_audio", return_value=None), \
                patch.object(AgentService, "_build_llm", return_value=object()), \
                patch("services.agent_service.create_agent",
                      side_effect=lambda **kw: FakeAgent(["纯文本回答"])), \
                patch("services.agent_service.RetrievalService.search", return_value=[]):
            resp = self.client.post(
                "/api/voice/ask",
                data={"audio": (io.BytesIO(b"fake-webm"), "rec.webm"),
                      "session_id": str(self.session.id)},
                headers=self.headers, content_type="multipart/form-data")
            raw = resp.get_data()  # 流式响应必须在此消费，保证 patch 仍生效

        events = parse_sse(raw)
        done = [e for e in events if e["type"] == "done"][0]
        self.assertEqual(done["status"], "completed")
        assistant = self.persisted_assistant()
        self.assertIsNone(assistant.audio_path)  # 纯文本回退
        self.assertIn("纯文本回答", assistant.content)

    def test_voice_ask_requires_session_ownership(self) -> None:
        other = User(username="t21_other", password=AuthService.md5("x"),
                     nickname="other", role="user", status=1)
        db.session.add(other)
        db.session.commit()
        other_session = ChatSession(user_id=other.id, title="x")
        db.session.add(other_session)
        db.session.commit()

        resp = self.client.post(
            "/api/voice/ask",
            data={"audio": (io.BytesIO(b"fake-webm"), "rec.webm"),
                  "session_id": str(other_session.id)},
            headers=self.headers, content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertNotEqual(body["code"], 0)
        self.assertIn("会话不存在", body["msg"])

    def test_orphan_wav_is_cleaned_when_stream_aborts_early(self) -> None:
        wav = self._prepare()

        def fake_prepare(file_storage):
            return PreparedAudio(wav_path=str(wav), relative_path="prepared.wav",
                                 duration_ms=200)

        def fake_abort(*args, **kwargs):
            yield AgentService._sse({"type": "error", "msg": "早退"})

        with patch.object(VoiceService, "prepare_audio", side_effect=fake_prepare), \
                patch.object(VoiceService, "transcribe", return_value="文本"), \
                patch.object(AgentService, "stream_answer", side_effect=fake_abort):
            resp = self.client.post(
                "/api/voice/ask",
                data={"audio": (io.BytesIO(b"fake-webm"), "rec.webm"),
                      "session_id": str(self.session.id)},
                headers=self.headers, content_type="multipart/form-data")

        events = parse_sse(resp.data)
        self.assertEqual(events[0]["type"], "voice")
        # 没有消息引用该 WAV，结束时被清理。
        self.assertFalse(wav.exists())


class T21VoiceAudioFetchTests(T21VoiceBase):
    def _voice_message(self, audio_path: str, user: User | None = None) -> ChatMessage:
        owner = user or self.user
        if user is None:
            session = self.session
        else:
            session = ChatSession(user_id=owner.id, title="x")
            db.session.add(session)
            db.session.commit()
        msg = ChatMessage(session_id=session.id, role="user", content="语音",
                          audio_path=audio_path, audio_mime="audio/wav",
                          audio_duration_ms=100)
        db.session.add(msg)
        db.session.commit()
        return msg

    def test_owner_can_fetch_audio(self) -> None:
        wav = make_wav(self.voice_dir / "owned.wav", seconds=0.1)
        msg = self._voice_message("owned.wav")
        resp = self.client.get(f"/api/voice/audio/{msg.id}", headers=self.headers)
        try:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.data, wav.read_bytes())
        finally:
            resp.close()

    def test_non_owner_gets_404(self) -> None:
        wav = make_wav(self.voice_dir / "owned.wav", seconds=0.1)
        other = User(username="t21_other2", password=AuthService.md5("x"),
                     nickname="o", role="user", status=1)
        db.session.add(other)
        db.session.commit()
        msg = self._voice_message("owned.wav", user=other)
        other_headers = {"Authorization": f"Bearer {AuthService.create_token(other)}"}
        # 本人可读，他人（这里用 owner 之外的头）不可读。
        resp = self.client.get(f"/api/voice/audio/{msg.id}", headers=self.headers)
        self.assertEqual(resp.status_code, 404)
        # 反向：owner 自己的消息用 other 的头也 404。
        own = self._voice_message("owned.wav")
        resp = self.client.get(f"/api/voice/audio/{own.id}", headers=other_headers)
        self.assertEqual(resp.status_code, 404)

    def test_missing_file_is_404(self) -> None:
        msg = self._voice_message("missing.wav")
        resp = self.client.get(f"/api/voice/audio/{msg.id}", headers=self.headers)
        self.assertEqual(resp.status_code, 404)

    def test_path_traversal_is_rejected(self) -> None:
        secret = Path(self.tmp.name) / "secret.txt"
        secret.write_text("SECRET", encoding="utf-8")
        msg = self._voice_message("../secret.txt")
        resp = self.client.get(f"/api/voice/audio/{msg.id}", headers=self.headers)
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"SECRET", resp.data)


class T21SessionDeletionTests(T21VoiceBase):
    def test_delete_session_removes_audio_files(self) -> None:
        wav = make_wav(self.voice_dir / "to-delete.wav", seconds=0.1)
        msg = ChatMessage(session_id=self.session.id, role="user", content="语音",
                          audio_path="to-delete.wav", audio_mime="audio/wav",
                          audio_duration_ms=100)
        db.session.add(msg)
        db.session.commit()
        self.assertTrue(wav.exists())

        resp = self.client.delete(
            f"/api/chat/sessions/{self.session.id}", headers=self.headers)
        self.assertEqual(resp.get_json()["code"], 0)
        self.assertFalse(wav.exists())
        self.assertIsNone(db.session.get(ChatSession, self.session.id))


class T21SqlContractTests(unittest.TestCase):
    def test_migration_and_init_sql_contain_voice_columns(self) -> None:
        up = (SERVER_DIR / "sql" / "migrations"
              / "20261208_t21_voice_audio_up.sql").read_text(encoding="utf-8")
        down = (SERVER_DIR / "sql" / "migrations"
                / "20261208_t21_voice_audio_down.sql").read_text(encoding="utf-8")
        init = (SERVER_DIR / "sql" / "init.sql").read_text(encoding="utf-8")
        for token in ("audio_path", "audio_mime", "audio_duration_ms"):
            self.assertIn(token, up)
            self.assertIn(token, init)
        for token in ("DROP COLUMN audio_path", "DROP COLUMN audio_mime",
                      "DROP COLUMN audio_duration_ms"):
            self.assertIn(token, down)
        self.assertEqual(ChatMessage.__tablename__, "t_chat_message")


class T21FrontendContractTests(unittest.TestCase):
    """前端接线存在性检查；真实浏览器交互由 smoke 脚本单独报告。"""

    def test_voice_wiring_exists(self) -> None:
        types = (CLIENT_DIR / "src" / "api" / "types.ts").read_text(encoding="utf-8")
        sse = (CLIENT_DIR / "src" / "utils" / "sse.ts").read_text(encoding="utf-8")
        chat = (CLIENT_DIR / "src" / "views" / "chat" / "Chat.vue").read_text(
            encoding="utf-8")
        api = (CLIENT_DIR / "src" / "api" / "index.ts").read_text(encoding="utf-8")
        message = (CLIENT_DIR / "src" / "components" / "MessageItem.vue").read_text(
            encoding="utf-8")
        audio = (CLIENT_DIR / "src" / "utils" / "audio.ts").read_text(encoding="utf-8")

        for text in ("VoiceAudio", "audio?: VoiceAudio", "duration_ms"):
            self.assertIn(text, types, text)
        self.assertIn("askVoiceStream", sse)
        for text in ("sendVoice", "VoiceRecorder", "askVoiceStream"):
            self.assertIn(text, chat, text)
        self.assertIn("voiceApi", api)
        self.assertIn("VoicePlayer", message)
        for text in ("MediaRecorder", "getUserMedia", "fetchAudioBlobUrl"):
            self.assertIn(text, audio, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
