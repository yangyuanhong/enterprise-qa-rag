"""Transcribe decoded WeChat audio through the local Ollama API."""

import json
import subprocess
import sys
from pathlib import Path


def main():
    audio_path, output_path, language, model = sys.argv[1:]
    response = subprocess.run(
        [
            "curl.exe", "--fail", "--silent", "--show-error", "--max-time", "90",
            "http://127.0.0.1:11434/v1/audio/transcriptions",
            "--form", f"file=@{audio_path}",
            "--form-string", f"model={model}",
            "--form-string", f"language={language}",
        ],
        capture_output=True, encoding="utf-8", check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    Path(output_path).write_text(json.loads(response.stdout)["text"].strip(), encoding="utf-8")


if __name__ == "__main__":
    main()
