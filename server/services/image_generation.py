"""T27 AICodeWith 官方异步生图服务。

只服务已授权的 WeChatAgent 私聊插件，固定使用官方异步协议：

* ``POST https://api.aicodewith.ai/v1/images/generations``
* ``GET  https://api.aicodewith.ai/v1/tasks/{task_id}``
* ``model=gpt-image-2``、``size=1:1``、``resolution=1K``、``n=1``、``quality=medium``

安全边界：

* API Key 只从后端环境变量读取，不进入请求体、响应、日志、插件或 DSH 配置；
* 所有上游请求禁用重定向，避免 Bearer 被带到其他主机；
* 结果 URL 必须是 HTTPS、无凭据、精确官方主机；官方 ``.com`` 主机按原路径/查询
  重写为 ``.ai``；未知主机 fail closed；
* 任务状态持久化到 MySQL，按稳定消息幂等键唯一约束；任务同时绑定
  ``chat_scope``（私聊 key 的 SHA-256），状态查询按客户端 + 聊天范围 + 任务号过滤；
  重复请求不再次创建付费任务；
* 提示词只在创建请求的内存中使用，不写入数据库、不写日志；
* 不下载结果 URL，因此不会把 Bearer 或任何集成凭据发送到结果主机。
"""
from __future__ import annotations

import json
import hashlib
import logging
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError

from config import Config
from extensions import db
from models import IntegrationImageTask
from services.integration_auth import IntegrationPrincipal
from services.integration_service import IntegrationError

logger = logging.getLogger(__name__)

API_BASE = "https://api.aicodewith.ai"
CREATE_PATH = "/v1/images/generations"
TASK_PATH = "/v1/tasks/"
MODEL = "gpt-image-2"
SIZE = "1:1"
RESOLUTION = "1K"
IMAGE_COUNT = 1
QUALITY = "medium"
OFFICIAL_RESULT_HOST = "api.aicodewith.ai"
LEGACY_RESULT_HOST = "api.aicodewith.com"
IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{16,128}$")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
CHAT_SCOPE_RE = re.compile(r"^[0-9a-f]{64}$")
PRIVATE_RECIPIENT_RE = re.compile(r"^wechat:private:[1-9][0-9]{0,15}$")
ACCOUNT_ID_RE = re.compile(r"^[0-9a-f]{64}$")
CONTROL_RE = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒绝所有 3xx；绝不让 Authorization 跟随重定向。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        logger.warning("ai_codewith_image refused upstream redirect status=%s", code)
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _open_upstream(request, timeout: float):
    """唯一网络出口；测试会替换此函数，不发起真实请求。"""
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)


