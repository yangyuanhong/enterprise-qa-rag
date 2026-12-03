"""T29 私有生图完成后的原生图片优先投递 + 官方链接安全回退。

投递缝（只读核对的 installed WeChatAgent 文档/源码）：

* 原生 Hook 公开了回环 ``/SendTextMsg`` 和 ``/SendImgMsg``；图片必须是
  ``state/hook/outgoing-images`` 下的绝对本地路径，PNG/JPEG/WebP，<=32 MiB，
  并携带 native Bearer token 与账号 basename header。``ret=0`` 只代表提交。
* 图片路径：官方结果 URL 经精确 HTTPS/禁重定向/无凭据校验后，在总期限/字节/
  像素边界内下载，归一化为 PNG 写入 ``outgoing-images/eqa-*.png``，再调用
  ``/SendImgMsg {wxidorgid,path}``。回执只认 reader ``/api/v1/messages`` 中新的
  出站 ``localType=3`` 行，且 MD5/length 与本地 PNG 匹配、``serverId`` 非零。
* 提交前确定性失败（下载/PNG/文件系统/HTTP 4xx/``ret!=0``）才回退
  ``/SendTextMsg`` 官方链接；提交后超时/5xx/畸形响应一律图片 ``unconfirmed``，
  只核对 type-3 回执，绝不改发链接或重发图片。重启时 ``sending`` 只核回执，
  ``preparing`` 可安全重试。``生图结果`` 始终返回手动链接。
* 安全边界：只发送已完成的私聊任务；发送前重新读取当前白名单、工作模式、账号、
  原生 Hook 健康状态和集成凭据的 ``image`` 权限。不调用模型，不发送群消息，
  不读取或记录真实 token 内容，不修改 installed 文件；下载 GET 不携带任何 token。

账号绑定精确对应 installed WeChatAgent：
``readerAccountId = sha256(readerAccountDirectory)``；``readerAccountDirectory``
由 ``state/weflow/WeFlow-config.json`` 的 ``dbPath``/``myWxid`` 按 installed
``reader-account-state.mjs`` 公式计算（db_storage 父目录、myWxid 子目录、
realpath、Windows lower）。原生 Hook 的 ``databaseAccounts[0]`` 只是该目录的
basename，不是 64 位哈希。发送前要求
``active-account.json.id == task.account_id == sha256(directory)``、
reader status 的 ``accountDirectory == basename(directory)``，并用 reader status 的
``ownWxid`` 排除 self 会话；再要求 Hook 的 ``databaseAccounts == [basename]``。
``state/wechat-io-config.json`` 的 ``self_wxid`` 可能为空/旧值，不作为账号绑定依据。
账号切换或任一不一致一律 ``account_changed``，不发送。
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from config import Config
from extensions import db
from models import IntegrationImageTask
from services.image_generation import validate_result_url
from services.integration_auth import IntegrationAuthService

logger = logging.getLogger(__name__)

PRIVATE_RECIPIENT_RE = re.compile(r"^wechat:private:[1-9][0-9]{0,15}$")
ACCOUNT_ID_RE = re.compile(r"^[0-9a-f]{64}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
CONTROL_RE = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]")
TEXT_MARKER = "（本机生图任务，未发送到线上模型）"
TERMINAL_DELIVERY = frozenset({
    "confirmed", "accepted", "unconfirmed", "rejected", "skipped",
})
# Infrastructure/config failures happen before any native submission.  Keep the
# task pending so a later tick can retry safely; never apply this to an
# authorization/account mismatch or to a post-submission ambiguity.
RETRYABLE_DELIVERY = frozenset({
    "config_missing", "config_invalid", "path_outside_root",
    "native_token_missing", "native_token_invalid",
    "reader_token_invalid", "reader_identity_missing", "reader_unavailable",
    "hook_unavailable", "hook_not_ready", "hook_version_changed",
    "account_missing", "account_ambiguous", "root_missing",
})
MAX_CONFIG_BYTES = 512 * 1024
IMAGE_PREFIX = "eqa-"
IMAGE_XML_MD5_RE = re.compile(r'md5="([0-9a-fA-F]{32})"')
IMAGE_XML_LENGTH_RE = re.compile(r'(?:hd)?length="([0-9]+)"')


class DeliverySkip(Exception):
    """Pre-send refusal; the manual result URL remains available."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _DeliveryError(Exception):
    def __init__(self, code: str, status: int = 0, ambiguous: bool = False):
        super().__init__(code)
        self.code = code
        self.status = status
        self.ambiguous = ambiguous


