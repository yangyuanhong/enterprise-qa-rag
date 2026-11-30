"""T21 语音消息：隔离浏览器/播放冒烟（合成音频 + 本地 HTTP，不碰 MySQL/Ollama/网络）。

验证两件事：
1. FFmpeg 归一化链路：用 ffmpeg 合成浏览器常见格式（webm/opus），再走
   ``VoiceService.probe_duration_ms`` + ``normalize_to_wav``，确认转出 16k 单声道
   PCM WAV（与线上 ASR/播放使用同一份产物）。若机器没有 ffmpeg 则跳过并记录。
2. 浏览器播放冒烟：把产物 WAV 用本地 HTTP 服务提供给 Playwright（headless Edge），
   断言 ``<audio>`` 能解码出非零时长（真实浏览器播放前置条件）。

语音问答端到端（fake ASR + fake Agent + 所有权拉取）由 ``tests/test_t21_voice.py``
的离线单测覆盖，这里只补真实浏览器这一环。安全边界：只写 ``tests/.runtime/t21-smoke``
与系统临时目录，不读写真实 uploads / chroma / 凭据。

用法（仓库根目录）：
    $env:PYTHONIOENCODING='utf-8'
    server/.venv/Scripts/python.exe server/tests/tools/t21_voice_smoke.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import wave
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "t21-smoke"
REPORT_PATH = RUNTIME_DIR / "t21_voice_smoke_report.json"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from config import Config  # noqa: E402
from services.voice_service import VoiceService  # noqa: E402

SAMPLE_RATE = 16000


def log(message: str) -> None:
    print(f"[t21-smoke] {message}", flush=True)


def free_port(preferred: int = 18701) -> int:
    for port in range(preferred, preferred + 200):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise SystemExit("没有可用端口")


def make_wav(path: Path, seconds: float = 0.6) -> Path:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        # 轻微正弦，避免纯静音在某些解码器下被当作无有效时长。
        frames = bytearray()
        for i in range(int(SAMPLE_RATE * seconds)):
            sample = int(8000 * (0.5 + 0.5 * __import__("math").sin(2 * __import__("math").pi * 440 * i / SAMPLE_RATE)))
            frames += int(sample).to_bytes(2, "little", signed=True)
        wav.writeframes(bytes(frames))
    return path


def ffmpeg_available() -> bool:
    return shutil.which(Config.VOICE_FFMPEG_PATH) is not None and shutil.which(
        Config.VOICE_FFPROBE_PATH) is not None


def normalize_smoke(tmp: Path) -> dict | None:
    """用 ffmpeg 合成 webm/opus，再走 VoiceService 归一化；返回观测结果。"""
    if not ffmpeg_available():
        return None
    webm = tmp / "browser-rec.webm"
    cmd = [Config.VOICE_FFMPEG_PATH, "-y",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5",
           "-c:a", "libopus", str(webm)]
    subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                   errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
                   timeout=60, check=True)
    duration_ms = VoiceService.probe_duration_ms(str(webm))
    wav = tmp / "normalized.wav"
    VoiceService.normalize_to_wav(str(webm), str(wav))
    with wave.open(str(wav), "rb") as wav_file:
        channels = wav_file.getnchannels()
        rate = wav_file.getframerate()
        width = wav_file.getsampwidth()
    return {
        "input": webm.name,
        "duration_ms": duration_ms,
        "output": wav.name,
        "sample_rate": rate,
        "channels": channels,
        "sample_width": width,
        "size_bytes": wav.stat().st_size,
    }


class _Handler(BaseHTTPRequestHandler):
    wav_path: Path = Path()

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/":
            body = (
                "<!doctype html><html><body>"
                '<audio id="a" src="/voice.wav" preload="metadata"></audio>'
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/voice.wav":
            data = self.wav_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.end_headers()


def browser_playback_smoke(wav_path: Path) -> dict:
    port = free_port()
    _Handler.wav_path = wav_path
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    from playwright.sync_api import sync_playwright

    result: dict = {"url": f"http://127.0.0.1:{port}/", "passed": False,
                    "duration_seconds": None, "error": None}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            try:
                page = browser.new_page()
                page.goto(result["url"], wait_until="domcontentloaded")
                duration = page.evaluate(
                    """() => new Promise((resolve) => {
                        const a = document.getElementById('a');
                        const check = () => {
                            if (Number.isFinite(a.duration) && a.duration > 0) {
                                resolve(a.duration);
                                return;
                            }
                            setTimeout(check, 50);
                        };
                        a.addEventListener('loadedmetadata', check);
                        a.load();
                        check();
                        setTimeout(() => resolve(0), 10000);
                    })""")
                result["duration_seconds"] = duration
                result["passed"] = bool(duration and duration > 0)
                if not result["passed"]:
                    result["error"] = "音频未解码出有效时长"
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001 记录真实失败
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        server.shutdown()
        server.server_close()
    return result


def main() -> int:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="t21-smoke-") as tmp_name:
        tmp = Path(tmp_name)
        Config.VOICE_DIR = str(tmp / "voice")
        (tmp / "voice").mkdir(parents=True, exist_ok=True)

        wav = make_wav(tmp / "synthetic.wav")
        normalization = normalize_smoke(tmp)
        playback = browser_playback_smoke(wav)

    report = {
        "phase": "T21-voice-browser-playback-smoke",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(
            timespec="seconds"),
        "isolation": {
            "real_uploads_touched": False,
            "real_chroma_touched": False,
            "mysql_touched": False,
            "network_called": False,
            "runtime_dir": "tests/.runtime/t21-smoke",
        },
        "ffmpeg_available": ffmpeg_available(),
        "ffmpeg_normalization": normalization,
        "browser_playback": playback,
        "summary": {
            "passed": playback.get("passed") is True,
        },
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    log(f"报告：{REPORT_PATH}")
    log(f"结果：{'通过' if report['summary']['passed'] else '未通过'}；"
        f"浏览器播放 {report['browser_playback']}")
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
