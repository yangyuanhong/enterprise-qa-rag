"""T09 集成凭据：token 只存 SHA-256，身份绑定到现有用户，知识库范围在服务端强制。

凭据文件示例（不含明文 token）：

```json
{
  "clients": [
    {
      "name": "hermes-local",
      "token_sha256": "64 位十六进制 SHA-256",
      "username": "hermes",
      "kb_ids": [1, 2],
      "permissions": ["kb:read", "document:read", "document:write", "search", "ask", "kb:intent", "memory", "image"]
    }
  ]
}
```

``kb:intent`` 是独立的最小权限，只允许无状态 KB/聊天意图分类；它不授予
``search``、文档读取或 ``ask``。只含 ``search`` 的现有凭据可继续做显式/个人本地检索，
但歧义分类会返回 403，直到操作者显式追加 ``kb:intent``。

安全规则：
* 只接受 ``Authorization: Bearer <token>``，不接受 user_id / username 参数覆盖身份；
* 凭据文件缺失、损坏或配置非法时认证失败（fail closed），不退回开发默认值；
* 知识库范围由 ``kb_ids`` 固定，越界请求在 API 层拒绝；
* 不接受用户口令，不把 token 写入日志或响应。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

from flask import g, request

from config import BASE_DIR, Config
from extensions import db
from models import User
from utils.response import integration_error

logger = logging.getLogger(__name__)

# 首版工具需要的最小权限集合；未列出的权限一律视为配置错误。
KNOWN_PERMISSIONS = frozenset({
    "kb:read",
    "document:read",
    "document:write",
    "search",
    "ask",
    # 仅允许调用无状态 KB/聊天意图分类；不授予检索、文档或问答能力。
    "kb:intent",
    # 仅允许显式微信偏好 CRUD；不包含任何知识库/文档/问答能力。
    "memory",
    # 仅允许 AICodeWith 生图任务的创建/状态查询；不授予其他集成能力。
    "image",
})
MIN_TOKEN_LENGTH = 20
TOKEN_HASH_RE_LEN = 64


class IntegrationConfigError(RuntimeError):
    """集成凭据配置缺失或非法；调用方应返回 503，而不是放行。"""


class IntegrationAuthError(RuntimeError):
    """token 无效、用户不存在或被禁用。"""


@dataclass(frozen=True)
class IntegrationPrincipal:
    """认证后的集成客户端；kb_ids 是服务端强制范围，不能由请求参数扩大。"""

    name: str
    username: str
    user_id: int
    kb_ids: tuple[int, ...]
    permissions: frozenset[str]

    def allows_kb(self, kb_id: int) -> bool:
        return kb_id in self.kb_ids

    def has(self, permission: str) -> bool:
        return permission in self.permissions


def _resolve_path(value: str) -> Path:
    """相对路径以 server/ 为基准，和项目其他配置保持一致。"""
    path = Path(value)
    if not path.is_absolute():
        path = Path(BASE_DIR) / path
    return path.resolve()


class IntegrationAuthService:
    """凭据文件读取、token 校验和用户绑定。"""

    _cache_key: tuple[str, int, int] | None = None
    _clients: list[dict] | None = None

    @classmethod
    def credentials_path(cls) -> Path | None:
        raw = (Config.INTEGRATION_CREDENTIALS_FILE or "").strip()
        return _resolve_path(raw) if raw else None

    @classmethod
    def validate_config(cls) -> None:
        """应用启动时校验；集成关闭时不做任何事。"""
        if not Config.INTEGRATION_ENABLED:
            return
        cls._load(force=True)

    @classmethod
    def _load(cls, force: bool = False) -> list[dict]:
        path = cls.credentials_path()
        if path is None:
            raise IntegrationConfigError(
                "INTEGRATION_ENABLED=1 但未配置 INTEGRATION_CREDENTIALS_FILE")
        if not path.is_file():
            raise IntegrationConfigError("集成凭据文件不存在")
        stat = path.stat()
        cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
        if not force and cls._clients is not None and cls._cache_key == cache_key:
            return cls._clients
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 不把文件内容带进错误
            raise IntegrationConfigError(f"集成凭据文件不是合法 JSON：{type(exc).__name__}") from exc
        clients = raw.get("clients") if isinstance(raw, dict) else None
        if not isinstance(clients, list) or not clients:
            raise IntegrationConfigError("集成凭据文件缺少非空 clients 数组")

        normalized: list[dict] = []
        names: set[str] = set()
        hashes: set[str] = set()
        for index, item in enumerate(clients):
            if not isinstance(item, dict):
                raise IntegrationConfigError(f"clients[{index}] 必须是对象")
            name = str(item.get("name") or "").strip()
            username = str(item.get("username") or "").strip()
            token_hash = str(item.get("token_sha256") or "").strip().lower()
            kb_ids = item.get("kb_ids")
            permissions = item.get("permissions")
            if not name or len(name) > 64:
                raise IntegrationConfigError(f"clients[{index}].name 非法")
            if name in names:
                raise IntegrationConfigError(f"clients[{index}].name 重复")
            if not username:
                raise IntegrationConfigError(f"clients[{index}].username 不能为空")
            if (len(token_hash) != TOKEN_HASH_RE_LEN
                    or any(c not in "0123456789abcdef" for c in token_hash)):
                raise IntegrationConfigError(
                    f"clients[{index}].token_sha256 必须是 64 位十六进制")
            if token_hash in hashes:
                raise IntegrationConfigError(f"clients[{index}].token_sha256 重复")
            if (not isinstance(kb_ids, list) or not kb_ids
                    or any(isinstance(v, bool) or not isinstance(v, int) or v <= 0
                           for v in kb_ids)):
                raise IntegrationConfigError(
                    f"clients[{index}].kb_ids 必须是非空正整数数组")
            if len(set(kb_ids)) != len(kb_ids):
                raise IntegrationConfigError(f"clients[{index}].kb_ids 有重复值")
            if (not isinstance(permissions, list) or not permissions
                    or any(not isinstance(v, str) for v in permissions)):
                raise IntegrationConfigError(
                    f"clients[{index}].permissions 必须是非空字符串数组")
            unknown = set(permissions) - KNOWN_PERMISSIONS
            if unknown:
                raise IntegrationConfigError(
                    f"clients[{index}].permissions 含未知权限：{sorted(unknown)}")
            names.add(name)
            hashes.add(token_hash)
            normalized.append({
                "name": name,
                "username": username,
                "token_sha256": token_hash,
                "kb_ids": tuple(int(v) for v in kb_ids),
                "permissions": frozenset(permissions),
            })
        cls._clients = normalized
        cls._cache_key = cache_key
        return normalized

    @classmethod
    def authenticate(cls, token: str) -> tuple[IntegrationPrincipal, User]:
        """校验 token 并加载绑定用户；失败抛 IntegrationAuthError。"""
        if not token or len(token) < MIN_TOKEN_LENGTH:
            raise IntegrationAuthError("集成凭据无效")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        clients = cls._load()
        matched: dict | None = None
        # 遍历全部条目并使用 compare_digest，避免按名称/前缀的时序差异。
        for client in clients:
            if hmac.compare_digest(digest, client["token_sha256"]):
                matched = client
        if matched is None:
            raise IntegrationAuthError("集成凭据无效")
        user = User.query.filter_by(username=matched["username"]).first()
        if user is None or user.status != 1:
            raise IntegrationAuthError("绑定账号不存在或已被禁用")
        principal = IntegrationPrincipal(
            name=matched["name"],
            username=matched["username"],
            user_id=user.id,
            kb_ids=matched["kb_ids"],
            permissions=matched["permissions"],
        )
        return principal, user

    @classmethod
    def has_permission(cls, client_name: str, permission: str) -> bool:
        """后台投递前重新读取凭据文件，核对客户端权限和绑定账号状态。

        不持有明文 token，不打印凭据内容；文件缺失/损坏/客户端被删除都返回
        False（fail closed），让自动投递跳过并保留手动结果链接。
        """
        if not client_name:
            return False
        try:
            clients = cls._load()
        except IntegrationConfigError:
            return False
        for client in clients:
            if client["name"] != client_name:
                continue
            if permission not in client["permissions"]:
                return False
            user = User.query.filter_by(username=client["username"]).first()
            return user is not None and user.status == 1
        return False


def _extract_bearer() -> str:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return ""
    return header[7:].strip()


def integration_required(permission: str):
    """认证 + 权限装饰器；身份和知识库范围只来自服务端凭据。"""

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if not Config.INTEGRATION_ENABLED:
                return integration_error(
                    "集成接口未启用", "integration_disabled", 503)
            token = _extract_bearer()
            if not token:
                return integration_error("缺少集成凭据", "unauthorized", 401)
            try:
                principal, user = IntegrationAuthService.authenticate(token)
            except IntegrationConfigError as exc:
                # 配置错误只进日志，不把路径/内容返回给调用方。
                logger.error("集成凭据配置错误：%s", exc)
                return integration_error(
                    "集成凭据未正确配置", "integration_misconfigured", 503)
            except IntegrationAuthError as exc:
                logger.warning("集成认证失败：%s", type(exc).__name__)
                return integration_error("集成凭据无效", "unauthorized", 401)
            if not principal.has(permission):
                logger.warning("集成客户端 %s 缺少权限 %s", principal.name, permission)
                return integration_error(
                    "该集成凭据没有此操作权限", "scope_denied", 403)
            g.integration_principal = principal
            g.current_user = user
            return func(*args, **kwargs)

        return wrapper

    return decorator
