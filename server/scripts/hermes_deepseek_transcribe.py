"""Hermes command provider for DeepSeek's speech-to-text endpoint."""

import json
import os
import sys
import urllib.request
import uuid
from pathlib import Path


def api_key():
    key = os.getenv("DEEPSEEK_API_KEY")
    if key or sys.platform != "win32":
        return key
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as config:
            return winreg.QueryValueEx(config, "DEEPSEEK_API_KEY")[0]
    except FileNotFoundError:
        return None


def main():
    input_path, output_path = map(Path, sys.argv[1:])
    key = api_key()
    if not key:
        raise SystemExit("未配置 DeepSeek API 密钥")
    if input_path.stat().st_size > 8 * 1024 * 1024:
        raise SystemExit("语音文件超过 DeepSeek ASR 的 8 MiB 上限")

    boundary = uuid.uuid4().hex
    header = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
    ).encode("ascii")
    request = urllib.request.Request(
        "https://api.deepseek.com/v1/tools/asr",
        data=header + input_path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("ascii"),
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        transcript = json.load(response)["text"]
    output_path.write_text(transcript.strip(), encoding="utf-8")


if __name__ == "__main__":
    main()
