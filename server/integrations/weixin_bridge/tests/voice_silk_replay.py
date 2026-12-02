r"""Offline replay for the WeChat .silk -> STT helper path.

Synthetic audio only.  No network, no real voice file, no gateway message and no
provider call.  It builds a Tencent-style SILK sample with the profile's
``voice-decoder`` helper, runs Hermes' real ``_prepare_audio_for_transcription``
under the online profile home, then runs the real DeepSeek command script with
``urllib.request.urlopen`` replaced by a fake response.

Run with the Hermes venv Python:
    $env:HERMES_HOME='<repo>\runtime\hermes\profiles\wechat-online'
    $env:HERMES_DISABLE_LAZY_INSTALLS='1'
    python <repo>\server\integrations\weixin_bridge\tests\voice_silk_replay.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
HELPER = Path(os.environ.get("HERMES_HOME", "")) / "tools" / "voice-decoder" / "Scripts" / "python.exe"
DEEPSEEK_SCRIPT = ROOT / "server" / "scripts" / "hermes_deepseek_transcribe.py"


def _make_pcm(path: Path) -> None:
    import math
    import struct

    rate = 24000
    frames = bytearray()
    for index in range(int(rate * 0.4)):
        value = int(12000 * math.sin(2 * math.pi * 440 * index / rate))
        frames.extend(struct.pack("<h", value))
    path.write_bytes(bytes(frames))


def _make_silk(pcm: Path, silk: Path) -> None:
    code = (
        "import pilk, sys; "
        "pilk.encode(sys.argv[1], sys.argv[2], pcm_rate=24000, silk_rate=24000, "
        "tencent=True)"
    )
    subprocess.run([str(HELPER), "-c", code, str(pcm), str(silk)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                   timeout=60)


def _command_config() -> dict:
    from tools.transcription_tools import _load_stt_config, _resolve_command_stt_provider_config
    stt = _load_stt_config()
    return stt, _resolve_command_stt_provider_config("enterprise-deepseek", stt)


def main() -> int:
    result = {
        "helper_exists": HELPER.is_file(),
        "deepseek_script_exists": DEEPSEEK_SCRIPT.is_file(),
        "registry_key_present": False,
        "silk_created": False,
        "prepared_wav": False,
        "prepared_wav_header": "",
        "command_configured": False,
        "command_python_exists": False,
        "command_script_exists": False,
        "deepseek_replay_transcript": False,
    }
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            names = [winreg.EnumValue(key, index)[0]
                     for index in range(winreg.QueryInfoKey(key)[1])]
            result["registry_key_present"] = "DEEPSEEK_API_KEY" in names
    except Exception:
        pass

    if not HELPER.is_file() or not DEEPSEEK_SCRIPT.is_file():
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1

    with tempfile.TemporaryDirectory(prefix="voice-silk-replay-") as tmp:
        tmp_path = Path(tmp)
        pcm = tmp_path / "synthetic.pcm"
        silk = tmp_path / "synthetic.silk"
        _make_pcm(pcm)
        _make_silk(pcm, silk)
        result["silk_created"] = silk.is_file() and silk.stat().st_size > 0

        from tools.transcription_tools import _prepare_audio_for_transcription
        prepared, cleanup, error = _prepare_audio_for_transcription(str(silk))
        prepared_copy = tmp_path / "prepared.wav"
        try:
            result["prepared_wav"] = bool(prepared and not error and Path(prepared).is_file())
            if prepared and Path(prepared).is_file():
                import shutil
                shutil.copy2(prepared, prepared_copy)
                with wave.open(str(prepared_copy), "rb") as wav:
                    result["prepared_wav_header"] = f"{wav.getnchannels()}ch/{wav.getframerate()}Hz"
        finally:
            if cleanup:
                import shutil
                shutil.rmtree(cleanup, ignore_errors=True)
        if error:
            result["prepare_error_type"] = str(error.get("error_type") or "")
            result["prepare_error"] = str(error.get("error") or "")[:200]

        try:
            stt, command = _command_config()
            result["command_configured"] = bool(command)
            if command:
                import re
                cmd = str(command.get("command") or "")
                match = re.search(r'"([^"]+python\.exe)"', cmd)
                result["command_python_exists"] = bool(
                    match and Path(match.group(1)).is_file())
                result["command_script_exists"] = str(DEEPSEEK_SCRIPT) in cmd
        except Exception as exc:
            result["command_error_type"] = type(exc).__name__

        # Offline replay of the actual command script against a fake DeepSeek response.
        if result["prepared_wav"]:
            spec = importlib.util.spec_from_file_location(
                "hermes_deepseek_transcribe_replay", DEEPSEEK_SCRIPT)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            class _FakeResponse:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def read(self):
                    return b'{"text": "\\u5408\\u6210\\u8f6c\\u5199"}'

            def fake_urlopen(request, timeout=0):
                if not request.headers.get("Authorization", "").startswith("Bearer "):
                    raise RuntimeError("missing bearer")
                return _FakeResponse()

            output = tmp_path / "transcript.txt"
            old_argv = sys.argv
            old_key = os.environ.get("DEEPSEEK_API_KEY")
            old_urlopen = module.urllib.request.urlopen
            try:
                sys.argv = [str(DEEPSEEK_SCRIPT), str(prepared_copy), str(output)]
                os.environ["DEEPSEEK_API_KEY"] = "synthetic-replay-key"
                module.urllib.request.urlopen = fake_urlopen
                module.main()
                result["deepseek_replay_transcript"] = (
                    output.is_file() and output.read_text(encoding="utf-8") == "合成转写")
            finally:
                sys.argv = old_argv
                module.urllib.request.urlopen = old_urlopen
                if old_key is None:
                    os.environ.pop("DEEPSEEK_API_KEY", None)
                else:
                    os.environ["DEEPSEEK_API_KEY"] = old_key

    checks = {
        "helper_exists": result["helper_exists"],
        "silk_created": result["silk_created"],
        "prepared_wav": result["prepared_wav"],
        "prepared_wav_24k_mono": result["prepared_wav_header"].startswith("1ch/24000"),
        "command_configured": result["command_configured"],
        "command_python_exists": result["command_python_exists"],
        "command_script_exists": result["command_script_exists"],
        "deepseek_replay_transcript": result["deepseek_replay_transcript"],
    }
    print(json.dumps({"checks": checks, "result": result}, ensure_ascii=False, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
