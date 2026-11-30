"""DeepSeek 语音转写（ASR）服务。

复刻 ``server/scripts/hermes_deepseek_transcribe.py`` 的调用方式：向
``https://api.deepseek.com/v1/tools/asr`` 发送 multipart/form-data（字段名 file，
Content-Type audio/wav），读取返回 JSON 的 ``text``。API 密钥优先取
``DEEPSEEK_API_KEY`` 环境变量，Windows 上回退读取当前用户的注册表环境变量。

与脚本的差异：脚本是 Hermes/微信桥接的独立 CLI，这里做成可导入函数供 Web
语音接口复用；两者遵循同一 8 MiB 上限与授权约定，避免出现两套不一致的 ASR。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
import uuid
from pathlib import Path

DEEPSEEK_ASR_URL = "https://api.deepseek.com/v1/tools/asr"
DEEPSEEK_ASR_MAX_BYTES = 8 * 1024 * 1024


class AsrError(ValueError):
    """语音转写失败；消息面向最终用户，应可直接展示。"""


def _api_key() -> str | None:
    key = os.getenv("DEEPSEEK_API_KEY")
    if key or sys.platform != "win32":
        return key
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as config:
            return winreg.QueryValueEx(config, "DEEPSEEK_API_KEY")[0]
    except FileNotFoundError:
        return None


def transcribe_deepseek(input_path: str | Path) -> str:
    """把本地 WAV 交给 DeepSeek ASR，返回转写文本。

    :param input_path: 归一化后的 WAV 文件路径
    :return: 转写文本（已 strip）
    :raises AsrError: 未配置密钥、文件过大、网络失败或响应异常
    """
    path = Path(input_path)
    key = _api_key()
    if not key:
        raise AsrError("未配置 DeepSeek API 密钥，无法进行语音识别")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise AsrError("语音文件不存在或不可读") from exc
    if size > DEEPSEEK_ASR_MAX_BYTES:
        raise AsrError("语音文件超过 DeepSeek ASR 的 8 MiB 上限")

    boundary = uuid.uuid4().hex
    header = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
    ).encode("ascii")
    request = urllib.request.Request(
        DEEPSEEK_ASR_URL,
        data=header + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("ascii"),
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        raise AsrError(f"语音识别请求失败：HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise AsrError(f"无法连接语音识别服务：{exc.reason}") from exc
    except TimeoutError as exc:
        raise AsrError("语音识别超时，请稍后重试") from exc

    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str):
        raise AsrError("语音识别服务返回异常")
    return text.strip()