class _UpstreamError(Exception):
    """脱敏的上游失败；不携带响应正文、提示词或结果 URL。"""

    def __init__(self, code: str, status: int = 0, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.status = status
        self.uncertain = uncertain


def _safe_code(value: object) -> str:
    text = str(value or "unknown")[:80]
    return "".join(ch if (ch.isalnum() or ch in "._-") else "?" for ch in text) \
        or "unknown"


def validate_result_url(raw: str) -> str:
    """校验并规范化官方结果 URL。

    只接受精确官方主机 ``api.aicodewith.ai``；同名 ``.com`` 主机按原 path/query
    重写为 ``.ai``。HTTP、用户信息、非 443 端口、未知主机、空路径一律拒绝。
    """
    text = str(raw or "").strip()
    if not text or len(text) > Config.AICODEWITH_MAX_URL_CHARS:
        raise ValueError("result_url_invalid")
    if CONTROL_RE.search(text):
        raise ValueError("result_url_invalid")
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise ValueError("result_url_invalid") from exc
    if parts.scheme.lower() != "https":
        raise ValueError("result_url_invalid")
    if parts.username is not None or parts.password is not None:
        raise ValueError("result_url_invalid")
    if port is not None and port != 443:
        raise ValueError("result_url_invalid")
    host = (parts.hostname or "").lower()
    if host == LEGACY_RESULT_HOST:
        host = OFFICIAL_RESULT_HOST
    if host != OFFICIAL_RESULT_HOST:
        raise ValueError("result_url_host_not_allowed")
    if not parts.path or not parts.path.startswith("/"):
        raise ValueError("result_url_invalid")
    # 只保留官方 HTTPS origin + path + query；丢弃 fragment 和显式 443 端口。
    return urllib.parse.urlunsplit(("https", host, parts.path, parts.query, ""))


def _read_bounded(response, deadline: float) -> bytes:
    limit = int(Config.AICODEWITH_MAX_RESPONSE_BYTES)
    chunks: list[bytes] = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise _UpstreamError("timeout", uncertain=True)
        chunk = response.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise _UpstreamError("response_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


def _request_json(request: urllib.request.Request, deadline: float) -> dict:
    timeout = max(0.1, min(
        float(Config.AICODEWITH_TIMEOUT_SECONDS),
        max(0.1, deadline - time.monotonic()),
    ))
    try:
        with _open_upstream(request, timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                getcode = getattr(response, "getcode", None)
                status = getcode() if callable(getcode) else 200
            status = int(status)
            if status not in (200, 201):
                raise _UpstreamError(f"http_{status}", status=status)
            raw = _read_bounded(response, deadline)
    except _UpstreamError:
        raise
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        try:
            exc.close()
        except Exception:  # noqa: BLE001 关闭失败不影响脱敏错误
            pass
        raise _UpstreamError(f"http_{status}", status=status) from exc
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            raise _UpstreamError("timeout", uncertain=True) from exc
        raise _UpstreamError("network", uncertain=True) from exc
    except TimeoutError as exc:
        raise _UpstreamError("timeout", uncertain=True) from exc
    except OSError as exc:
        raise _UpstreamError("network", uncertain=True) from exc
    except Exception as exc:  # noqa: BLE001 上游异常类型不稳定
        raise _UpstreamError("invalid_response", uncertain=True) from exc
    if not raw:
        raise _UpstreamError("invalid_response", uncertain=True)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _UpstreamError("invalid_response", uncertain=True) from exc
    if not isinstance(payload, dict):
        raise _UpstreamError("invalid_response", uncertain=True)
    return payload


def _authorization_header() -> dict:
    return {
        "Authorization": f"Bearer {Config.AICODEWITH_API_KEY}",
        "Accept": "application/json",
        "User-Agent": "EnterpriseQABase-AICodeWith-Image/1.0",
    }


def _create_request(prompt: str, image_urls: list[str] | None = None) -> urllib.request.Request:
    body = {
        "model": MODEL,
        "prompt": prompt,
        "size": SIZE,
        "resolution": RESOLUTION,
        "n": IMAGE_COUNT,
        "quality": QUALITY,
    }
    if image_urls:
        body["image_urls"] = list(image_urls)
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {**_authorization_header(), "Content-Type": "application/json"}
    return urllib.request.Request(
        f"{API_BASE}{CREATE_PATH}", data=encoded, headers=headers, method="POST")


def _task_request(task_id: str) -> urllib.request.Request:
    encoded = urllib.parse.quote(task_id, safe="")
    return urllib.request.Request(
        f"{API_BASE}{TASK_PATH}{encoded}",
        headers=_authorization_header(), method="GET")


def _extract_result_url(data: dict) -> str:
    rows = data.get("result_data")
    if not isinstance(rows, list):
        raise ValueError("result_data_missing")
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("url"), str):
            return validate_result_url(row["url"])
    raise ValueError("result_data_missing")


def _poll_error_code(exc: _UpstreamError) -> str:
    if exc.status:
        return f"upstream_http_{exc.status}"
    return f"upstream_{_safe_code(exc.code)}"


class ImageGenerationService:
    """最小生图任务服务；所有方法只处理合成/持久化，不读取聊天原文。"""

    @staticmethod
    def _now() -> datetime:
        return datetime.now()

    @classmethod
    def _validate_prompt(cls, prompt: object) -> str:
        if not isinstance(prompt, str):
            raise IntegrationError("prompt 必须是字符串", "invalid_request")
        value = prompt.strip()
        if not value:
            raise IntegrationError("prompt 不能为空", "invalid_request")
        if len(value) > int(Config.AICODEWITH_MAX_PROMPT_CHARS):
            raise IntegrationError(
                f"prompt 不能超过 {Config.AICODEWITH_MAX_PROMPT_CHARS} 字",
                "invalid_request")
        if CONTROL_RE.search(value):
            raise IntegrationError("prompt 包含非法控制字符", "invalid_request")
        return value

    @staticmethod
    def _validate_key(key: object) -> str:
        if not isinstance(key, str):
            raise IntegrationError("idempotency_key 必须是字符串", "invalid_request")
        value = key.strip()
        if not IDEMPOTENCY_RE.fullmatch(value):
            raise IntegrationError(
                "idempotency_key 必须是 16–128 位字母/数字/._:-",
                "invalid_request")
        return value

    @staticmethod
    def _validate_chat_scope(chat_scope: object) -> str:
        if not isinstance(chat_scope, str):
            raise IntegrationError("chat_scope 必须是字符串", "invalid_request")
        value = chat_scope.strip().lower()
        if not CHAT_SCOPE_RE.fullmatch(value):
            raise IntegrationError(
                "chat_scope 必须是 64 位十六进制 SHA-256", "invalid_request")
        return value

    @classmethod
    def _validate_delivery_target(cls, recipient_key: object,
                                  account_id: object,
                                  chat_scope: str) -> tuple[str, str, str, str]:
        """Validate the optional automatic-delivery snapshot.

        Both fields are optional for backward compatibility: an old caller gets
        a manual-only task and the worker will mark it skipped.  If either is
        present both are required, the chat must be private, and the opaque
        chat scope must be exactly SHA-256(recipient_key).
        """
        recipient = str(recipient_key or "").strip()
        account = str(account_id or "").strip().lower()
        if not recipient and not account:
            return "", "", "skipped", "missing_recipient"
        if not recipient or not account:
            raise IntegrationError(
                "recipient_key 和 account_id 必须同时提供", "invalid_request")
        if not PRIVATE_RECIPIENT_RE.fullmatch(recipient):
            raise IntegrationError(
                "自动投递只支持 wechat:private:<id>", "invalid_request")
        if not ACCOUNT_ID_RE.fullmatch(account):
            raise IntegrationError(
                "account_id 必须是 64 位十六进制账户存储哈希",
                "invalid_request")
        expected = hashlib.sha256(recipient.encode("utf-8")).hexdigest()
        if expected != chat_scope:
            raise IntegrationError(
                "recipient_key 与 chat_scope 不匹配", "invalid_request")
        return recipient, account, "pending", ""

    @staticmethod
    def _validate_reference_id(value: object) -> int:
        if isinstance(value, bool):
            raise IntegrationError("参考图任务编号非法", "invalid_reference")
        if isinstance(value, int):
            number = value
        elif isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,9}",
                                                    value.strip()):
            number = int(value.strip())
        else:
            raise IntegrationError("参考图任务编号非法", "invalid_reference")
        if number < 1 or number > 2147483647:
            raise IntegrationError("参考图任务编号非法", "invalid_reference")
        return number

    @classmethod
    def _reference_url(cls, principal: IntegrationPrincipal,
                      reference_task_id: int, chat_scope: str,
                      recipient: str, account: str) -> str:
        """Resolve an existing generated image for the same credential/chat/account.

        The lookup combines every ownership boundary so another client, another
        private chat or another account gets the same opaque unavailable code and
        cannot use this route to probe task ownership.  The returned URL is
        re-validated; no download or upload occurs here.
        """
        if not recipient or not account:
            raise IntegrationError(
                "图生图需要当前已授权私聊和账号",
                "reference_target_required")
        reference = IntegrationImageTask.query.filter_by(
            id=reference_task_id,
            client_name=principal.name,
            chat_scope=chat_scope,
            recipient_key=recipient,
            account_id=account,
            status=IntegrationImageTask.STATUS_COMPLETED,
        ).first()
        if reference is None or not reference.result_url:
            raise IntegrationError("参考图不可用", "reference_unavailable")
        try:
            return validate_result_url(reference.result_url)
        except ValueError as exc:
            raise IntegrationError(
                "参考图不可用", "reference_unavailable") from exc

    @classmethod
    def _view(cls, task: IntegrationImageTask) -> dict:
        status = task.status
        if status == IntegrationImageTask.STATUS_SUBMITTING:
            status = IntegrationImageTask.STATUS_QUEUED
        data = {"task_id": task.id, "status": status}
        if status == IntegrationImageTask.STATUS_COMPLETED:
            data["result_url"] = task.result_url
        if status in (IntegrationImageTask.STATUS_FAILED,
                      IntegrationImageTask.STATUS_UNCERTAIN):
            data["error_code"] = task.error_code or status
        if status in (IntegrationImageTask.STATUS_QUEUED,
                      IntegrationImageTask.STATUS_PROCESSING):
            data["retry_after_ms"] = cls._retry_after_ms(task)
        data["auto_delivery"] = bool(task.recipient_key)
        if task.delivery_state:
            data["delivery_state"] = task.delivery_state
        if task.delivery_error:
            data["delivery_error"] = task.delivery_error
        if task.image_state:
            data["image_state"] = task.image_state
        if task.image_error:
            data["image_error"] = task.image_error
        return data

    @staticmethod
    def _retry_after_ms(task: IntegrationImageTask) -> int:
        interval = max(0.0, float(Config.AICODEWITH_POLL_INTERVAL_SECONDS))
        if interval <= 0 or task.last_poll_at is None:
            return 0
        elapsed = (datetime.now() - task.last_poll_at).total_seconds()
        return max(0, int(math.ceil((interval - elapsed) * 1000)))

    @classmethod
    def _finish(cls, task: IntegrationImageTask, status: str,
                error_code: str = "", result_url: str = "") -> None:
        task.status = status
        task.error_code = error_code
        task.result_url = result_url
        task.finished_at = cls._now()
        db.session.commit()

    @classmethod
    def _expire_if_needed(cls, task: IntegrationImageTask) -> None:
        """在读取状态前收敛超期/无法安全续投的任务。"""
        if task.is_terminal():
            return
        now = cls._now()
        if task.status == IntegrationImageTask.STATUS_SUBMITTING:
            age = (now - (task.created_at or now)).total_seconds()
            if age <= int(Config.AICODEWITH_SUBMIT_GRACE_SECONDS):
                return
            # 可能已经提交但响应丢失；不自动重发，避免重复扣费。
            cls._finish(task, IntegrationImageTask.STATUS_UNCERTAIN,
                        "submit_uncertain")
            return
        if task.deadline_at and now >= task.deadline_at:
            cls._finish(task, IntegrationImageTask.STATUS_FAILED, "timeout")
            return
        if not task.upstream_task_id:
            cls._finish(task, IntegrationImageTask.STATUS_UNCERTAIN,
                        "submit_uncertain")

    @classmethod
    def _should_poll(cls, task: IntegrationImageTask) -> bool:
        if task.poll_count >= int(Config.AICODEWITH_MAX_POLLS):
            return False
        interval = max(0.0, float(Config.AICODEWITH_POLL_INTERVAL_SECONDS))
        if interval <= 0 or task.last_poll_at is None:
            return True
        return (datetime.now() - task.last_poll_at).total_seconds() >= interval

    @classmethod
    def create(cls, principal: IntegrationPrincipal, prompt: object,
               idempotency_key: object, chat_scope: object,
               recipient_key: object = None,
               account_id: object = None,
               reference_task_id: object = None) -> dict:
        if not Config.AICODEWITH_API_KEY:
            raise IntegrationError("生图服务未配置", "image_not_configured", 503)
        value = cls._validate_prompt(prompt)
        key = cls._validate_key(idempotency_key)
        scope = cls._validate_chat_scope(chat_scope)
        recipient, account, delivery_state, delivery_error = (
            cls._validate_delivery_target(recipient_key, account_id, scope))

        reference_url = None
        if reference_task_id is not None:
            if delivery_state != "pending" or not recipient or not account:
                raise IntegrationError(
                    "图生图需要当前已授权私聊和账号",
                    "reference_target_required")
            reference_id = cls._validate_reference_id(reference_task_id)
            reference_url = cls._reference_url(
                principal, reference_id, scope, recipient, account)

        existing = IntegrationImageTask.query.filter_by(
            client_name=principal.name, idempotency_key=key).first()
        if existing is not None:
            if existing.chat_scope != scope:
                # Same client/key but another chat scope: never leak/attach.
                raise IntegrationError(
                    "生图任务与当前聊天不匹配", "image_conflict", 409)
            if recipient and existing.recipient_key and (
                    existing.recipient_key != recipient
                    or (account and existing.account_id
                        and existing.account_id != account)):
                raise IntegrationError(
                    "生图任务与当前聊天不匹配", "image_conflict", 409)
            cls._expire_if_needed(existing)
            return cls._view(existing)

        task = IntegrationImageTask(
            client_name=principal.name,
            idempotency_key=key,
            chat_scope=scope,
            recipient_key=recipient,
            account_id=account,
            delivery_state=delivery_state,
            delivery_error=delivery_error,
            image_state="pending" if delivery_state == "pending" else "disabled",
            image_error="" if delivery_state == "pending" else delivery_error,
            status=IntegrationImageTask.STATUS_SUBMITTING,
            next_poll_at=cls._now(),
            deadline_at=cls._now() + timedelta(
                seconds=float(Config.AICODEWITH_TASK_TIMEOUT_SECONDS)),
        )
        db.session.add(task)
        try:
            db.session.commit()
        except IntegrityError:
            # 并发的相同稳定消息：只允许一个创建者调用上游。
            db.session.rollback()
            existing = IntegrationImageTask.query.filter_by(
                client_name=principal.name, idempotency_key=key).first()
            if existing is None:
                raise IntegrationError(
                    "生图任务创建冲突，请稍后重试", "image_conflict", 409)
            if existing.chat_scope != scope:
                raise IntegrationError(
                    "生图任务与当前聊天不匹配", "image_conflict", 409)
            cls._expire_if_needed(existing)
            return cls._view(existing)

        deadline = time.monotonic() + float(Config.AICODEWITH_TIMEOUT_SECONDS)
        try:
            payload = _request_json(_create_request(
                value, [reference_url] if reference_url else None), deadline)
        except _UpstreamError as exc:
            if exc.status in (400, 401, 402, 403, 404, 413, 422, 429, 503):
                cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                            _poll_error_code(exc))
            else:
                # 网络错误/超时/畸形响应：上游可能已经创建任务，不能安全重发。
                cls._finish(task, IntegrationImageTask.STATUS_UNCERTAIN,
                            _poll_error_code(exc))
            return cls._view(task)

        upstream_id = payload.get("id")
        if not isinstance(upstream_id, str) or not TASK_ID_RE.fullmatch(
                upstream_id.strip()):
            cls._finish(task, IntegrationImageTask.STATUS_UNCERTAIN,
                        "upstream_invalid_task_id")
            return cls._view(task)
        task.upstream_task_id = upstream_id.strip()

        upstream_status = str(payload.get("status") or "").lower()
        if upstream_status == "completed":
            try:
                url = _extract_result_url(payload)
            except ValueError:
                cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                            "invalid_result_url")
                return cls._view(task)
            cls._finish(task, IntegrationImageTask.STATUS_COMPLETED,
                        result_url=url)
            return cls._view(task)
        if upstream_status in ("failed", "cancelled"):
            cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                        "upstream_failed")
            return cls._view(task)

        task.status = IntegrationImageTask.STATUS_QUEUED
        db.session.commit()
        return cls._view(task)

    @classmethod
    def advance(cls, task: IntegrationImageTask) -> None:
        """Background-worker step: expire, poll within budget, then persist the
        next poll time.  The same ``poll_count``/deadline budget as the manual
        status endpoint is reused; this method never sends a message."""
        cls._expire_if_needed(task)
        if task.is_terminal():
            return
        if task.status in (IntegrationImageTask.STATUS_QUEUED,
                           IntegrationImageTask.STATUS_PROCESSING):
            if task.poll_count >= int(Config.AICODEWITH_MAX_POLLS):
                cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                            "poll_limit")
            elif cls._should_poll(task):
                cls._poll(task)
        if not task.is_terminal():
            task.next_poll_at = cls._now() + timedelta(
                seconds=max(1.0, float(Config.IMAGE_TASK_POLL_SECONDS)))
            db.session.commit()

    @classmethod
    def status(cls, principal: IntegrationPrincipal, task_id: int,
               chat_scope: object) -> dict:
        if not isinstance(task_id, int) or task_id < 1:
            raise IntegrationError("task_id 必须是正整数", "invalid_request")
        scope = cls._validate_chat_scope(chat_scope)
        task = IntegrationImageTask.query.filter_by(
            id=task_id, client_name=principal.name, chat_scope=scope).first()
        if task is None:
            # 不区分“不存在”“其他客户端”和“其他聊天”：避免泄露任务归属。
            raise IntegrationError("生图任务不存在", "not_found", 404)
        cls._expire_if_needed(task)
        if task.is_terminal():
            return cls._view(task)
        if task.status in (IntegrationImageTask.STATUS_QUEUED,
                           IntegrationImageTask.STATUS_PROCESSING):
            if task.poll_count >= int(Config.AICODEWITH_MAX_POLLS):
                # A row restored after the poll budget was exhausted must not
                # remain "processing" forever.
                cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                            "poll_limit")
            elif cls._should_poll(task):
                cls._poll(task)
        return cls._view(task)

    @classmethod
    def _poll(cls, task: IntegrationImageTask) -> None:
        now = cls._now()
        remaining = max(0.0, (task.deadline_at - now).total_seconds())
        deadline = time.monotonic() + min(
            float(Config.AICODEWITH_TIMEOUT_SECONDS), max(0.0, remaining))
        task.poll_count = int(task.poll_count or 0) + 1
        task.last_poll_at = now
        # 先持久化轮询计数：进程崩溃也不会无限轮询同一个任务。
        db.session.commit()

        try:
            payload = _request_json(_task_request(task.upstream_task_id), deadline)
        except _UpstreamError as exc:
            if exc.status == 404:
                cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                            "upstream_task_not_found")
                return
            if exc.status in (401, 402, 403):
                cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                            "upstream_auth")
                return
            if task.poll_count >= int(Config.AICODEWITH_MAX_POLLS):
                cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                            "poll_limit")
                return
            task.status = IntegrationImageTask.STATUS_PROCESSING
            db.session.commit()
            return

        upstream_status = str(payload.get("status") or "").lower()
        if upstream_status == "completed":
            try:
                url = _extract_result_url(payload)
            except ValueError:
                cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                            "invalid_result_url")
                return
            cls._finish(task, IntegrationImageTask.STATUS_COMPLETED,
                        result_url=url)
            return
        if upstream_status in ("failed", "cancelled"):
            cls._finish(task, IntegrationImageTask.STATUS_FAILED,
                        "upstream_failed")
            return
        if task.poll_count >= int(Config.AICODEWITH_MAX_POLLS):
            cls._finish(task, IntegrationImageTask.STATUS_FAILED, "poll_limit")
            return
        task.status = IntegrationImageTask.STATUS_PROCESSING
        db.session.commit()