class _ImageFailure(Exception):
    """Definitive image-preparation failure; safe to fall back to the link."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        logger.warning("image_delivery refused redirect status=%s", code)
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _open_upstream(request, timeout: float):
    """Only network exit; tests replace this, no real message is sent."""
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)


def _read_bounded(response, deadline: float) -> bytes:
    limit = int(Config.IMAGE_DELIVERY_MAX_RESPONSE_BYTES)
    chunks: list[bytes] = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise _DeliveryError("timeout", ambiguous=True)
        chunk = response.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise _DeliveryError("response_too_large", ambiguous=True)
        chunks.append(chunk)
    return b"".join(chunks)


def _read_image_bounded(response, deadline: float) -> bytes:
    limit = int(Config.IMAGE_DOWNLOAD_MAX_BYTES)
    chunks: list[bytes] = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise _ImageFailure("image_download_timeout")
        chunk = response.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise _ImageFailure("image_download_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


def _download_png(url: str) -> bytes:
    """Bounded official download, normalized to PNG; no redirects/credentials."""
    try:
        url = validate_result_url(url)
    except ValueError as exc:
        raise _ImageFailure("invalid_result_url") from exc
    request = urllib.request.Request(
        url,
        headers={"Accept": "image/png,image/*;q=0.8"},
        method="GET",
    )
    deadline = time.monotonic() + float(Config.IMAGE_DOWNLOAD_TIMEOUT_SECONDS)
    timeout = max(0.5, float(Config.IMAGE_DOWNLOAD_TIMEOUT_SECONDS))
    try:
        with _open_upstream(request, timeout) as response:
            status = int(getattr(response, "status", 200))
            if status != 200:
                raise _ImageFailure(f"image_http_{status}")
            raw = _read_image_bounded(response, deadline)
    except _ImageFailure:
        raise
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        try:
            exc.close()
        except Exception:  # noqa: BLE001
            pass
        raise _ImageFailure(f"image_http_{status}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _ImageFailure("image_download_failed") from exc
    except Exception as exc:  # noqa: BLE001
        raise _ImageFailure("image_download_failed") from exc

    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > int(Config.IMAGE_MAX_PIXELS):
                raise _ImageFailure("image_too_many_pixels")
            image.load()
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            output = io.BytesIO()
            image.save(output, format="PNG", optimize=False)
            png = output.getvalue()
    except _ImageFailure:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise _ImageFailure("image_invalid") from exc
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise _ImageFailure("image_invalid")
    if len(png) > int(Config.IMAGE_PNG_MAX_BYTES):
        raise _ImageFailure("image_png_too_large")
    return png


def _request_json(request: urllib.request.Request, deadline: float) -> dict:
    timeout = max(0.1, min(
        float(Config.IMAGE_DELIVERY_TIMEOUT_SECONDS),
        max(0.1, deadline - time.monotonic()),
    ))
    try:
        with _open_upstream(request, timeout) as response:
            status = getattr(response, "status", 200)
            status = int(status)
            if status != 200:
                raise _DeliveryError(f"http_{status}", status=status)
            raw = _read_bounded(response, deadline)
    except _DeliveryError:
        raise
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        try:
            exc.close()
        except Exception:  # noqa: BLE001
            pass
        raise _DeliveryError(f"http_{status}", status=status) from exc
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            raise _DeliveryError("network", ambiguous=True) from exc
        raise _DeliveryError("network", ambiguous=True) from exc
    except TimeoutError as exc:
        raise _DeliveryError("network", ambiguous=True) from exc
    except OSError as exc:
        raise _DeliveryError("network", ambiguous=True) from exc
    except Exception as exc:  # noqa: BLE001
        raise _DeliveryError("invalid_response", ambiguous=True) from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _DeliveryError("invalid_response", ambiguous=True) from exc
    if not isinstance(payload, dict):
        raise _DeliveryError("invalid_response", ambiguous=True)
    return payload


def _safe_json_file(path: Path, root: Path) -> dict:
    try:
        real = path.resolve()
        real.relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise DeliverySkip("path_outside_root") from exc
    try:
        if not real.is_file() or real.stat().st_size > MAX_CONFIG_BYTES:
            raise DeliverySkip("config_missing")
        raw = real.read_text(encoding="utf-8-sig")
    except DeliverySkip:
        raise
    except OSError as exc:
        raise DeliverySkip("config_missing") from exc
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DeliverySkip("config_invalid") from exc
    if not isinstance(value, dict):
        raise DeliverySkip("config_invalid")
    return value


def _read_token(path: Path, root: Path) -> str:
    try:
        real = path.resolve()
        real.relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise DeliverySkip("path_outside_root") from exc
    try:
        value = real.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise DeliverySkip("native_token_missing") from exc
    if not HEX64_RE.fullmatch(value):
        raise DeliverySkip("native_token_invalid")
    return value


def _loopback_base(value: object) -> str:
    text = str(value or "").strip()
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise DeliverySkip("loopback_required") from exc
    if parsed.scheme != "http":
        raise DeliverySkip("loopback_required")
    if (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise DeliverySkip("loopback_required")
    if parsed.username or parsed.password or parsed.path not in ("", "/") \
            or parsed.query or parsed.fragment:
        raise DeliverySkip("loopback_required")
    return urllib.parse.urlunsplit(("http", parsed.netloc, "", "", ""))


def _onebot_id(value: str) -> int:
    digest = hashlib.sha256(str(value).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % 2147483647 + 1


def _private_whitelist(config: dict) -> set[str]:
    wechat = config.get("wechat") if isinstance(config.get("wechat"), dict) else {}
    raw = wechat.get("whitelist", {}).get("private") if isinstance(
        wechat.get("whitelist"), dict) else []
    items: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str) and item.strip():
            items.add(item.strip())
        elif isinstance(item, dict) and item.get("id") is not None:
            items.add(str(item["id"]).strip())
    return items


def _work_mode(config: dict, key: str) -> str:
    wechat = config.get("wechat") if isinstance(config.get("wechat"), dict) else {}
    modes = wechat.get("workModes") if isinstance(
        wechat.get("workModes"), dict) else {}
    value = modes.get(key)
    return str(value).strip() if isinstance(value, str) and value.strip() else "social"


def _validate_installed(config: dict, task: IntegrationImageTask) -> str:
    runtime = config.get("runtime") if isinstance(config.get("runtime"), dict) else {}
    if str(runtime.get("sender") or "").strip() != "wechat-hook":
        raise DeliverySkip("sender_backend_unsupported")
    match = PRIVATE_RECIPIENT_RE.fullmatch(task.recipient_key or "")
    if not match:
        raise DeliverySkip("not_private")
    chat_id = task.recipient_key.rsplit(":", 1)[-1]
    whitelist = _private_whitelist(config)
    if chat_id not in whitelist and task.recipient_key not in whitelist:
        raise DeliverySkip("whitelist_revoked")
    if _work_mode(config, task.recipient_key) != "social":
        raise DeliverySkip("work_mode_changed")
    hook = config.get("hook") if isinstance(config.get("hook"), dict) else {}
    return _loopback_base(hook.get("baseUrl"))


def _normalize_chat_key(value: object) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"[0-9]{1,32}", text):
        return f"wechat:private:{text}"
    return text


def _plugin_allowlist(task: IntegrationImageTask) -> bool | None:
    """Re-read the optional DSH profile managed block.

    Returns ``None`` when no patch path is configured (the installed whitelist,
    work mode, account and ``image`` permission are still checked).  A configured
    missing/corrupt block fails closed.
    """
    raw = str(Config.WECHATAGENT_DSH_PATCH or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute() or not path.is_file():
        raise DeliverySkip("plugin_allowlist_unverified")
    try:
        if path.stat().st_size > MAX_CONFIG_BYTES:
            raise DeliverySkip("plugin_allowlist_unverified")
        text = path.read_text(encoding="utf-8-sig")
    except DeliverySkip:
        raise
    except OSError as exc:
        raise DeliverySkip("plugin_allowlist_unverified") from exc
    start = text.find("# >>> wechat-kb-local-bridge")
    end = text.find("# <<< wechat-kb-local-bridge", start + 1)
    if start < 0 or end < 0:
        raise DeliverySkip("plugin_allowlist_unverified")
    block = text[start:end]
    match = re.search(r"config:\s*(\{[^\n]*\})", block)
    if not match:
        raise DeliverySkip("plugin_allowlist_unverified")
    try:
        config = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise DeliverySkip("plugin_allowlist_unverified") from exc
    if not isinstance(config, dict):
        raise DeliverySkip("plugin_allowlist_unverified")
    allowed = {
        _normalize_chat_key(item)
        for item in (config.get("allowedPrivateChats") or [])
        if _normalize_chat_key(item)
    }
    return task.recipient_key in allowed


def _hook_health(base: str, token: str, hook_account: str,
                 config: dict) -> None:
    request = urllib.request.Request(
        f"{base}/WeChatAgent/health",
        headers={
            "Authorization": f"Bearer {token}",
            "X-WeChatAgent-Account": hook_account,
            "Accept": "application/json",
        },
        method="GET",
    )
    deadline = time.monotonic() + float(Config.IMAGE_DELIVERY_TIMEOUT_SECONDS)
    try:
        health = _request_json(request, deadline)
    except _DeliveryError as exc:
        raise DeliverySkip("hook_unavailable") from exc
    if health.get("integration") != "WeChatAgent-1" \
            or health.get("backend") != "wechat-hook":
        raise DeliverySkip("hook_not_ready")
    if health.get("nativeTextSend") is not True:
        raise DeliverySkip("native_text_unsupported")
    if health.get("startupState") not in (None, "ready"):
        raise DeliverySkip("hook_not_ready")
    accounts = health.get("databaseAccounts")
    if not isinstance(accounts, list) or not accounts:
        raise DeliverySkip("account_missing")
    if len(accounts) != 1 or not isinstance(accounts[0], str):
        raise DeliverySkip("account_ambiguous")
    # The hook field is the WeChat database account folder (basename), not the
    # 64-hex reader account-store hash.
    if accounts[0].lower() != hook_account.lower():
        raise DeliverySkip("account_changed")
    hook = config.get("hook") if isinstance(config.get("hook"), dict) else {}
    expected = str(hook.get("expectedVersion") or "").strip()
    if expected and str(health.get("version") or "") != expected:
        raise DeliverySkip("hook_version_changed")


def _reader_endpoint(io: dict) -> tuple[str, str]:
    base = _loopback_base(io.get("reader_base_url"))
    token = str(io.get("reader_token") or "").strip()
    if not HEX64_RE.fullmatch(token):
        raise DeliverySkip("reader_token_invalid")
    return base, token


def _reader_status(base: str, token: str) -> dict:
    request = urllib.request.Request(
        f"{base}/api/v1/reader/status",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        method="GET",
    )
    deadline = time.monotonic() + float(Config.IMAGE_DELIVERY_TIMEOUT_SECONDS)
    try:
        payload = _request_json(request, deadline)
    except _DeliveryError as exc:
        raise DeliverySkip("reader_unavailable") from exc
    if payload.get("backend") != "weflow-cli-nt":
        raise DeliverySkip("reader_unavailable")
    if not isinstance(payload.get("ownWxid"), str) or not payload["ownWxid"].strip():
        raise DeliverySkip("reader_identity_missing")
    if not isinstance(payload.get("accountDirectory"), str) \
            or not payload["accountDirectory"].strip():
        raise DeliverySkip("reader_identity_missing")
    return payload


def _reader_account_directory(root: Path, settings: dict) -> Path:
    """Exact port of installed ``reader-account-state.readerAccountDirectory``.

    The DSH account store directory is ``state/accounts/<readerAccountId>`` where
    ``readerAccountId = sha256(this full, real, lowercased directory)``.  The
    native hook's ``databaseAccounts`` field is only the basename of this path.
    """
    db_path = str(settings.get("dbPath") or "").strip()
    my_wxid = str(settings.get("myWxid") or "").strip()
    if not db_path or not my_wxid or db_path.startswith(("safe:", "userdpapi:")):
        raise DeliverySkip("reader_config_invalid")
    source = Path(db_path)
    if not source.is_absolute():
        directory = Path(os.path.abspath(root / source))
    else:
        directory = Path(os.path.abspath(source))
    if directory.name.lower() == "db_storage":
        directory = directory.parent
    if not (directory / "db_storage").exists() \
            and directory.name.lower() != my_wxid.lower():
        directory = directory / my_wxid
    if directory.exists():
        directory = Path(os.path.realpath(directory))
    if os.name == "nt":
        directory = Path(str(directory).lower())
    return directory


def _account_binding(root: Path, task: IntegrationImageTask,
                     reader_base: str, reader_token: str) -> dict:
    """Bind the stored reader-account hash to the live hook account folder.

    Required equalities:
      * active-account.json.id == task.account_id (account switch guard)
      * sha256(readerAccountDirectory(WeFlow-config)) == task.account_id
      * reader status.accountDirectory == basename(readerAccountDirectory)
      * reader status.ownWxid == WeFlow-config.myWxid
    The hook health then compares ``databaseAccounts[0]`` to that basename.
    """
    active = _safe_json_file(
        root / "state" / "weflow" / "active-account.json", root)
    active_id = str(active.get("id") or "").strip().lower()
    task_account = str(task.account_id or "").strip().lower()
    if not HEX64_RE.fullmatch(active_id) or active_id != task_account:
        raise DeliverySkip("account_changed")

    settings = _safe_json_file(
        root / "state" / "weflow" / "WeFlow-config.json", root)
    directory = _reader_account_directory(root, settings)
    computed = hashlib.sha256(str(directory).encode("utf-8")).hexdigest()
    if computed != active_id:
        raise DeliverySkip("account_changed")

    reader = _reader_status(reader_base, reader_token)
    hook_account = str(reader.get("accountDirectory") or "").strip()
    if hook_account.lower() != directory.name.lower():
        raise DeliverySkip("account_changed")
    own_wxid = str(reader.get("ownWxid") or "").strip()
    if not own_wxid:
        raise DeliverySkip("reader_identity_missing")
    return {
        "store_id": active_id,
        "hook_account": hook_account,
        "directory": directory,
        "own_wxid": own_wxid,
    }


def _reader_sessions(base: str, token: str, self_wxid: str) -> list:
    request = urllib.request.Request(
        f"{base}/api/v1/sessions?limit=500",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        method="GET",
    )
    deadline = time.monotonic() + float(Config.IMAGE_DELIVERY_TIMEOUT_SECONDS)
    try:
        payload = _request_json(request, deadline)
    except _DeliveryError as exc:
        raise DeliverySkip("reader_unavailable") from exc
    sessions = payload.get("sessions")
    if not isinstance(sessions, list):
        raise DeliverySkip("reader_unavailable")
    return sessions


def _reader_messages(base: str, token: str, wxid: str) -> list:
    request = urllib.request.Request(
        f"{base}/api/v1/messages?talker={urllib.parse.quote(wxid, safe='')}"
        "&limit=100",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        method="GET",
    )
    deadline = time.monotonic() + float(Config.IMAGE_DELIVERY_TIMEOUT_SECONDS)
    try:
        payload = _request_json(request, deadline)
    except _DeliveryError as exc:
        raise DeliverySkip("reader_unavailable") from exc
    rows = payload.get("messages")
    if not isinstance(rows, list):
        raise DeliverySkip("reader_unavailable")
    return rows


def _local_id(row: dict) -> int:
    value = row.get("localId")
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, str) and value.isdigit() and len(value) <= 20:
        number = int(value)
        return number if number > 0 else 0
    return 0


def _row_text(row: dict) -> str:
    for key in ("fullText", "content", "parsedContent"):
        value = row.get(key)
        if isinstance(value, str):
            return value.strip()
    return ""


def _wait_receipt(base: str, token: str, wxid: str, text: str,
                  baseline: set[str], started_at: float) -> dict | None:
    """Port the adapter's documented database-receipt check.

    Poll ``/api/v1/messages?talker=<wxid>&limit=100`` for a new outgoing text
    row with the exact text and a non-zero ``serverId``.  No new submission is
    made here; this only confirms/denies the already-submitted text.
    """
    deadline = time.monotonic() + float(
        Config.IMAGE_DELIVERY_RECEIPT_TIMEOUT_SECONDS)
    poll = float(Config.IMAGE_DELIVERY_RECEIPT_POLL_SECONDS)
    candidate: str | None = None
    lower_time = int(started_at) - 30
    while time.monotonic() < deadline:
        try:
            rows = _reader_messages(base, token, wxid)
        except DeliverySkip:
            rows = []
        candidates: list[dict] = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("isSend"):
                continue
            local_type = row.get("localType")
            if local_type is not None and local_type != 1:
                continue
            local_id = _local_id(row)
            if not local_id or str(local_id) in baseline:
                continue
            create_time = row.get("createTime")
            if isinstance(create_time, (int, float)) \
                    and int(create_time) < lower_time:
                continue
            if _row_text(row) != text.strip():
                continue
            candidates.append(row)
        candidates.sort(key=lambda row: (
            float(row.get("createTime") or 0), _local_id(row)))
        if candidate is None and candidates:
            candidate = str(_local_id(candidates[0]))
        for row in candidates:
            if str(_local_id(row)) != candidate:
                continue
            server_id = row.get("serverId")
            if isinstance(server_id, int) and server_id > 0:
                return {
                    "message_id": _local_id(row),
                    "receipt": "wechat-server-id",
                    "delivered": "database-confirmed",
                }
            if isinstance(server_id, str) and server_id.isdigit() \
                    and int(server_id) > 0:
                return {
                    "message_id": _local_id(row),
                    "receipt": "wechat-server-id",
                    "delivered": "database-confirmed",
                }
        time.sleep(poll)
    return None


def _resolve_target(sessions: list, self_wxid: str, target: int) -> str:
    matches: list[str] = []
    for item in sessions:
        if not isinstance(item, dict):
            continue
        username = str(item.get("username") or "").strip()
        if not username or username == self_wxid or "@chatroom" in username:
            continue
        mapped = item.get("conversationId")
        if isinstance(mapped, int) and mapped > 0:
            current = mapped
        elif isinstance(mapped, str) and mapped.isdigit() and int(mapped) > 0:
            current = int(mapped)
        else:
            current = _onebot_id(username)
        if current == target:
            matches.append(username)
    if not matches:
        raise DeliverySkip("target_unmapped")
    if len(matches) != 1:
        raise DeliverySkip("target_ambiguous")
    return matches[0]


def _native_send(base: str, token: str, hook_account: str, wxid: str,
                 text: str) -> bool:
    body = json.dumps({"wxidorgid": wxid, "msg": text},
                      ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/SendTextMsg",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "X-WeChatAgent-Account": hook_account,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    deadline = time.monotonic() + float(Config.IMAGE_DELIVERY_TIMEOUT_SECONDS)
    payload = _request_json(request, deadline)
    return payload.get("ret") in (0, "0")


def _native_send_image(base: str, token: str, hook_account: str, wxid: str,
                       image_path: str) -> bool:
    body = json.dumps({"wxidorgid": wxid, "path": image_path},
                      ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/SendImgMsg",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "X-WeChatAgent-Account": hook_account,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    deadline = time.monotonic() + float(Config.IMAGE_DELIVERY_TIMEOUT_SECONDS)
    payload = _request_json(request, deadline)
    return payload.get("ret") in (0, "0")


def _cleanup_outgoing(directory: Path, keep: Path | None = None) -> None:
    """Delete only our own aged/overflow PNGs; never touch task1-* or others."""
    try:
        parts = list(directory.glob(f"{IMAGE_PREFIX}*.part"))
    except OSError:
        parts = []
    cutoff = time.time() - int(Config.IMAGE_OUTGOING_MAX_AGE_SECONDS)
    for item in parts:
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink(missing_ok=True)
        except OSError:
            continue
    try:
        files = [
            item for item in directory.glob(f"{IMAGE_PREFIX}*.png")
            if item.is_file()
        ]
    except OSError:
        return

    def _mtime(item: Path) -> float:
        try:
            return item.stat().st_mtime
        except OSError:
            return 0.0

    files.sort(key=_mtime, reverse=True)
    for index, item in enumerate(files):
        if keep is not None and item == keep:
            continue
        try:
            if index >= int(Config.IMAGE_OUTGOING_KEEP) \
                    or _mtime(item) < cutoff:
                item.unlink(missing_ok=True)
        except OSError:
            continue


def _write_png(root: Path, delivery_id: str, png: bytes) -> Path:
    directory = root / "state" / "hook" / "outgoing-images"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        real_dir = directory.resolve()
        real_dir.relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise _ImageFailure("image_path_invalid") from exc
    final = (directory / f"{IMAGE_PREFIX}{delivery_id}.png").resolve()
    try:
        final.relative_to(real_dir)
    except ValueError as exc:
        raise _ImageFailure("image_path_invalid") from exc
    temp = final.with_name(final.name + ".part")
    try:
        with open(temp, "wb") as handle:
            handle.write(png)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, final)
        try:
            os.chmod(final, 0o600)
        except OSError:
            pass
    except OSError as exc:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise _ImageFailure("image_write_failed") from exc
    _cleanup_outgoing(directory, keep=final)
    return final


def _image_xml_fields(row: dict) -> tuple[str, int]:
    text = _row_text(row)
    md5_match = IMAGE_XML_MD5_RE.search(text)
    length_match = IMAGE_XML_LENGTH_RE.search(text)
    md5 = md5_match.group(1).lower() if md5_match else ""
    length = int(length_match.group(1)) if length_match else 0
    return md5, length


def _wait_image_receipt(base: str, token: str, wxid: str, md5: str,
                        size: int, baseline: set[str],
                        started_at: float) -> dict | None:
    """Only a new type-3 outgoing row that identifies *this* image confirms."""
    deadline = time.monotonic() + float(
        Config.IMAGE_DELIVERY_RECEIPT_TIMEOUT_SECONDS)
    poll = float(Config.IMAGE_DELIVERY_RECEIPT_POLL_SECONDS)
    lower_time = int(started_at) - 30
    while time.monotonic() < deadline:
        try:
            rows = _reader_messages(base, token, wxid)
        except DeliverySkip:
            rows = []
        matches: list[dict] = []
        type3_count = 0
        for row in rows:
            if not isinstance(row, dict) or not row.get("isSend"):
                continue
            if row.get("localType") != 3:
                continue
            local_id = _local_id(row)
            if not local_id or str(local_id) in baseline:
                continue
            create_time = row.get("createTime")
            if isinstance(create_time, (int, float)) \
                    and int(create_time) < lower_time:
                continue
            server_id = row.get("serverId")
            if not ((isinstance(server_id, int) and server_id > 0) or
                    (isinstance(server_id, str) and server_id.isdigit()
                     and int(server_id) > 0)):
                continue
            type3_count += 1
            row_md5, row_length = _image_xml_fields(row)
            if row_md5:
                if row_md5 != md5.lower():
                    continue
            elif row_length and row_length == size:
                if type3_count != 1:
                    continue
            else:
                continue
            matches.append(row)
        if len(matches) == 1:
            return {
                "message_id": _local_id(matches[0]),
                "receipt": "wechat-server-id",
                "delivered": "database-confirmed",
                "type": 3,
            }
        if len(matches) > 1:
            return None
        time.sleep(poll)
    return None


class ImageDeliveryService:
    """At-most-once native picture delivery with a link fallback for one task."""

    @staticmethod
    def _view(task: IntegrationImageTask) -> dict:
        data = {
            "task_id": task.id,
            "status": task.status,
            "auto_delivery": bool(task.recipient_key),
            "delivery_state": task.delivery_state,
            "image_state": task.image_state,
        }
        if task.result_url:
            data["result_url"] = task.result_url
        if task.delivery_error:
            data["delivery_error"] = task.delivery_error
        if task.image_error:
            data["image_error"] = task.image_error
        return data

    @staticmethod
    def _delivery_id(task: IntegrationImageTask) -> str:
        digest = hashlib.sha256(
            f"{task.id}\0{task.result_url}".encode("utf-8")).hexdigest()
        return f"img-{digest[:32]}"

    @classmethod
    def _claim(cls, task: IntegrationImageTask, source: str, target: str,
               **fields) -> bool:
        values = {"delivery_state": target, "updated_at": datetime.now(), **fields}
        updated = IntegrationImageTask.query.filter_by(
            id=task.id, delivery_state=source).update(
                values, synchronize_session=False)
        db.session.commit()
        db.session.expire(task)
        return int(updated or 0) == 1

    @classmethod
    def _claim_image(cls, task: IntegrationImageTask, source: str, target: str,
                     **fields) -> bool:
        values = {"image_state": target, "updated_at": datetime.now(), **fields}
        updated = IntegrationImageTask.query.filter_by(
            id=task.id, image_state=source).update(
                values, synchronize_session=False)
        db.session.commit()
        db.session.expire(task)
        return int(updated or 0) == 1

    @classmethod
    def _finish(cls, task: IntegrationImageTask, state: str,
                error_code: str = "") -> None:
        task.delivery_state = state
        task.delivery_error = error_code
        task.delivery_finished_at = datetime.now()
        db.session.commit()

    @classmethod
    def _finish_image(cls, task: IntegrationImageTask, state: str,
                      error_code: str = "") -> None:
        task.image_state = state
        task.image_error = error_code
        task.image_finished_at = datetime.now()
        db.session.commit()

    @classmethod
    def _skip_link_for_image(cls, task: IntegrationImageTask,
                             error_code: str = "") -> None:
        task.delivery_state = "skipped"
        task.delivery_error = error_code
        task.delivery_finished_at = datetime.now()
        db.session.commit()

    @classmethod
    def settle_image_link(cls, task: IntegrationImageTask) -> None:
        """Reconcile a crash after image terminal state but before link settle."""
        if task.delivery_state != "pending":
            return
        if task.image_state == "confirmed":
            error_code = ""
        elif task.image_state == "unconfirmed":
            error_code = "image_unconfirmed"
        elif task.image_state == "skipped":
            error_code = task.image_error or "image_skipped"
        else:
            return
        task.delivery_state = "skipped"
        task.delivery_error = error_code
        task.delivery_finished_at = datetime.now()
        db.session.commit()

    @classmethod
    def recover_stale_image(cls, task: IntegrationImageTask) -> None:
        """``preparing`` never submitted; ``sending`` is ambiguous and must be
        receipt-checked, not resent or converted into a link."""
        if task.image_state == "preparing":
            IntegrationImageTask.query.filter_by(
                id=task.id, image_state="preparing").update(
                    {"image_state": "pending", "updated_at": datetime.now()},
                    synchronize_session=False)
            db.session.commit()
            db.session.expire(task)

    @classmethod
    def recover_stale(cls, task: IntegrationImageTask) -> None:
        """A ``sending`` row may have been submitted; never resend it.

        A ``checking`` row was refused before any native submission and is safe
        to move back to ``pending``.
        """
        if task.delivery_state == "sending":
            cls._finish(task, "unconfirmed", "delivery_result_unknown")
        elif task.delivery_state == "checking":
            IntegrationImageTask.query.filter_by(
                id=task.id, delivery_state="checking").update(
                    {"delivery_state": "pending", "updated_at": datetime.now()},
                    synchronize_session=False)
            db.session.commit()
            db.session.expire(task)

    @classmethod
    def _prepare(cls, task: IntegrationImageTask) -> dict:
        """Shared authorization/account/target preparation for image and link."""
        if not Config.IMAGE_AUTO_DELIVERY_ENABLED:
            raise DeliverySkip("auto_delivery_disabled")
        if not task.recipient_key:
            raise DeliverySkip("missing_recipient")
        if not task.account_id or not ACCOUNT_ID_RE.fullmatch(
                str(task.account_id).strip().lower()):
            raise DeliverySkip("missing_account")
        try:
            validate_result_url(task.result_url)
        except ValueError as exc:
            raise DeliverySkip("invalid_result_url") from exc
        if not PRIVATE_RECIPIENT_RE.fullmatch(task.recipient_key):
            raise DeliverySkip("not_private")
        expected = hashlib.sha256(
            task.recipient_key.encode("utf-8")).hexdigest()
        if expected != task.chat_scope:
            raise DeliverySkip("scope_mismatch")
        if not IntegrationAuthService.has_permission(
                task.client_name, "image"):
            raise DeliverySkip("permission_revoked")

        root_raw = str(Config.WECHATAGENT_ROOT or "").strip()
        if not root_raw:
            raise DeliverySkip("root_missing")
        root = Path(root_raw)
        if not root.is_absolute() or not root.is_dir():
            raise DeliverySkip("root_missing")

        config = _safe_json_file(root / "config" / "wechatagent.json", root)
        io_config = _safe_json_file(root / "state" / "wechat-io-config.json", root)
        native_token = _read_token(
            root / "state" / "hook" / "native-token.txt", root)
        hook_base = _validate_installed(config, task)
        allowed = _plugin_allowlist(task)
        if allowed is False:
            raise DeliverySkip("plugin_allowlist_revoked")
        reader_base, reader_token = _reader_endpoint(io_config)
        binding = _account_binding(root, task, reader_base, reader_token)
        _hook_health(
            hook_base, native_token, binding["hook_account"], config)
        sessions = _reader_sessions(
            reader_base, reader_token, binding["own_wxid"])
        wxid = _resolve_target(
            sessions, binding["own_wxid"],
            int(task.recipient_key.rsplit(":", 1)[-1]))
        if CONTROL_RE.search(wxid) or not wxid:
            raise DeliverySkip("target_unmapped")
        return {
            "root": root,
            "config": config,
            "io": io_config,
            "native_token": native_token,
            "hook_base": hook_base,
            "reader_base": reader_base,
            "reader_token": reader_token,
            "binding": binding,
            "wxid": wxid,
            "delivery_id": cls._delivery_id(task),
        }

    @classmethod
    def deliver(cls, task: IntegrationImageTask) -> dict:
        if task.status != IntegrationImageTask.STATUS_COMPLETED \
                or not task.result_url:
            return cls._view(task)
        # Only a definitive image failure (or disabled image delivery) may use
        # the link fallback.  Never send a link while an image is pending or
        # ambiguous: that could duplicate the content.
        if task.image_state not in ("", "failed", "disabled"):
            return cls._view(task)
        if task.delivery_state in TERMINAL_DELIVERY:
            return cls._view(task)
        if task.delivery_state == "sending":
            cls._finish(task, "unconfirmed", "delivery_result_unknown")
            return cls._view(task)
        if task.delivery_state == "checking":
            cls.recover_stale(task)
        if task.delivery_state != "pending":
            return cls._view(task)
        try:
            ctx = cls._prepare(task)
        except DeliverySkip as exc:
            if exc.code in RETRYABLE_DELIVERY:
                task.delivery_error = exc.code
                db.session.commit()
            else:
                cls._finish(task, "skipped", exc.code)
            return cls._view(task)

        text = f"生图完成：{task.result_url}\n{TEXT_MARKER}"
        if len(text) > int(Config.IMAGE_DELIVERY_MAX_TEXT_CHARS):
            cls._finish(task, "skipped", "text_too_long")
            return cls._view(task)

        delivery_id = ctx["delivery_id"]
        if not cls._claim(
                task, "pending", "checking",
                delivery_id=delivery_id, delivery_error=""):
            return cls._view(task)

        try:
            baseline_rows = _reader_messages(
                ctx["reader_base"], ctx["reader_token"], ctx["wxid"])
            baseline = {
                str(_local_id(row)) for row in baseline_rows
                if isinstance(row, dict) and _local_id(row)
            }
        except DeliverySkip as exc:
            cls._claim(task, "checking", "pending",
                       delivery_error=exc.code)
            return cls._view(task)

        if not cls._claim(
                task, "checking", "sending",
                delivery_attempted_at=datetime.now()):
            return cls._view(task)

        started_at = time.time()
        try:
            accepted = _native_send(
                ctx["hook_base"], ctx["native_token"],
                ctx["binding"]["hook_account"], ctx["wxid"], text)
        except _DeliveryError as exc:
            if exc.status in (400, 401, 403, 409, 413, 422, 429):
                cls._finish(task, "rejected", f"http_{exc.status}")
                return cls._view(task)
            # Timeout, network loss, 5xx or malformed response: the native
            # submission may have happened.  Check the documented reader receipt
            # once; if present, record confirmed.  Never resend.
            receipt = _wait_receipt(
                ctx["reader_base"], ctx["reader_token"], ctx["wxid"],
                text, baseline, started_at)
            if receipt:
                cls._finish(task, "confirmed")
            else:
                cls._finish(task, "unconfirmed", "delivery_result_unknown")
            return cls._view(task)

        if not accepted:
            cls._finish(task, "rejected", "native_rejected")
            return cls._view(task)

        receipt = _wait_receipt(
            ctx["reader_base"], ctx["reader_token"], ctx["wxid"],
            text, baseline, started_at)
        if receipt:
            cls._finish(task, "confirmed")
        else:
            cls._finish(task, "unconfirmed", "delivery_result_unknown")
        return cls._view(task)

    @classmethod
    def _finish_image_receipt(cls, task: IntegrationImageTask,
                              receipt: dict | None) -> None:
        if receipt:
            cls._finish_image(task, "confirmed")
            cls._skip_link_for_image(task)
        else:
            cls._finish_image(task, "unconfirmed", "delivery_result_unknown")
            cls._skip_link_for_image(task, "image_unconfirmed")

    @classmethod
    def _check_image_receipt(cls, task: IntegrationImageTask) -> dict:
        """Ambiguous image submission: verify only a new type-3 receipt."""
        try:
            ctx = cls._prepare(task)
        except DeliverySkip as exc:
            if exc.code in RETRYABLE_DELIVERY:
                task.image_error = exc.code
                db.session.commit()
                return cls._view(task)
            cls._finish_image(task, "unconfirmed", "image_unconfirmed")
            cls._skip_link_for_image(task, "image_unconfirmed")
            return cls._view(task)
        if not task.image_md5 or not task.image_size:
            cls._finish_image(task, "unconfirmed", "image_unconfirmed")
            cls._skip_link_for_image(task, "image_unconfirmed")
            return cls._view(task)
        if task.image_attempted_at:
            started_at = task.image_attempted_at.timestamp()
        else:
            started_at = time.time()
        receipt = _wait_image_receipt(
            ctx["reader_base"], ctx["reader_token"], ctx["wxid"],
            task.image_md5, int(task.image_size), set(), started_at)
        cls._finish_image_receipt(task, receipt)
        return cls._view(task)

    @classmethod
    def deliver_image(cls, task: IntegrationImageTask) -> dict:
        """Prefer one native picture; only definitive pre-submit failure falls
        back to the existing link delivery.  A post-submit ambiguity is only
        receipt-checked (type 3 / MD5) and never converted into a link."""
        if task.status != IntegrationImageTask.STATUS_COMPLETED \
                or not task.result_url:
            return cls._view(task)
        if task.image_state in ("confirmed", "unconfirmed", "skipped"):
            cls.settle_image_link(task)
            return cls._view(task)
        if task.image_state in ("failed", "disabled"):
            return cls._view(task)
        if task.image_state not in ("pending", "preparing", "sending"):
            return cls._view(task)
        if task.delivery_state in TERMINAL_DELIVERY \
                and task.image_state != "sending":
            # The link already settled (or is terminal); never add a picture.
            cls._finish_image(task, "disabled", "link_already_settled")
            return cls._view(task)
        # An image already submitted is ambiguous even if the feature flag was
        # turned off since; it must only be receipt-checked, never linked.
        if task.image_state == "sending":
            return cls._check_image_receipt(task)
        if not Config.IMAGE_AUTO_IMAGE_ENABLED:
            cls._finish_image(task, "disabled", "image_disabled")
            return cls._view(task)
        if task.image_state == "preparing":
            cls.recover_stale_image(task)
            if task.image_state != "pending":
                return cls._view(task)
        if task.image_state != "pending":
            return cls._view(task)

        try:
            ctx = cls._prepare(task)
        except DeliverySkip as exc:
            if exc.code in RETRYABLE_DELIVERY:
                task.image_error = exc.code
                db.session.commit()
            else:
                cls._finish_image(task, "skipped", exc.code)
                cls._skip_link_for_image(task, exc.code)
            return cls._view(task)

        if not cls._claim_image(
                task, "pending", "preparing",
                image_error="", image_path="", image_md5="", image_size=0):
            return cls._view(task)

        try:
            png = _download_png(task.result_url)
            path = _write_png(ctx["root"], ctx["delivery_id"], png)
            image_md5 = hashlib.md5(png).hexdigest()
            image_size = len(png)
        except _ImageFailure as exc:
            cls._finish_image(task, "failed", exc.code)
            return cls._view(task)
        except Exception:  # noqa: BLE001
            logger.warning("image_delivery preparation failed")
            cls._finish_image(task, "failed", "image_prepare_failed")
            return cls._view(task)

        try:
            baseline_rows = _reader_messages(
                ctx["reader_base"], ctx["reader_token"], ctx["wxid"])
            baseline = {
                str(_local_id(row)) for row in baseline_rows
                if isinstance(row, dict) and _local_id(row)
            }
        except DeliverySkip as exc:
            cls._claim_image(task, "preparing", "pending",
                             image_error=exc.code)
            return cls._view(task)

        if not cls._claim_image(
                task, "preparing", "sending",
                image_path=str(path),
                image_md5=image_md5,
                image_size=image_size,
                image_attempted_at=datetime.now()):
            return cls._view(task)

        started_at = time.time()
        try:
            accepted = _native_send_image(
                ctx["hook_base"], ctx["native_token"],
                ctx["binding"]["hook_account"], ctx["wxid"], str(path))
        except _DeliveryError as exc:
            if exc.status in (400, 401, 403, 409, 413, 422, 429):
                cls._finish_image(task, "failed", f"image_http_{exc.status}")
                return cls._view(task)
            # Ambiguous native image submission: only the documented type-3
            # receipt can confirm it; never send the link in this case.
            receipt = _wait_image_receipt(
                ctx["reader_base"], ctx["reader_token"], ctx["wxid"],
                image_md5, image_size, baseline, started_at)
            cls._finish_image_receipt(task, receipt)
            return cls._view(task)

        if not accepted:
            cls._finish_image(task, "failed", "image_native_rejected")
            return cls._view(task)

        receipt = _wait_image_receipt(
            ctx["reader_base"], ctx["reader_token"], ctx["wxid"],
            image_md5, image_size, baseline, started_at)
        cls._finish_image_receipt(task, receipt)
        return cls._view(task)
