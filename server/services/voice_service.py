"""语音消息服务：校验/归一化/转写/合成/清理。

职责边界：
* ``prepare_audio``：把浏览器上传的录音落成临时文件，用 ffprobe 校验时长边界，
  再用 ffmpeg 归一化为 16k 单声道 PCM WAV（该 WAV 同时作为可播放音频与 ASR 输入）。
* ``transcribe``：按 ``Config.VOICE_ASR_PROVIDER`` 调用 DeepSeek ASR（或离线冒烟 fake）。
* ``attach_assistant_audio``：为助手文字回答合成 TTS（可选依赖 edge-tts），失败回退纯文本。
* 文件清理：只在业务失败路径删除已落盘但未被数据库引用的文件；被消息引用后的
  文件由会话删除接口统一清理，这里不再重复判断。
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass

from config import Config
from services.asr import AsrError, transcribe_deepseek

logger = logging.getLogger(__name__)

# 浏览器 MediaRecorder 常见产物与常见音频格式；最终能否解析由 ffprobe 决定，
# 扩展名白名单只做第一道过滤，避免把任意文件交给 ffmpeg。
ALLOWED_AUDIO_EXTENSIONS = (
    ".webm", ".ogg", ".oga", ".opus", ".mp4", ".m4a", ".wav", ".mp3",
    ".aac", ".flac",
)


class VoiceError(ValueError):
    """语音处理失败；消息面向最终用户，应可直接展示。"""


@dataclass
class PreparedAudio:
    """归一化后的用户录音。"""

    wav_path: str        # 归一化 WAV 的绝对路径
    relative_path: str   # 相对 VOICE_DIR 的文件名（写入数据库，不含用户输入）
    duration_ms: int


# 仅用于助手 TTS 的 Markdown 展示语法清理；数据库/前端 Markdown 与引用保持不变。
# 正则有意保持保守：只删除成对的强调标记，保留 3 * 4、3*4、2 ** 3、__init__
# 这类有意义的字面符号和标识符；代码块/行内代码先换成占位符，最后原样还原。
_SPEECH_FENCED_CODE_RE = re.compile(
    r"(?P<fence>```|~~~)[^\n]*\n?(?P<body>.*?)(?P=fence)", re.S)
_SPEECH_INLINE_CODE_RE = re.compile(
    r"(?P<ticks>`+)(?P<body>[^\n]+?)(?P=ticks)")
_SPEECH_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_SPEECH_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_SPEECH_REF_LINK_RE = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_SPEECH_BOLD_ITALIC_RE = re.compile(
    r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*", re.S)
_SPEECH_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.S)
_SPEECH_ITALIC_RE = re.compile(
    r"(?<![*A-Za-z0-9_])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![*A-Za-z0-9_])")
_SPEECH_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~", re.S)
_SPEECH_UNDER_BOLD_RE = re.compile(r"__(?=\S)(.+?)(?<=\S)__", re.S)
_SPEECH_UNDER_ITALIC_RE = re.compile(
    r"(?<![A-Za-z0-9_])_(?=\S)([^_\n]+?)(?<=\S)_(?![A-Za-z0-9_])")
_SPEECH_ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>])")
_SPEECH_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_SPEECH_HEADING_ONLY_RE = re.compile(r"^\s{0,3}#{1,6}\s*$")
_SPEECH_BLOCKQUOTE_RE = re.compile(r"^\s{0,3}>(?:\s|$)")
_SPEECH_UL_RE = re.compile(r"^\s{0,3}[-*+]\s+")
_SPEECH_OL_RE = re.compile(r"^\s{0,3}\d{1,3}[.)]\s+")
_SPEECH_TASK_RE = re.compile(r"^\[[ xX]\]\s*")
_SPEECH_RULE_RE = re.compile(
    r"^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,}|(?:=\s*){3,})$")
_SPEECH_CODE_TOKEN_RE = re.compile(r"\x00C(\d+)\x00")
_SPEECH_CJK_OR_SPACE_RE = re.compile(r"[\s\u4e00-\u9fff]")
_SPEECH_MEANINGFUL_INNER_RE = re.compile(r"[A-Za-z\u4e00-\u9fff]")


def _sanitize_speech_text(text: str) -> str:
    """把助手 Markdown 展示语法清理成适合 TTS 朗读的纯文本。

    只在助手语音合成边界调用；不改数据库中的 Markdown、前端渲染或引用。代码块和
    行内代码先保护，避免误删其中的 *、反引号；链接只保留可读标签；标题/列表/引用
    前缀不朗读；``3 * 4`` 这类有意义的符号保持原样。
    """
    if not text:
        return ""

    protected: list[str] = []

    def hold_fence(match: re.Match) -> str:
        protected.append(match.group("body"))
        return f"\x00C{len(protected) - 1}\x00"

    def hold_inline_code(match: re.Match) -> str:
        protected.append(match.group("body"))
        return f"\x00C{len(protected) - 1}\x00"

    text = _SPEECH_FENCED_CODE_RE.sub(hold_fence, text)
    text = _SPEECH_INLINE_CODE_RE.sub(hold_inline_code, text)

    # 图片/链接只保留标签；[1](#cite-...) 会朗读为“1”，链接目标不朗读。
    text = _SPEECH_IMAGE_RE.sub(r"\1", text)
    text = _SPEECH_LINK_RE.sub(r"\1", text)
    text = _SPEECH_REF_LINK_RE.sub(r"\1", text)

    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if _SPEECH_RULE_RE.match(line) or _SPEECH_HEADING_ONLY_RE.match(line):
            continue
        while _SPEECH_BLOCKQUOTE_RE.match(line):
            line = _SPEECH_BLOCKQUOTE_RE.sub("", line, count=1)
        line = _SPEECH_HEADING_RE.sub("", line, count=1)
        line = _SPEECH_UL_RE.sub("", line, count=1)
        line = _SPEECH_OL_RE.sub("", line, count=1)
        line = _SPEECH_TASK_RE.sub("", line, count=1)
        line = line.strip()
        if line:
            lines.append(line)
    text = "\n".join(lines)

    def keep_italic(match: re.Match) -> str:
        # 只清理包含字母/汉字的成对强调；*.*、*3* 等有意义的字面符号保持原样。
        inner = match.group(1)
        return inner if _SPEECH_MEANINGFUL_INNER_RE.search(inner) else match.group(0)

    text = _SPEECH_BOLD_ITALIC_RE.sub(r"\1", text)
    text = _SPEECH_BOLD_RE.sub(r"\1", text)
    text = _SPEECH_STRIKE_RE.sub(r"\1", text)
    text = _SPEECH_ITALIC_RE.sub(keep_italic, text)

    def keep_dunder(match: re.Match) -> str:
        # __init__ / __name__ 等标识符保留；__重点__ / __hello world__ 才按加粗清理。
        inner = match.group(1)
        return inner if _SPEECH_CJK_OR_SPACE_RE.search(inner) else match.group(0)

    text = _SPEECH_UNDER_BOLD_RE.sub(keep_dunder, text)
    text = _SPEECH_UNDER_ITALIC_RE.sub(keep_italic, text)

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = _SPEECH_ESCAPE_RE.sub(r"\1", text)

    # 代码内容最后还原，保留其中的 *、反引号和缩进，只去掉 Markdown 代码围栏/反引号。
    text = _SPEECH_CODE_TOKEN_RE.sub(
        lambda match: protected[int(match.group(1))], text)
    return text.strip()


class VoiceService:
    """语音消息处理。全部为静态方法，无实例状态。"""

    @classmethod
    def enabled(cls) -> bool:
        return bool(Config.VOICE_ENABLED)

    @classmethod
    def _ensure_dir(cls) -> str:
        root = os.path.realpath(Config.VOICE_DIR)
        os.makedirs(root, exist_ok=True)
        return root

    @staticmethod
    def _creationflags() -> int:
        return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    @staticmethod
    def _safe_extension(filename: str) -> str:
        return os.path.splitext((filename or "").strip())[1].lower()

    @staticmethod
    def _safe_unlink(abs_path: str | None) -> None:
        try:
            if abs_path and os.path.isfile(abs_path):
                os.unlink(abs_path)
        except OSError:
            pass

    @classmethod
    def unsupported_type_message(cls) -> str:
        return ("音频格式不支持：仅支持 "
                + "、".join(ext.lstrip(".") for ext in ALLOWED_AUDIO_EXTENSIONS))

    @classmethod
    def size_limit_message(cls) -> str:
        return f"录音大小超过限制：最大 {Config.VOICE_MAX_BYTES / (1024 * 1024):g}MB"

    @classmethod
    def probe_duration_ms(cls, path: str) -> int:
        """用 ffprobe 读取媒体时长（毫秒）；解析失败或时长为 0 时抛 VoiceError。"""
        cmd = [Config.VOICE_FFPROBE_PATH, "-v", "error",
               "-show_entries", "format=duration",
               "-of", "default=noprint_wrappers=1:nokey=1", path]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  creationflags=cls._creationflags(), timeout=30)
        except FileNotFoundError as exc:
            raise VoiceError("未找到 FFprobe，请安装 FFmpeg 并加入 PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise VoiceError("音频解析超时，文件可能已损坏") from exc
        if proc.returncode != 0:
            raise VoiceError("无法解析音频，请确认录音文件完整且受支持")
        try:
            seconds = float((proc.stdout or "").strip())
        except ValueError as exc:
            raise VoiceError("无法读取音频时长") from exc
        if seconds <= 0:
            raise VoiceError("录音内容为空")
        return int(round(seconds * 1000))

    @classmethod
    def normalize_to_wav(cls, src: str, dst: str) -> None:
        """用 ffmpeg 把任意可读音频转成 16k 单声道 PCM WAV。"""
        cmd = [Config.VOICE_FFMPEG_PATH, "-y", "-i", src,
               "-ar", str(Config.VOICE_SAMPLE_RATE), "-ac", "1",
               "-c:a", "pcm_s16le", dst]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  creationflags=cls._creationflags(), timeout=120)
        except FileNotFoundError as exc:
            raise VoiceError("未找到 FFmpeg，请安装并加入 PATH 后再使用语音消息") from exc
        except subprocess.TimeoutExpired as exc:
            raise VoiceError("音频转换超时，请尝试更短的录音") from exc
        if proc.returncode != 0:
            raise VoiceError("音频转换失败，请确认录音格式受支持")

    @classmethod
    def prepare_audio(cls, file_storage) -> PreparedAudio:
        """校验并归一化上传录音，返回 PreparedAudio；失败时清理所有临时文件。"""
        if not cls.enabled():
            raise VoiceError("语音消息未启用")
        ext = cls._safe_extension(getattr(file_storage, "filename", "") or "")
        if ext not in ALLOWED_AUDIO_EXTENSIONS:
            raise VoiceError(cls.unsupported_type_message())

        root = cls._ensure_dir()
        tmp_dir = tempfile.mkdtemp(prefix="eqa-voice-", dir=root)
        tmp_path = os.path.join(tmp_dir, f"upload{ext}")
        name = uuid.uuid4().hex + ".wav"
        wav_path = os.path.join(root, name)
        duration_ms = 0
        try:
            size = 0
            with open(tmp_path, "wb") as out:
                while True:
                    chunk = file_storage.stream.read(256 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > Config.VOICE_MAX_BYTES:
                        raise VoiceError(cls.size_limit_message())
                    out.write(chunk)
            if size == 0:
                raise VoiceError("录音内容为空")

            duration_ms = cls.probe_duration_ms(tmp_path)
            seconds = duration_ms / 1000.0
            if seconds > Config.VOICE_MAX_DURATION_SECONDS:
                raise VoiceError(
                    f"录音时长超过上限：最大 {Config.VOICE_MAX_DURATION_SECONDS:g} 秒")
            if seconds < Config.VOICE_MIN_DURATION_SECONDS:
                raise VoiceError("录音时长过短，请重新录制")
            cls.normalize_to_wav(tmp_path, wav_path)
        except BaseException:
            # 归一化失败或中途异常：不留下半成品 WAV。
            cls._safe_unlink(wav_path)
            raise
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return PreparedAudio(wav_path=wav_path, relative_path=name,
                             duration_ms=duration_ms)

    @classmethod
    def transcribe(cls, wav_path: str) -> str:
        """按配置的提供方转写归一化 WAV，返回文本；失败抛 VoiceError。"""
        provider = Config.VOICE_ASR_PROVIDER
        if provider == "deepseek":
            try:
                return transcribe_deepseek(wav_path)
            except AsrError as exc:
                raise VoiceError(str(exc)) from exc
        if provider == "fake":
            # 仅离线冒烟：不访问任何外部服务。
            return "这是离线冒烟测试的语音转写结果"
        raise VoiceError(f"不支持的语音识别提供方：{provider}")

    @staticmethod
    def sanitize_speech_text(text: str) -> str:
        """把助手 Markdown 清理为适合 TTS 朗读的纯文本；仅语音边界使用。"""
        return _sanitize_speech_text(text)

    @classmethod
    def synthesize(cls, text: str, out_path: str) -> None:
        """用 edge-tts（可选依赖）合成语音；不可用或失败抛 VoiceError。"""
        if not Config.VOICE_TTS_ENABLED:
            raise VoiceError("语音回复已关闭")
        try:
            import edge_tts  # noqa: PLC0415 可选依赖延迟导入
        except ImportError as exc:
            raise VoiceError("未安装可选依赖 edge-tts，无法生成语音回复") from exc
        import asyncio  # noqa: PLC0415

        try:
            communicate = edge_tts.Communicate(
                text, Config.VOICE_TTS_VOICE, rate=Config.VOICE_TTS_RATE)
            asyncio.run(communicate.save(out_path))
        except Exception as exc:  # noqa: BLE001 edge-tts 抛出的异常类型不稳定
            raise VoiceError(f"语音合成失败：{exc}") from exc

    @classmethod
    def attach_assistant_audio(cls, text: str) -> dict | None:
        """为助手文字回答生成 TTS 音频并落盘。

        失败（未启用/未安装/合成出错）返回 None，由调用方保持纯文本展示，绝不
        因此影响文字回答；落盘后的半成品文件在失败时立即删除。

        :return: {"path": 相对文件名, "mime": ..., "duration_ms": ...} 或 None
        """
        if not Config.VOICE_TTS_ENABLED:
            return None
        root = cls._ensure_dir()
        name = uuid.uuid4().hex + ".mp3"
        out_path = os.path.join(root, name)
        try:
            speech_text = cls.sanitize_speech_text(text)
            if not speech_text:
                return None
            cls.synthesize(speech_text, out_path)
            duration_ms = cls.probe_duration_ms(out_path)
        except VoiceError as exc:
            logger.warning("TTS 失败，回退为纯文本：%s", exc)
            cls._safe_unlink(out_path)
            return None
        except Exception as exc:  # noqa: BLE001 防御性回退，不拖垮回答
            logger.warning("TTS 异常，回退为纯文本：%s", exc)
            cls._safe_unlink(out_path)
            return None
        return {"path": name, "mime": "audio/mpeg", "duration_ms": duration_ms}

    @classmethod
    def delete_audio_file(cls, relative_path: str | None) -> None:
        """按相对 VOICE_DIR 的文件名安全删除语音文件；越界或缺失直接忽略。"""
        if not relative_path:
            return
        try:
            root = os.path.realpath(Config.VOICE_DIR)
            candidate = os.path.realpath(os.path.join(root, relative_path))
        except (OSError, ValueError):
            return
        if os.path.commonpath([root, candidate]) != root:
            logger.warning("拒绝删除越界语音路径：%s", relative_path)
            return
        cls._safe_unlink(candidate)
