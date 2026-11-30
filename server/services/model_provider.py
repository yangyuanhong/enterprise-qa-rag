"""Administrator-managed chat model configuration."""

import base64
import hashlib
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from langchain_openai import ChatOpenAI
import httpx

from config import BASE_DIR, Config

logger = logging.getLogger(__name__)


def settings_path() -> Path:
    """模型配置加密文件路径。

    默认仍是 ``server/model-provider.enc``。隔离测试可设置 ``MODEL_PROVIDER_FILE``
    指向 ``tests/.runtime`` 下的不存在路径，从源头保证测试不会读取真实的线上模型
    配置；生产环境不设置该变量时行为完全不变。
    """
    override = os.getenv("MODEL_PROVIDER_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(BASE_DIR) / "model-provider.enc"


def _strong_secret(value: str) -> str | None:
    """返回至少 32 字符且不是 dev-secret 的密钥，否则返回 None。

    注意：不做 strip，保持与旧版密钥派生（直接使用 JWT_SECRET 原文）一致，
    避免已有 model-provider.enc 在密钥带空白时无法解密。MODEL_SETTINGS_SECRET
    在 config.py 已做 strip。
    """
    secret = value or ""
    if len(secret) < 32 or secret == "dev-secret":
        return None
    return secret


def _fernet_for(secret: str) -> Fernet:
    key = hashlib.sha256(("model-provider:" + secret).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def cipher() -> Fernet:
    """加密写入使用的密钥：``MODEL_SETTINGS_SECRET`` 优先，生产环境强制单独配置。

    生产环境禁止回退 ``JWT_SECRET``，避免轮换 JWT 密钥后 ``model-provider.enc``
    无法解密（T13）。开发环境未设置 ``MODEL_SETTINGS_SECRET`` 时沿用旧行为回退。
    """
    secret = _strong_secret(Config.MODEL_SETTINGS_SECRET)
    if secret is None:
        if Config.is_production():
            raise ValueError(
                "生产环境必须单独设置 MODEL_SETTINGS_SECRET（至少 32 字符），禁止回退 JWT_SECRET")
        secret = _strong_secret(Config.JWT_SECRET)
    if secret is None:
        raise ValueError("请先在服务端配置至少 32 字符的 MODEL_SETTINGS_SECRET 或 JWT_SECRET")
    return _fernet_for(secret)


def _atomic_write(payload: bytes) -> None:
    path = settings_path()
    with NamedTemporaryFile(dir=path.parent, prefix=".model-provider-", delete=False) as file:
        temp = Path(file.name)
    try:
        temp.write_bytes(payload)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def load_settings() -> dict:
    try:
        data = settings_path().read_bytes()
    except FileNotFoundError:
        return {"provider": "ollama", "base_url": "", "model": "", "api_key": ""}

    primary = _strong_secret(Config.MODEL_SETTINGS_SECRET)
    legacy = _strong_secret(Config.JWT_SECRET)
    if legacy == primary:
        legacy = None
    if primary is None and legacy is None:
        raise ValueError("请先在服务端配置至少 32 字符的 MODEL_SETTINGS_SECRET 或 JWT_SECRET")

    if primary is not None:
        try:
            return json.loads(_fernet_for(primary).decrypt(data))
        except InvalidToken:
            pass

    # 旧版本在未设置 MODEL_SETTINGS_SECRET 时用 JWT_SECRET 派生密钥：先解密，
    # 若已有独立密钥则透明升级重写，实现“已有加密配置安全升级”。
    if legacy is not None:
        plaintext = _fernet_for(legacy).decrypt(data)
        if primary is not None:
            logger.info("model-provider.enc 已从 JWT_SECRET 派生密钥升级为 MODEL_SETTINGS_SECRET")
            _atomic_write(_fernet_for(primary).encrypt(plaintext))
        else:
            logger.warning("生产环境建议单独设置 MODEL_SETTINGS_SECRET，当前仍使用 JWT_SECRET 派生密钥解密")
        return json.loads(plaintext)

    raise InvalidToken()


def prepare_settings(body: dict, previous: dict) -> dict:
    provider = body.get("provider")
    if provider not in ("ollama", "openai"):
        raise ValueError("请选择模型服务")
    if provider == "ollama":
        return {**previous, "provider": provider}
    values = {}
    for name, limit in (("base_url", 512), ("model", 256), ("api_key", 4096)):
        value = body.get(name, "")
        if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
            raise ValueError("模型配置格式有误")
        values[name] = value.strip()
    url = values["base_url"].rstrip("/")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or "?" in url or "#" in url or "\\" in url or any(c.isspace() for c in url)):
        raise ValueError("请输入中转站的 HTTPS API Base URL")
    _ = parsed.port
    values["base_url"] = url
    if not values["api_key"] and url == previous["base_url"]:
        values["api_key"] = previous["api_key"]
    if not values["model"] or not values["api_key"]:
        raise ValueError("请填写模型名称和 API Key。更换 API 地址时请重新输入 Key")
    return {"provider": provider, **values}


def save_settings(settings: dict) -> None:
    path = settings_path()
    if settings["provider"] == "ollama" and not path.exists():
        return
    payload = cipher().encrypt(json.dumps(settings).encode())
    _atomic_write(payload)


def openai_chat(settings: dict, **options) -> ChatOpenAI:
    return ChatOpenAI(
        model=settings["model"], base_url=settings["base_url"], api_key=settings["api_key"],
        max_retries=0, http_client=httpx.Client(follow_redirects=False),
        use_responses_api=False, **options,
    )
