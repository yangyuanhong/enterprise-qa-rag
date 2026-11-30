"""T21 语音消息：隔离浏览器录音验收（真实 Vue UI + 假麦克风）。

默认：mock ASR/Agent/TTS，全程离线。
``--real-providers``：只 mock RAG Agent；ASR 调用配置的真实 DeepSeek，TTS 调用配置的
真实 edge-tts；麦克风输入为本地 SAPI 合成的非敏感普通话，绝不发送真实资料。

覆盖：登录 → /chat → 假麦克风录音 → 停止 → 试听 → 发送 → 服务端转写 →
用户/助手两侧语音气泡 → 点击播放。

隔离边界：
* 数据库用本次运行的 SQLite 文件（不连接 MySQL、不碰真实库）；
* 后端由本脚本 ``--serve`` 子进程提供；真实模式下只把合成语音/合成文本发给
  DeepSeek ASR / edge-tts，不发送任何已有知识、聊天或用户录音；
* 前端用 Vite 开发服务指向隔离后端，端口只在 5500-5599 / 5273-5373 内挑选，
  不占用、不停止 5000/5173 上可能运行的任何服务；
* 假麦克风音频由脚本生成，只写 ``server/tests/.runtime/t21-browser``；
* 不读取/打印任何凭据，不提交 git。

用法（仓库根目录）：
    $env:PYTHONIOENCODING='utf-8'
    server/.venv/Scripts/python.exe server/tests/tools/t21_browser_voice_acceptance.py
    server/.venv/Scripts/python.exe server/tests/tools/t21_browser_voice_acceptance.py --real-providers
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
REPO_DIR = SERVER_DIR.parent
CLIENT_DIR = REPO_DIR / "client"
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "t21-browser"
REPORT_PATH = RUNTIME_DIR / "t21_browser_voice_report.json"
VENV_PYTHON = SERVER_DIR / ".venv" / "Scripts" / "python.exe"
VITE_CONFIG = "tests/vite.phasea.config.ts"

TEST_USERNAME = "t21_voice_user"
# 只存在于本次隔离 SQLite 的临时口令，不是任何真实账号。
TEST_PASSWORD = "t21-local-only"
FAKE_TRANSCRIPT = "这是浏览器语音验收的合成转写文本。"
FAKE_ANSWER = "这是隔离验收的合成回答。"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import ChatMessage, ChatSession, KnowledgeBase, User  # noqa: E402
from services.agent_service import AgentService  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.voice_service import VoiceService  # noqa: E402


def log(message: str) -> None:
    print(f"[t21-browser] {message}", flush=True)


# ---------------------------------------------------------------------------
# --serve 模式使用的 mock（只在隔离子进程里加载）
# ---------------------------------------------------------------------------

def _fake_transcribe(wav_path: str) -> str:  # noqa: ARG001
    """mock ASR：不访问 DeepSeek；延迟 1.2s 便于浏览器验收观察真实 pending 状态。"""
    time.sleep(1.2)
    return FAKE_TRANSCRIPT


def _fake_attach_assistant_audio(text: str) -> dict | None:  # noqa: ARG001
    """mock TTS：把预生成 WAV 复制进 VOICE_DIR，返回可播放元数据。"""
    source = os.environ.get("T21_FAKE_TTS_WAV", "")
    if not source or not os.path.isfile(source):
        return None
    os.makedirs(Config.VOICE_DIR, exist_ok=True)
    name = f"tts-{uuid.uuid4().hex}.wav"
    shutil.copyfile(source, os.path.join(Config.VOICE_DIR, name))
    with wave.open(source, "rb") as wav:
        duration_ms = int(round(wav.getnframes() / wav.getframerate() * 1000))
    return {"path": name, "mime": "audio/wav", "duration_ms": duration_ms}


def _fake_stream_answer(session_id: int, question: str, kb_id=None, doc_ids=None,
                        user_audio=None):
    """mock Agent：落库 user/assistant 并发出与真实 stream_answer 相同结构的事件。"""
    user = ChatMessage(session_id=session_id, role="user", content=question)
    if user_audio:
        user.audio_path = user_audio.get("path")
        user.audio_mime = user_audio.get("mime", "")
        user.audio_duration_ms = int(user_audio.get("duration_ms") or 0)
    assistant = ChatMessage(session_id=session_id, role="assistant",
                            content=FAKE_ANSWER,
                            status=ChatMessage.STATUS_COMPLETED)
    db.session.add_all([user, assistant])
    db.session.commit()
    session = db.session.get(ChatSession, session_id)
    if session is not None:
        if session.title == "新对话":
            session.title = question[:20]
        session.updated_at = datetime.now()
        db.session.commit()
    yield AgentService._sse({"type": "token", "content": FAKE_ANSWER})
    yield AgentService._sse({"type": "sources", "sources": [], "answer": FAKE_ANSWER})
    yield AgentService._sse({"type": "done", "message_id": assistant.id,
                             "status": ChatMessage.STATUS_COMPLETED})


def serve_main() -> int:
    """隔离子进程：SQLite + 按模式选择真实/mock ASR、TTS 与 mock Agent。"""
    real_providers = os.environ.get("T21_REAL_PROVIDERS") == "1"
    db_path = os.environ["T21_DB_PATH"]
    Config.SQLALCHEMY_DATABASE_URI = f"sqlite:///{db_path}"
    Config.SQLALCHEMY_ENGINE_OPTIONS = {
        "connect_args": {"check_same_thread": False, "timeout": 30},
    }
    Config.JWT_SECRET = os.environ["T21_JWT_SECRET"]
    Config.JWT_EXPIRE_HOURS = 1
    Config.APP_ENV = "development"
    Config.DEBUG = False
    Config.INTEGRATION_ENABLED = False
    Config.VOICE_ENABLED = True
    Config.VOICE_TTS_ENABLED = True
    if not real_providers:
        Config.VOICE_ASR_PROVIDER = "fake"
    Config.QUERY_REWRITE_ENABLED = False
    Config.VOICE_DIR = os.environ["T21_VOICE_DIR"]
    Config.UPLOAD_DIR = os.environ["T21_UPLOAD_DIR"]
    os.makedirs(Config.VOICE_DIR, exist_ok=True)
    os.makedirs(Config.UPLOAD_DIR, exist_ok=True)

    # 必须在 import app 之前替换 mock；真实模式只 mock RAG Agent，ASR/TTS 用配置实现。
    if not real_providers:
        VoiceService.transcribe = _fake_transcribe
        VoiceService.attach_assistant_audio = _fake_attach_assistant_audio
    AgentService.stream_answer = _fake_stream_answer

    from app import create_app
    from waitress import serve

    app = create_app()
    with app.app_context():
        db.create_all()
        if User.query.filter_by(username=TEST_USERNAME).first() is None:
            db.session.add(User(
                username=TEST_USERNAME,
                password=AuthService.hash_password(TEST_PASSWORD),
                nickname="T21 语音验收",
                role="user", status=1))
            db.session.add(KnowledgeBase(
                name="T21 隔离知识库",
                description="仅用于语音消息隔离验收"))
            db.session.commit()
    serve(app, host="127.0.0.1", port=int(os.environ["T21_PORT"]), threads=4)
    return 0


# ---------------------------------------------------------------------------
# 编排模式
# ---------------------------------------------------------------------------

def guard_runtime() -> None:
    runtime = RUNTIME_DIR.resolve()
    tests_dir = (SERVER_DIR / "tests").resolve()
    if not runtime.is_relative_to(tests_dir):
        raise SystemExit(f"拒绝使用非隔离运行目录：{runtime}")


def reset_runtime() -> None:
    guard_runtime()
    if RUNTIME_DIR.exists():
        shutil.rmtree(RUNTIME_DIR, onerror=_rmtree_retry)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    (RUNTIME_DIR / "artifacts").mkdir(parents=True, exist_ok=True)
    (RUNTIME_DIR / "uploads").mkdir(parents=True, exist_ok=True)


def _rmtree_retry(func, path, exc_info):  # noqa: ARG001
    time.sleep(0.4)
    if os.path.exists(path):
        os.chmod(path, 0o666)
    func(path)


def make_tone(path: Path, seconds: float, rate: int, frequency: float = 440.0,
              amplitude: int = 6000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        frames = bytearray()
        for i in range(int(rate * seconds)):
            value = int(amplitude * math.sin(2 * math.pi * frequency * i / rate))
            frames += value.to_bytes(2, "little", signed=True)
        wav.writeframes(bytes(frames))
    return path


def make_synthetic_mandarin_wav(path: Path) -> Path:
    """用 Windows SAPI 本地合成一句非敏感普通话，并转成 48k 单声道 WAV。

    只生成合成测试语句，不读取任何用户录音；用于真实 ASR 的麦克风输入。
    """
    source = path.with_name("sapi-source-zh.wav")
    script_path = path.with_name("sapi-gen.ps1")
    text = "你好，这是语音验收测试。"
    script_path.write_text(
        "Add-Type -AssemblyName System.Speech\n"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
        "try { $s.SelectVoice('Microsoft Huihui Desktop') } catch {\n"
        "  $v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'zh-*' } | Select-Object -First 1\n"
        "  if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }\n"
        "}\n"
        f"$s.SetOutputToWaveFile('{source}')\n"
        f"$s.Speak('{text}')\n"
        "$s.Dispose()\n",
        encoding="utf-8-sig")
    powershell = shutil.which("powershell") or "powershell.exe"
    subprocess.run([powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(script_path)],
                   check=True, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=120)
    subprocess.run([Config.VOICE_FFMPEG_PATH, "-y", "-i", str(source),
                    "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(path)],
                   check=True, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=120)
    return path


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def pick_port(preferred: int, start: int, end: int,
              exclude: set[int] | None = None) -> int:
    exclude = exclude or set()
    candidates = ([preferred] if preferred else []) + [
        p for p in range(start, end + 1) if p != preferred]
    for port in candidates:
        if port in exclude or port in (5000, 5173):
            continue
        if port_free(port):
            return port
    raise SystemExit(f"没有可用端口：{start}-{end}")


def wait_http(url: str, timeout: float = 120) -> None:
    import urllib.request
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status < 500:
                    return
        except Exception as exc:  # noqa: BLE001 启动窗口内允许失败
            last = exc
        time.sleep(0.4)
    raise RuntimeError(f"等待 {url} 超时：{last}")


class ManagedProcess:
    def __init__(self, name: str, args: list[str], cwd: Path,
                 env: dict[str, str], log_path: Path) -> None:
        self.name = name
        self.log_path = log_path
        self._log = log_path.open("w", encoding="utf-8")
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            args, cwd=cwd, env=env, stdout=self._log, stderr=subprocess.STDOUT,
            creationflags=creationflags)

    def stop(self, timeout: float = 20) -> None:
        if self.proc.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
                try:
                    self.proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=10)
            else:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=10)
        try:
            self._log.close()
        except Exception:  # noqa: BLE001
            pass


def base_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "PYTHONIOENCODING": "utf-8",
        "APP_ENV": "development",
        "DEBUG": "0",
        "INTEGRATION_ENABLED": "0",
    })
    return env


def start_backend(server_port: int, db_path: Path, voice_dir: Path,
                  tts_wav: Path | None, jwt_secret: str,
                  real_providers: bool = False) -> ManagedProcess:
    env = base_env()
    env.update({
        "T21_DB_PATH": str(db_path),
        "T21_VOICE_DIR": str(voice_dir),
        "T21_UPLOAD_DIR": str(RUNTIME_DIR / "uploads"),
        "T21_JWT_SECRET": jwt_secret,
        "T21_PORT": str(server_port),
    })
    if real_providers:
        env["T21_REAL_PROVIDERS"] = "1"
    else:
        env["T21_FAKE_TTS_WAV"] = str(tts_wav)
    process = ManagedProcess(
        "backend", [str(VENV_PYTHON), str(Path(__file__).resolve()), "--serve"],
        SERVER_DIR, env, RUNTIME_DIR / "backend.log")
    try:
        wait_http(f"http://127.0.0.1:{server_port}/api/health", timeout=90)
    except Exception:
        process.stop()
        raise
    mode = "real ASR/TTS + mock Agent" if real_providers else "mock ASR/Agent/TTS"
    log(f"隔离后端已启动：http://127.0.0.1:{server_port}（SQLite + {mode}）")
    return process


def start_vite(client_port: int, server_port: int) -> ManagedProcess:
    npm = shutil.which("npm") or "npm.cmd"
    env = os.environ.copy()
    env["PHASEA_API_TARGET"] = f"http://127.0.0.1:{server_port}"
    env["PHASEA_CLIENT_PORT"] = str(client_port)
    process = ManagedProcess(
        "vite",
        ["cmd.exe", "/c", npm, "run", "dev", "--",
         "--config", VITE_CONFIG, "--host", "127.0.0.1",
         "--port", str(client_port), "--strictPort"],
        CLIENT_DIR, env, RUNTIME_DIR / "vite.log")
    try:
        wait_http(f"http://127.0.0.1:{client_port}/", timeout=150)
    except Exception:
        process.stop()
        raise
    log(f"Vite 已启动：http://127.0.0.1:{client_port}")
    return process


def screenshot(page, name: str) -> str:
    path = RUNTIME_DIR / "artifacts" / f"{name}.png"
    page.screenshot(path=str(path), full_page=True)
    return str(path.relative_to(SERVER_DIR)).replace("\\", "/")


def login(page, base_url: str) -> None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            page.goto(f"{base_url}/login", wait_until="domcontentloaded")
            page.get_by_placeholder("账号").fill(TEST_USERNAME)
            page.get_by_placeholder("密码").fill(TEST_PASSWORD)
            page.get_by_role("button", name=re.compile("登\\s*录")).click()
            page.wait_for_url(re.compile(r"/chat"), timeout=60000)
            page.wait_for_timeout(600)
            return
        except PlaywrightTimeoutError as exc:
            last_error = exc
            log(f"登录第 {attempt} 次超时，等待 Vite 依赖预构建后重试")
            page.wait_for_timeout(2500)
    raise last_error or AssertionError("登录失败")


def check_player(page, player, label: str) -> dict:
    player.locator(".play-btn").click()
    audio = player.locator("audio")
    audio.wait_for(state="attached", timeout=20000)
    decoded = audio.evaluate(
        """(a) => new Promise((resolve) => {
            const tick = () => {
                if (Number.isFinite(a.duration) && a.duration > 0) {
                    resolve(true); return;
                }
                setTimeout(tick, 50);
            };
            tick();
            setTimeout(() => resolve(false), 10000);
        })""")
    first = audio.evaluate(
        "(a) => ({duration: a.duration, currentTime: a.currentTime, paused: a.paused})")
    page.wait_for_timeout(500)
    second = audio.evaluate(
        "(a) => ({duration: a.duration, currentTime: a.currentTime, paused: a.paused})")
    advanced = second["currentTime"] > first["currentTime"]
    playing = (not first["paused"]) or advanced or second["currentTime"] > 0
    return {
        "label": label,
        "decoded": decoded,
        "first": first,
        "second": second,
        "advanced": advanced,
        "playing": playing,
        "passed": bool(decoded and playing),
    }


def check_seek(page, player, label: str) -> dict:
    """验证助手语音原生 range 的指针/键盘 seek 与暂停/播放状态保持。"""
    slider = player.get_by_role("slider", name="语音播放进度")
    slider.wait_for(state="visible", timeout=10000)
    slider.scroll_into_view_if_needed()
    audio = player.locator("audio")
    audio.wait_for(state="attached", timeout=20000)
    duration = audio.evaluate(
        """(a) => new Promise((resolve) => {
            const tick = () => {
                if (Number.isFinite(a.duration) && a.duration > 0) {
                    resolve(a.duration); return;
                }
                setTimeout(tick, 50);
            };
            tick();
            setTimeout(() => resolve(0), 10000);
        })""")
    if not duration:
        raise AssertionError(f"{label} 语音未解码出时长")

    def pointer_seek(fraction: float) -> float:
        slider.scroll_into_view_if_needed()
        box = slider.bounding_box()
        if not box:
            raise AssertionError(f"{label} seek 滑块不可见")
        page.mouse.click(
            box["x"] + box["width"] * fraction,
            box["y"] + box["height"] / 2)
        return round(duration * fraction, 2)

    # 1) 暂停时指针 seek：位置移动，但不得自动播放。
    audio.evaluate("(a) => { a.pause(); a.currentTime = 0; }")
    page.wait_for_timeout(200)
    paused_before = audio.evaluate("(a) => a.paused")
    paused_target = pointer_seek(0.6)
    page.wait_for_timeout(200)
    paused = audio.evaluate(
        "(a) => ({currentTime: a.currentTime, paused: a.paused})")
    paused_ok = (paused_before is True and paused["paused"] is True
                 and abs(paused["currentTime"] - paused_target) <= 0.35)

    # 2) 播放中指针 seek：跳转后继续播放。
    player.locator(".play-btn").click()
    page.wait_for_timeout(200)
    playing_before = audio.evaluate(
        "(a) => ({currentTime: a.currentTime, paused: a.paused})")
    playing_target = pointer_seek(0.25)
    page.wait_for_timeout(150)
    playing = audio.evaluate(
        "(a) => ({currentTime: a.currentTime, paused: a.paused})")
    playing_ok = (playing_before["paused"] is False and playing["paused"] is False
                  and abs(playing["currentTime"] - playing_target) <= 0.45)

    # 3) 键盘 seek：Home + ArrowRight，暂停状态保持。
    audio.evaluate("(a) => { a.pause(); a.currentTime = 0; }")
    page.wait_for_timeout(150)
    slider.focus()
    page.keyboard.press("Home")
    page.wait_for_timeout(150)
    home = audio.evaluate(
        "(a) => ({currentTime: a.currentTime, paused: a.paused})")
    page.keyboard.press("ArrowRight")
    page.wait_for_timeout(150)
    arrow = audio.evaluate(
        "(a) => ({currentTime: a.currentTime, paused: a.paused})")
    keyboard_ok = (home["paused"] is True and arrow["paused"] is True
                   and arrow["currentTime"] > home["currentTime"] + 0.01)

    # 4) 可读的 elapsed/total（仅助手可 seek 的播放器）。
    meta_text = player.locator(".voice-meta").inner_text()
    label_ok = bool(re.search(r"\d+:\d{2}\s*/\s*\d+:\d{2}", meta_text))

    return {
        "label": label,
        "duration": duration,
        "elapsed_total": meta_text,
        "pointer_paused": {"target": paused_target, **paused},
        "pointer_playing": {"target": playing_target, **playing},
        "keyboard": {"home": home, "arrow": arrow},
        "paused_ok": paused_ok,
        "playing_ok": playing_ok,
        "keyboard_ok": keyboard_ok,
        "label_ok": label_ok,
        "passed": bool(paused_ok and playing_ok and keyboard_ok and label_ok),
    }


def run_browser(report: dict, base_url: str, mic_wav: Path,
                real_providers: bool = False) -> None:
    from playwright.sync_api import sync_playwright

    report["browser"] = {"steps": [], "page_errors": [], "console_errors": []}
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="msedge", headless=True,
            args=[
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={mic_wav}",
                "--autoplay-policy=no-user-gesture-required",
            ])
        try:
            context = browser.new_context(
                viewport={"width": 1440, "height": 960},
                permissions=["microphone"])
            try:
                try:
                    context.grant_permissions(["microphone"], origin=base_url)
                except Exception:  # noqa: BLE001 需要时再用启动参数兜底
                    pass
                page = context.new_page()
                page.set_default_timeout(30000)
                page.on("pageerror",
                        lambda exc: report["browser"]["page_errors"].append(str(exc)))
                page.on("console",
                        lambda msg: report["browser"]["console_errors"].append(msg.text)
                        if msg.type == "error" else None)

                def wait_menu_visible(label: str):
                    try:
                        page.locator(".voice-menu-item").wait_for(
                            state="attached", timeout=10000)
                    except Exception as exc:  # noqa: BLE001
                        raise AssertionError(f"菜单未打开：{label}") from exc

                def wait_menu_hidden(label: str):
                    try:
                        page.locator(".voice-menu-item").wait_for(
                            state="detached", timeout=10000)
                    except Exception as exc:  # noqa: BLE001
                        raise AssertionError(f"菜单未关闭：{label}") from exc

                login(page, base_url)
                report["browser"]["steps"].append({"name": "登录进入 /chat", "passed": True})
                report["browser"]["artifacts"] = [screenshot(page, "01_chat")]

                # 录音：假麦克风 → 录制 → 停止 → 试听
                page.get_by_role("button", name="录制语音").click()
                try:
                    page.get_by_role("button", name="停止录音").wait_for(
                        state="visible", timeout=15000)
                except Exception:
                    message = page.locator(".el-message").first
                    detail = message.inner_text() if message.count() else "无提示"
                    raise AssertionError(f"录音未能开始：{detail}")
                page.wait_for_timeout(3000 if real_providers else 2200)
                page.get_by_role("button", name="停止录音").click()
                page.wait_for_selector(".voice-recorder .preview-audio", timeout=20000)
                report["browser"]["steps"].append({
                    "name": "假麦克风录制并停止，出现试听", "passed": True,
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "02_recorded_preview"))

                # 发送：SSE → 刷新后两侧语音气泡
                page.locator(".voice-recorder").get_by_role(
                    "button", name="发送", exact=True).click()
                # 后端 ASR 完成前，临时用户消息必须显示真实 pending，而不是伪装成可播放消息。
                pending_state = page.locator(".message.user").last.locator(".voice-state")
                pending_state.wait_for(state="visible", timeout=10000)
                pending_text = pending_state.inner_text()
                if "语音转写中" not in pending_text:
                    raise AssertionError(f"语音 pending 状态不真实：{pending_text}")
                if page.locator(".message.user").last.get_by_role(
                        "button", name="重试").count():
                    raise AssertionError("pending 状态不应提供假重试")
                report["browser"]["steps"].append({
                    "name": "语音转写中显示真实 pending 状态，无假重试",
                    "passed": True, "pending_text": pending_text,
                })
                page.wait_for_function(
                    """() => {
                        const nodes = document.querySelectorAll('.message.assistant');
                        if (!nodes.length) return false;
                        const last = nodes[nodes.length - 1];
                        if (last.querySelector('.thinking')) return false;
                        const md = last.querySelector('.markdown');
                        return !!md && md.innerText.trim().length > 0;
                    }""", timeout=90000)
                page.wait_for_function(
                    "() => document.querySelectorAll('.voice-player').length >= 2",
                    timeout=45000)
                page.wait_for_timeout(800)
                report["browser"]["artifacts"].append(
                    screenshot(page, "03_voice_bubbles"))

                user_bubble = page.locator(".message.user").last
                assistant_bubble = page.locator(".message.assistant").last
                hidden_text = user_bubble.inner_text()
                if user_bubble.locator(".voice-player").count() != 1:
                    raise AssertionError("用户语音气泡缺少可播放播放器")
                trigger = user_bubble.locator(".voice-menu-trigger")
                if trigger.count() != 1:
                    raise AssertionError("用户语音气泡缺少省略号菜单入口")
                if not re.search(r"\d+:\d{2}", hidden_text):
                    raise AssertionError(f"用户语音气泡未显示时长：{hidden_text[:200]}")
                if FAKE_TRANSCRIPT in hidden_text:
                    raise AssertionError("转写文本默认不应显示")

                # 省略号点击 → 转文字；再次打开 → 收起文字。
                trigger.click()
                wait_menu_visible("省略号首次打开")
                menu_item = page.locator(".voice-menu-item")
                if "转文字" not in menu_item.inner_text():
                    raise AssertionError(f"菜单项不是转文字：{menu_item.inner_text()}")
                report["browser"]["artifacts"].append(
                    screenshot(page, "05_voice_menu"))
                menu_item.click()
                wait_menu_hidden("转文字后关闭")
                transcript = user_bubble.locator(".voice-transcript").inner_text()
                if not transcript.strip() or transcript in hidden_text:
                    raise AssertionError("转文字后未显示 ASR 转写")
                report["browser"]["artifacts"].append(
                    screenshot(page, "06_voice_transcript"))

                trigger.click()
                wait_menu_visible("再次打开")
                if "收起文字" not in page.locator(".voice-menu-item").inner_text():
                    raise AssertionError("菜单项未切换为收起文字")
                page.locator(".voice-menu-item").click()
                wait_menu_hidden("收起文字后关闭")
                if user_bubble.locator(".voice-transcript").count() != 0:
                    raise AssertionError("收起文字后转写仍显示")

                # 右键气泡打开同一菜单，Esc 关闭。
                user_bubble.locator(".voice-message-bubble").click(button="right")
                wait_menu_visible("右键打开")
                page.keyboard.press("Escape")
                wait_menu_hidden("右键Esc关闭")

                # 键盘：聚焦省略号，Enter 打开，Esc 关闭。
                trigger.focus()
                page.keyboard.press("Enter")
                wait_menu_visible("键盘Enter打开")
                page.keyboard.press("Escape")
                wait_menu_hidden("键盘Esc关闭")

                report["browser"]["asr_transcript"] = transcript[:200]
                report["browser"]["steps"].append({
                    "name": "用户语音气泡默认隐藏转写；省略号/右键/键盘可切换转文字",
                    "passed": True,
                    "hidden_text": hidden_text[:200],
                    "transcript": transcript[:200],
                })

                # 助手布局保持不变：Markdown 文本 + 独立语音播放器，不出现用户菜单。
                if assistant_bubble.locator(".markdown").count() != 1:
                    raise AssertionError("助手布局缺少 Markdown 文本")
                assistant_text = assistant_bubble.locator(".markdown").inner_text()
                if FAKE_ANSWER not in assistant_text:
                    raise AssertionError(f"助手文本异常：{assistant_text[:200]}")
                if assistant_bubble.locator(".voice-player").count() != 1:
                    raise AssertionError("助手语音播放器缺失")
                if assistant_bubble.locator(".voice-menu-trigger").count() != 0:
                    raise AssertionError("助手气泡不应出现用户语音菜单")
                report["browser"]["steps"].append({
                    "name": "助手文本/语音布局保持不变", "passed": True,
                    "assistant_text": assistant_text[:200],
                })

                players = page.locator(".voice-player")
                count = players.count()
                if count < 2:
                    raise AssertionError(f"语音气泡不足两个：{count}")
                playback = []
                for index in range(min(count, 2)):
                    label = "user" if index == 0 else "assistant"
                    playback.append(check_player(page, players.nth(index), label))
                report["browser"]["playback"] = playback
                report["browser"]["steps"].append({
                    "name": "两侧语音气泡均解码并播放", "passed": all(
                        item["passed"] for item in playback),
                    "playback": playback,
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "04_playback"))

                # 助手语音 seek 回归：仅助手有原生 range；用户保持紧凑、无 seek。
                assistant_player = assistant_bubble.locator(".voice-player")
                user_player = user_bubble.locator(".voice-player")
                if assistant_player.get_by_role(
                        "slider", name="语音播放进度").count() != 1:
                    raise AssertionError("助手语音缺少可访问的 seek 滑块")
                if user_player.get_by_role(
                        "slider", name="语音播放进度").count() != 0:
                    raise AssertionError("用户语音气泡不应出现 seek 滑块")
                user_meta = user_player.locator(".voice-meta").inner_text()
                if re.search(r"\d+:\d{2}\s*/\s*\d+:\d{2}", user_meta):
                    raise AssertionError(f"用户语音气泡不应显示 elapsed/total：{user_meta}")
                seek = check_seek(page, assistant_player, "assistant")
                report["browser"]["seek"] = seek
                report["browser"]["steps"].append({
                    "name": "助手语音指针/键盘 seek，暂停与播放状态保持",
                    "passed": seek["passed"], "seek": seek,
                })
                if not seek["passed"]:
                    raise AssertionError(f"助手语音 seek 回归失败：{seek}")
                report["browser"]["artifacts"].append(
                    screenshot(page, "08_voice_seek"))

                # 整页刷新历史：刚发送与从数据库恢复的用户语音气泡必须同款，
                # 且展开转写仍是带底色的次级区块。
                user_voice = page.locator(".message.user:has(.voice-player)").last
                user_voice.locator("audio").evaluate(
                    "(a) => { a.pause(); a.currentTime = 0; }")
                page.wait_for_timeout(300)

                def voice_signature(locator) -> dict:
                    """采集紧凑语音气泡的几何与关键样式，用于刷新前后比对。"""
                    return locator.evaluate(
                        """(el) => {
                            const pick = (selector) => el.querySelector(selector);
                            const box = (node) => {
                                if (!node) return null;
                                const rect = node.getBoundingClientRect();
                                return [Math.round(rect.width), Math.round(rect.height)];
                            };
                            const bubble = pick('.bubble');
                            const player = pick('.voice-player');
                            const trigger = pick('.voice-menu-trigger');
                            const track = pick('.voice-track');
                            const hint = pick('.voice-hint');
                            const duration = pick('.voice-duration');
                            return {
                                bubbleBox: box(bubble),
                                bubblePadding: getComputedStyle(bubble).padding,
                                bubbleRadius: getComputedStyle(bubble).borderRadius,
                                playerBox: box(player),
                                playerCompact: player.classList.contains('compact'),
                                triggerBox: box(trigger),
                                trackDisplay: track ? getComputedStyle(track).display : '',
                                hintDisplay: hint ? getComputedStyle(hint).display : '',
                                duration: duration ? duration.textContent.trim() : '',
                            };
                        }""")

                fresh_signature = voice_signature(user_voice)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_function(
                    """() => document.querySelectorAll('.message.user .voice-player').length === 1
                        && document.querySelectorAll('.message.assistant .voice-player').length >= 1""",
                    timeout=60000)
                page.wait_for_timeout(800)
                hydrated_voice = page.locator(
                    ".message.user:has(.voice-player)").last
                hydrated_signature = voice_signature(hydrated_voice)
                if not re.search(r"\d+:\d{2}", hydrated_signature["duration"]):
                    raise AssertionError(
                        f"刷新历史后用户语音未显示时长：{hydrated_signature}")
                if fresh_signature["duration"] != hydrated_signature["duration"]:
                    raise AssertionError(
                        f"刷新前后用户语音时长不一致：{fresh_signature} vs {hydrated_signature}")
                differences = {
                    key: (fresh_signature[key], hydrated_signature[key])
                    for key in fresh_signature
                    if key != "duration" and fresh_signature[key] != hydrated_signature[key]
                }
                if differences:
                    raise AssertionError(
                        f"刷新前后用户语音气泡样式不一致：{differences}")
                if (hydrated_signature["playerCompact"] is not True
                        or hydrated_signature["trackDisplay"] != "none"
                        or hydrated_signature["hintDisplay"] != "none"):
                    raise AssertionError(
                        f"刷新历史后未使用紧凑语音气泡：{hydrated_signature}")
                hydrated_voice.locator(".voice-menu-trigger").click()
                wait_menu_visible("刷新历史后省略号菜单")
                page.locator(".voice-menu-item").click()
                wait_menu_hidden("刷新历史后转文字")
                hydrated_transcript = hydrated_voice.locator(".voice-transcript")
                hydrated_transcript.wait_for(state="visible", timeout=10000)
                if FAKE_TRANSCRIPT not in hydrated_transcript.inner_text():
                    raise AssertionError("刷新历史后转写内容缺失")
                transcript_bg = hydrated_transcript.evaluate(
                    "(el) => getComputedStyle(el).backgroundColor")
                if transcript_bg in ("", "transparent", "rgba(0, 0, 0, 0)"):
                    raise AssertionError(f"转写区缺少次级区块底色：{transcript_bg}")
                report["browser"]["artifacts"].append(
                    screenshot(page, "09_history_reload"))
                report["browser"]["history_reload"] = {
                    "fresh": fresh_signature,
                    "hydrated": hydrated_signature,
                    "transcript_background": transcript_bg,
                }
                report["browser"]["steps"].append({
                    "name": "刷新历史后用户语音气泡与刚发送时一致，转写仍为次级区块",
                    "passed": True,
                    "history_reload": report["browser"]["history_reload"],
                })

                # 普通文字消息保持原样：直接展示文本，不出现语音播放器/菜单。
                page.get_by_placeholder(
                    "请输入问题，Enter 发送，Shift + Enter 换行").fill("普通文本消息验证")
                page.get_by_role("button", name="发送", exact=True).click()
                page.wait_for_function(
                    """() => {
                        const users = document.querySelectorAll('.message.user');
                        const last = users[users.length - 1];
                        return !!last && last.innerText.includes('普通文本消息验证');
                    }""", timeout=30000)
                text_bubble = page.locator(".message.user").last
                if text_bubble.locator(".voice-player").count() != 0:
                    raise AssertionError("普通文字消息不应出现语音播放器")
                if text_bubble.locator(".voice-menu-trigger").count() != 0:
                    raise AssertionError("普通文字消息不应出现语音菜单")
                report["browser"]["steps"].append({
                    "name": "普通文字消息保持原样（无语音控件）", "passed": True,
                    "text": text_bubble.inner_text()[:200],
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "07_text_message"))

                # 480px 窄屏：紧凑行不得横向溢出，两个触控目标放大到 36px，
                # 展开的转写必须换行而不是撑破气泡。
                page.set_viewport_size({"width": 480, "height": 900})
                page.reload(wait_until="domcontentloaded")
                page.wait_for_function(
                    """() => document.querySelectorAll('.message.user .voice-player').length === 1""",
                    timeout=60000)
                page.wait_for_timeout(600)
                narrow_voice = page.locator(
                    ".message.user:has(.voice-player)").last
                narrow = narrow_voice.evaluate(
                    """(el) => {
                        const bubble = el.querySelector('.bubble').getBoundingClientRect();
                        const row = el.querySelector('.voice-row');
                        const rowBox = row.getBoundingClientRect();
                        const trigger = el.querySelector('.voice-menu-trigger')
                            .getBoundingClientRect();
                        const play = el.querySelector('.play-btn').getBoundingClientRect();
                        const messages = document.querySelector('.messages')
                            .getBoundingClientRect();
                        return {
                            bubbleWidth: Math.round(bubble.width),
                            messagesWidth: Math.round(messages.width),
                            rowOverflow: Math.round(row.scrollWidth - row.clientWidth),
                            rowInsideBubble: (rowBox.left >= bubble.left - 1
                                              && rowBox.right <= bubble.right + 1),
                            trigger: [Math.round(trigger.width), Math.round(trigger.height)],
                            play: [Math.round(play.width), Math.round(play.height)],
                        };
                    }""")
                if (narrow["bubbleWidth"] > narrow["messagesWidth"]
                        or not narrow["rowInsideBubble"] or narrow["rowOverflow"] > 1):
                    raise AssertionError(f"窄屏语音气泡横向溢出：{narrow}")
                if narrow["trigger"] != [36, 36] or narrow["play"] != [36, 36]:
                    raise AssertionError(f"窄屏触控目标未放大到 36px：{narrow}")
                narrow_voice.locator(".voice-menu-trigger").click()
                wait_menu_visible("窄屏省略号菜单")
                page.locator(".voice-menu-item").click()
                wait_menu_hidden("窄屏转文字")
                narrow_transcript = narrow_voice.locator(".voice-transcript")
                narrow_transcript.wait_for(state="visible", timeout=10000)
                narrow_transcript_overflow = narrow_transcript.evaluate(
                    "(el) => Math.round(el.scrollWidth - el.clientWidth)")
                if narrow_transcript_overflow > 1:
                    raise AssertionError(
                        f"窄屏转写横向溢出：{narrow_transcript_overflow}px")
                report["browser"]["artifacts"].append(
                    screenshot(page, "10_narrow_mobile"))
                report["browser"]["narrow_mobile"] = {
                    **narrow, "transcriptOverflow": narrow_transcript_overflow,
                }
                report["browser"]["steps"].append({
                    "name": "480px 窄屏语音气泡不溢出，触控目标 36px，转写可换行",
                    "passed": True,
                    "narrow_mobile": report["browser"]["narrow_mobile"],
                })
            finally:
                context.close()
        finally:
            browser.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="T21 语音消息隔离浏览器验收")
    parser.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--server-port", type=int, default=0)
    parser.add_argument("--client-port", type=int, default=0)
    parser.add_argument("--real-providers", action="store_true",
                        help="真实 DeepSeek ASR + 真实 edge-tts；仅 RAG Agent 使用 mock")
    args = parser.parse_args()

    if args.serve:
        return serve_main()

    real_providers = args.real_providers

    guard_runtime()
    reset_runtime()

    report: dict = {
        "phase": "T21-voice-isolated-browser-acceptance",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(
            timespec="seconds"),
        "provider_mode": ("real-deepseek-asr+real-edge-tts+mock-rag"
                          if real_providers else "mock"),
        "isolation": {
            "database": "sqlite (per-run file under tests/.runtime/t21-browser)",
            "mysql_touched": False,
            "real_uploads_touched": False,
            "real_chroma_touched": False,
            "external_network": real_providers,
            "model": ("real DeepSeek ASR + real edge-tts + mock Agent (SQLite)"
                      if real_providers else "mock ASR + mock Agent + mock TTS"),
            "runtime_dir": "tests/.runtime/t21-browser",
        },
        "steps": [],
        "browser": {},
        "blockers": [],
    }

    server = None
    vite = None
    try:
        server_port = pick_port(args.server_port, 5500, 5599)
        client_port = pick_port(args.client_port, 5273, 5373,
                                exclude={server_port})
        base_url = f"http://127.0.0.1:{client_port}"
        report["isolation"].update({
            "backend": f"http://127.0.0.1:{server_port}",
            "frontend": base_url,
            "server_port": server_port,
            "client_port": client_port,
        })
        log(f"隔离端口：后端 {server_port}，前端 {client_port}")

        if real_providers:
            mic_wav = make_synthetic_mandarin_wav(RUNTIME_DIR / "fake-mic-48k.wav")
            tts_wav = None
            report["synthetic_audio"] = {
                "microphone": mic_wav.name,
                "microphone_text": "你好，这是语音验收测试。",
                "tts": "real edge-tts (synthetic answer text)",
                "rag": "mock Agent",
            }
        else:
            mic_wav = make_tone(RUNTIME_DIR / "fake-mic-48k.wav", 4.0, 48000)
            tts_wav = make_tone(RUNTIME_DIR / "fake-tts-16k.wav", 3.0, 16000, 523.0)
            report["synthetic_audio"] = {
                "microphone": mic_wav.name,
                "tts": tts_wav.name,
            }

        db_path = RUNTIME_DIR / "acceptance.sqlite3"
        voice_dir = RUNTIME_DIR / "voice"
        jwt_secret = uuid.uuid4().hex + uuid.uuid4().hex
        server = start_backend(server_port, db_path, voice_dir, tts_wav, jwt_secret,
                               real_providers=real_providers)
        vite = start_vite(client_port, server_port)

        run_browser(report, base_url, mic_wav, real_providers=real_providers)
        report["steps"].append({"name": "浏览器录音/发送/双气泡/播放", "passed": True})
    except Exception as exc:  # noqa: BLE001 记录真实失败
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
        report["steps"].append({"name": "浏览器录音/发送/双气泡/播放", "passed": False})
        log(f"验收失败：{report['error']}")
    finally:
        if vite is not None:
            vite.stop()
        if server is not None:
            server.stop()

    browser_steps = report.get("browser", {}).get("steps", [])
    playback = report.get("browser", {}).get("playback", [])
    seek = report.get("browser", {}).get("seek") or {}
    report["summary"] = {
        "passed": (not report.get("error")
                   and all(step.get("passed") for step in report["steps"])
                   and all(step.get("passed") for step in browser_steps)
                   and bool(playback)
                   and all(item.get("passed") for item in playback)
                   and bool(seek.get("passed"))),
        "browser_steps": len(browser_steps),
        "playback_checks": len(playback),
        "seek_check": bool(seek.get("passed")),
        "page_error_count": len(report.get("browser", {}).get("page_errors", [])),
        "console_error_count": len(
            report.get("browser", {}).get("console_errors", [])),
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    log(f"报告：{REPORT_PATH}")
    log(f"结果：{'通过' if report['summary']['passed'] else '未通过'}；"
        f"浏览器步骤 {report['summary']['browser_steps']}；"
        f"播放检查 {report['summary']['playback_checks']}；"
        f"seek {'通过' if report['summary']['seek_check'] else '未通过'}；"
        f"pageerror {report['summary']['page_error_count']}")
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
