"""Local Hermes command provider for Windows WeChat voice transcription."""
import sys
from pathlib import Path

from faster_whisper import WhisperModel


if __name__ == "__main__":
    audio_path, output_path, language, model_name = sys.argv[1:]
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(audio_path, language=language, vad_filter=True)
    Path(output_path).write_text("".join(segment.text for segment in segments).strip(), encoding="utf-8")
