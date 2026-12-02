"""Admin-only model switching for the isolated Hermes WeChat profile.

The Web console may switch the model used by the isolated ``wechat-online``
Hermes profile between the two supported DeepSeek ids.  The server owns every
safety-relevant input:

* the Hermes home and the profile name are fixed here, never accepted from a
  request;
* only ``deepseek-flash`` and ``deepseek-v4-pro`` are accepted;
* a connectivity probe is synthetic (no KB content), is only run when the
  administrator asks for it, and only targets the configured official
  ``api.deepseek.com`` endpoint;
* saving performs one atomic YAML edit and never reloads the gateway;
* reloading is a separate explicit action with fixed argv/timeouts.

No method returns or logs an API key, a raw gateway output, a prompt, or a
response body.  The connectivity probe's reply is discarded; only status and
latency are reported.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import yaml

logger = logging.getLogger(__name__)

PROFILE_NAME = "wechat-online"
ALLOWED_MODELS = ("deepseek-flash", "deepseek-v4-pro")
PREFERRED_MODEL = "deepseek-v4-pro"
TRUSTED_HOST = "api.deepseek.com"
TRUSTED_ENDPOINT = "https://api.deepseek.com/v1"
DEFAULT_HERMES_HOME = Path(__file__).resolve().parents[2] / "runtime" / "hermes"

CONNECT_TIMEOUT_SECONDS = 20.0
RELOAD_COMMAND_TIMEOUT_SECONDS = 60.0
RELOAD_CONNECT_TIMEOUT_SECONDS = 60.0
RELOAD_ARGS = ("gateway", "restart", "--detach", "--yes")

_WRITE_LOCK = threading.Lock()
_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_TOP_KEY_RE = re.compile(r"(?m)^[^\s#]")


class HermesModelError(RuntimeError):
    """A safe, actionable error that never contains a secret or raw output."""

    def __init__(self, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.http_status = http_status


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_home() -> Path:
    """The fixed deployment home; ``HERMES_HOME`` only overrides it server-side."""
    override = os.getenv("HERMES_HOME", "").strip()
    return Path(override).expanduser() if override else DEFAULT_HERMES_HOME


def _read_env(path: Path) -> dict[str, str]:
    """Read a Hermes ``.env`` as a name -> value map without logging values."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if value[:1] in {"'", '"'}:
            closing = value.find(value[0], 1)
            value = value[1:closing] if closing != -1 else value[1:]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            values[name] = value
    return values


def _resolve_ref(value: Any, env: dict[str, str]) -> str:
    """Resolve the one ``${NAME}`` form Hermes config uses; no recursion."""
    text = str(value or "").strip()
    match = _ENV_REF_RE.match(text)
    if match is None:
        return text
    name = match.group(1)
    return env.get(name) or os.environ.get(name) or ""


def _normalize_model(value: Any) -> str:
    if not isinstance(value, str):
        raise HermesModelError("请选择要使用的 DeepSeek 模型")
    model = value.strip()
    if model not in ALLOWED_MODELS:
        raise HermesModelError(
            "只允许 deepseek-flash 或 deepseek-v4-pro")
    return model


def _model_block(config: dict) -> dict:
    model = config.get("model")
    if not isinstance(model, dict):
        raise HermesModelError("微信在线 profile 的 model 配置无效", 503)
    return model


def _saved_model_key(config: dict) -> str:
    """Return the one key that stores the effective model."""
    model = _model_block(config)
    has_default = "default" in model
    has_model = "model" in model
    if has_default and has_model:
        default_value = str(model.get("default") or "").strip()
        model_value = str(model.get("model") or "").strip()
        if default_value and model_value and default_value != model_value:
            raise HermesModelError(
                "微信在线 profile 同时设置了 model.default 和 model.model 且值不同；"
                "为避免误改，请先人工确认", 409)
        return "default" if default_value else "model"
    if has_default:
        return "default"
    if has_model:
        return "model"
    return "default"


def _saved_model(config: dict) -> tuple[str, str]:
    key = _saved_model_key(config)
    value = str(_model_block(config).get(key) or "").strip()
    return key, value


def _provider(config: dict) -> str:
    return str(_model_block(config).get("provider") or "").strip()


def _named_provider(config: dict) -> dict:
    providers = config.get("providers")
    if not isinstance(providers, dict):
        return {}
    entry = providers.get("deepseek")
    return entry if isinstance(entry, dict) else {}


def _endpoint_info(config: dict, env: dict) -> tuple[str, bool, str]:
    """Return ``(safe_display_base, trusted, error)`` for the configured endpoint."""
    model = _model_block(config)
    named = _named_provider(config)
    candidates = (
        model.get("base_url"), named.get("base_url"), env.get("DEEPSEEK_BASE_URL"),
    )
    raw = ""
    unresolved = False
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        resolved = _resolve_ref(candidate, env)
        if not resolved:
            unresolved = True
            break
        raw = resolved
        break
    if unresolved:
        return "", False, "配置的 DeepSeek 地址引用了未设置的环境变量"
    if not raw:
        return TRUSTED_ENDPOINT, True, ""

    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return "", False, "配置的 DeepSeek 地址无效"

    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    trusted = (
        parsed.scheme == "https"
        and host == TRUSTED_HOST
        and port in (None, 443)
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
        and path in ("", "/v1")
    )
    if trusted:
        return TRUSTED_ENDPOINT, True, ""

    # Never echo a userinfo/path/query/fragment value back; any of them could
    # carry a token.  The administrator can inspect the profile on the server.
    safe_netloc = host
    if port is not None:
        safe_netloc = f"{host}:{port}"
    safe = urlunsplit((parsed.scheme, safe_netloc, "", "", ""))
    return safe, False, "只允许受信任的 DeepSeek 官方端点 https://api.deepseek.com/v1"


def _api_key(config: dict, env: dict) -> str:
    named = _named_provider(config)
    model = _model_block(config)
    for candidate in (
        env.get("DEEPSEEK_API_KEY"), model.get("api_key"), named.get("api_key"),
    ):
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        resolved = _resolve_ref(candidate, env)
        if resolved:
            return resolved
    return ""


def _same_home(left: Any, right: Path) -> bool:
    try:
        if os.path.samefile(str(left), str(right)):
            return True
    except OSError:
        pass
    try:
        return os.path.normcase(str(Path(str(left)).expanduser().resolve())) == \
            os.path.normcase(str(right.expanduser().resolve()))
    except (OSError, ValueError):
        return False


def _pid_alive(pid: Any) -> bool | None:
    """True/False for a known live/dead process, None when it cannot be read."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        import psutil  # optional; available in the deployment environment
    except Exception:  # noqa: BLE001 - liveness is best effort
        return None
    try:
        process = psutil.Process(pid)
        if not process.is_running():
            return False
        return process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except Exception:  # noqa: BLE001 - AccessDenied and similar are unknown
        return None


def _started_after(start_time: Any, config_mtime: float) -> bool:
    """Whether a gateway start fingerprint is clearly after the config write.

    Windows/Hermes records psutil's ``create_time() * 100`` (epoch
    centiseconds); accept epoch seconds/milliseconds too.  Linux /proc ticks are
    not epoch-based, so they deliberately answer False (unknown).
    """
    try:
        start = float(start_time)
    except (TypeError, ValueError):
        return False
    if start >= 1e12:
        seconds = start / 1000.0
    elif start >= 1e11:
        seconds = start / 100.0
    elif start >= 1e9:
        seconds = start
    else:
        return False
    return seconds + 1.0 >= config_mtime


def _drop_path(value: Any, path: tuple[str, ...]) -> Any:
    """Deep-copy ``value`` without ``path``; prune containers left empty."""
    clone = copy.deepcopy(value)

    def drop(node: Any, keys: tuple[str, ...]) -> None:
        if not keys or not isinstance(node, dict) or keys[0] not in node:
            return
        if len(keys) == 1:
            node.pop(keys[0], None)
            return
        child = node.get(keys[0])
        drop(child, keys[1:])
        if isinstance(child, dict) and not child:
            node.pop(keys[0], None)

    drop(clone, path)
    return clone


def _validate_patch(old: dict, new: dict, path: tuple[str, ...]) -> None:
    """Refuse a write that changed anything except the intended leaf."""
    if _drop_path(old, path) != _drop_path(new, path):
        raise HermesModelError(
            "拒绝写入：配置校验发现目标字段以外的内容发生变化", 409)


def _section_bounds(text: str, name: str) -> tuple[int, int] | None:
    pattern = re.compile(
        rf"(?m)^{re.escape(name)}[ \t]*:[ \t]*(?:#[^\r\n]*)?(?P<eol>\r?\n)")
    match = pattern.search(text)
    if match is None:
        return None
    start = match.end()
    following = _TOP_KEY_RE.search(text, start)
    return start, following.start() if following else len(text)


def _block_end(text: str, start: int, end: int, header_indent: int) -> int:
    for line in re.finditer(r"(?m)^(?P<indent>[ \t]*)(?P<content>[^#\s][^\r\n]*)", text[start:end]):
        indent = len(line.group("indent").replace("\t", "  "))
        if indent <= header_indent:
            return start + line.start()
    return end


def _child_section(text: str, start: int, end: int, name: str) -> tuple[int, int, str] | None:
    pattern = re.compile(
        rf"(?m)^(?P<indent>[ \t]+){re.escape(name)}:[ \t]*(?:#[^\r\n]*)?\r?\n")
    match = pattern.search(text, start, end)
    if match is None:
        return None
    indent = match.group("indent")
    header_end = match.end()
    return header_end, _block_end(text, header_end, end, len(indent.replace("\t", "  "))), indent


def _replace_scalar_line(text: str, start: int, end: int, key: str,
                         value: str) -> str:
    pattern = re.compile(
        rf"(?m)^(?P<indent>[ \t]+){re.escape(key)}:"
        r"(?P<space>[ \t]*)(?P<value>[^\r\n#]*?)(?P<tail>[ \t]*(?:#[^\r\n]*)?)(?P<eol>\r?\n|\Z)")
    match = pattern.search(text, start, end)
    if match is None:
        return ""
    old_value = match.group("value").strip()
    rendered = f"'{value}'" if old_value[:1] == old_value[-1:] and old_value[:1] in {"'", '"'} \
        else value
    tail = match.group("tail")
    replacement = f"{match.group('indent')}{key}: {rendered}{tail}{match.group('eol')}"
    return text[:match.start()] + replacement + text[match.end():]


def _first_child_indent(text: str, start: int, end: int, fallback: str) -> str:
    match = re.search(r"(?m)^(?P<indent>[ \t]+)[^#\s]", text[start:end])
    return match.group("indent") if match else fallback


def _insert_line(text: str, position: int, line: str) -> str:
    newline = "\r\n" if "\r\n" in text else "\n"
    line = line.replace("\n", newline)
    if position > 0 and text[position - 1] not in "\r\n":
        line = newline + line
    return text[:position] + line + text[position:]


def _set_model_text(text: str, model: str) -> str:
    bounds = _section_bounds(text, "model")
    if bounds is None:
        raise HermesModelError("微信在线 profile 缺少 model 配置节", 503)
    start, end = bounds
    inserted = _replace_scalar_line(text, start, end, "default", model)
    if inserted:
        return inserted
    inserted = _replace_scalar_line(text, start, end, "model", model)
    if inserted:
        return inserted
    indent = _first_child_indent(text, start, end, "  ")
    return _insert_line(text, start, f"{indent}default: {model}\n")


def _set_notifications_text(text: str) -> tuple[str, bool]:
    platforms = _section_bounds(text, "platforms")
    if platforms is None:
        newline = "\r\n" if "\r\n" in text else "\n"
        if not text.endswith("\n"):
            text += newline
        block = "platforms:\n  weixin:\n    gateway_restart_notification: false\n"
        return text + block.replace("\n", newline), True
    p_start, p_end = platforms
    weixin = _child_section(text, p_start, p_end, "weixin")
    if weixin is None:
        position = p_end
        return _insert_line(
            text, position,
            "  weixin:\n    gateway_restart_notification: false\n"), True
    w_start, w_end, w_indent = weixin
    updated = _replace_scalar_line(
        text, w_start, w_end, "gateway_restart_notification", "false")
    if updated:
        return updated, True
    child_indent = _first_child_indent(
        text, w_start, w_end, w_indent + "  ")
    return _insert_line(
        text, w_start,
        f"{child_indent}gateway_restart_notification: false\n"), True


class HermesModelService:
    """Status/save/test/reload operations for the fixed WeChat online profile."""

    def __init__(self, home: Path | str | None = None) -> None:
        self.home = Path(home).expanduser() if home is not None else _default_home()
        self.profile = PROFILE_NAME

    @property
    def profile_dir(self) -> Path:
        return self.home / "profiles" / self.profile

    @property
    def config_path(self) -> Path:
        return self.profile_dir / "config.yaml"

    @property
    def env_path(self) -> Path:
        return self.profile_dir / ".env"

    @property
    def gateway_state_path(self) -> Path:
        return self.home / "gateway_state.json"

    def _read_config(self) -> tuple[str, dict]:
        if not self.config_path.is_file():
            raise HermesModelError(
                "未找到微信在线 profile 配置，请先完成 Hermes 安装和 wechat-online profile 初始化",
                503)
        try:
            # Read bytes so a CRLF config keeps its line endings on write.
            text = self.config_path.read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeDecodeError):
            raise HermesModelError("无法读取微信在线 profile 配置", 503)
        try:
            config = yaml.safe_load(text)
        except yaml.YAMLError:
            raise HermesModelError("微信在线 profile 配置不是有效的 YAML", 503)
        if not isinstance(config, dict):
            raise HermesModelError("微信在线 profile 配置格式无效", 503)
        return text, config

    def _read_gateway_state(self) -> dict | None:
        if not self.gateway_state_path.is_file():
            return None
        try:
            state = json.loads(self.gateway_state_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) else None

    def _gateway_snapshot(self) -> tuple[dict, dict | None]:
        state = self._read_gateway_state()
        unknown = {
            "state": "unknown", "running": None, "connected": None,
            "weixin_state": "", "profile_served": False,
            "served_profiles": [], "updated_at": "", "reason": "state_missing",
        }
        if state is None:
            return unknown, None
        state_home = state.get("hermes_home")
        if state_home and not _same_home(state_home, self.home):
            unknown["reason"] = "home_mismatch"
            return unknown, state

        runtime_state = str(state.get("gateway_state") or "")
        alive = _pid_alive(state.get("pid"))
        running = True if runtime_state in {"running", "degraded"} and alive is not False \
            else False if alive is False or runtime_state in {"stopped", "startup_failed"} else None
        platforms = state.get("platforms")
        weixin = platforms.get("weixin") if isinstance(platforms, dict) else None
        weixin_state = str(weixin.get("state") or "") if isinstance(weixin, dict) else ""
        served_raw = state.get("served_profiles")
        served = [str(item) for item in served_raw if isinstance(item, str)] \
            if isinstance(served_raw, list) else []
        profile_served = self.profile in served
        connected = True if running is True and weixin_state == "connected" and profile_served \
            else False if running is True else None
        public = {
            "state": "running" if running is True else "stopped" if running is False else "unknown",
            "runtime_state": runtime_state,
            "running": running,
            "connected": connected,
            "weixin_state": weixin_state,
            "profile_served": profile_served,
            "served_profiles": served,
            "updated_at": str(state.get("updated_at") or "")[:64],
            "reason": "" if running is not None else "state_unreadable",
        }
        return public, state

    def _current_model(self, config: dict, state: dict | None, gateway: dict,
                       config_mtime: float) -> tuple[str | None, str]:
        saved = _saved_model(config)[1]
        if state is not None:
            explicit = state.get("current_model") or state.get("model_default")
            if not explicit and isinstance(state.get("model"), str):
                explicit = state.get("model")
            if not explicit:
                models = state.get("models")
                if isinstance(models, dict):
                    explicit = models.get(self.profile)
            if isinstance(explicit, str) and explicit.strip():
                return explicit.strip(), "verified"
        if gateway.get("running") is not True or not gateway.get("profile_served"):
            return None, "unknown"
        if _started_after((state or {}).get("start_time"), config_mtime):
            # The gateway started after the last config write, so it loaded that
            # model; this is the only verification available without a live call.
            return saved, "verified"
        return None, "unknown"

    def status(self) -> dict:
        """Read-only status; performs no network, CLI or write operation."""
        _, config = self._read_config()
        env = _read_env(self.env_path)
        key, saved = _saved_model(config)
        endpoint, trusted, endpoint_error = _endpoint_info(config, env)
        gateway, state = self._gateway_snapshot()
        try:
            mtime = self.config_path.stat().st_mtime
        except OSError:
            raise HermesModelError("无法读取微信在线 profile 配置时间", 503)
        current, current_status = self._current_model(
            config, state, gateway, mtime)
        return {
            "profile": self.profile,
            "provider": _provider(config),
            "models": list(ALLOWED_MODELS),
            "preferred_model": PREFERRED_MODEL,
            "saved_model": saved,
            "saved_model_key": key,
            "saved_model_supported": saved in ALLOWED_MODELS,
            "has_api_key": bool(_api_key(config, env)),
            "endpoint": endpoint,
            "endpoint_trusted": trusted,
            "endpoint_error": endpoint_error,
            "gateway": gateway,
            "current_model": current,
            "current_model_verified": current_status == "verified",
            "current_model_status": current_status,
            "config_saved_at": datetime.fromtimestamp(
                mtime, timezone.utc).isoformat(),
        }

    def _atomic_write(self, text: str) -> None:
        target = self.config_path
        try:
            mode = target.stat().st_mode
        except OSError:
            mode = None
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(text.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                try:
                    os.chmod(temp, mode)
                except OSError:
                    pass
            os.replace(temp, target)
            self._fsync_directory(target.parent)
        finally:
            temp.unlink(missing_ok=True)

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        try:
            directory = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory)
        except OSError:
            pass
        finally:
            os.close(directory)

    def save_model(self, model: Any) -> dict:
        """Atomically save one allowed model id; never reload the gateway."""
        chosen = _normalize_model(model)
        with _WRITE_LOCK:
            text, config = self._read_config()
            key, current = _saved_model(config)
            if current == chosen:
                result = self.status()
                result["changed"] = False
                return result
            updated_text = _set_model_text(text, chosen) \
                if key == "default" else self._replace_model_key(text, key, chosen)
            try:
                updated = yaml.safe_load(updated_text)
            except yaml.YAMLError:
                raise HermesModelError("保存失败：更新后的配置不是有效 YAML", 500)
            if not isinstance(updated, dict):
                raise HermesModelError("保存失败：更新后的配置格式无效", 500)
            _validate_patch(config, updated, ("model", key))
            if str(_model_block(updated).get(key) or "").strip() != chosen:
                raise HermesModelError("保存失败：模型字段未按预期更新", 500)
            self._atomic_write(updated_text)
        logger.info("Hermes wechat-online model saved model=%s", chosen)
        result = self.status()
        result["changed"] = True
        return result

    @staticmethod
    def _replace_model_key(text: str, key: str, chosen: str) -> str:
        bounds = _section_bounds(text, "model")
        if bounds is None:
            raise HermesModelError("微信在线 profile 缺少 model 配置节", 503)
        inserted = _replace_scalar_line(
            text, bounds[0], bounds[1], key, chosen)
        if not inserted:
            raise HermesModelError("保存失败：未找到模型字段", 500)
        return inserted

    def test_connection(self, model: Any | None = None) -> dict:
        """Synthetic, admin-triggered connectivity probe to official DeepSeek."""
        _, config = self._read_config()
        env = _read_env(self.env_path)
        chosen = _normalize_model(model if model is not None else _saved_model(config)[1])
        if _provider(config) != "deepseek":
            raise HermesModelError(
                "微信在线 profile 当前未使用 DeepSeek provider，已拒绝测试")
        endpoint, trusted, endpoint_error = _endpoint_info(config, env)
        if not trusted:
            raise HermesModelError(
                endpoint_error or "配置的 DeepSeek 地址不受信任，已拒绝测试")
        api_key = _api_key(config, env)
        if not api_key:
            raise HermesModelError(
                "微信在线 profile 未配置 DEEPSEEK_API_KEY，无法测试连接")

        started = time.monotonic()
        try:
            with httpx.Client(
                    timeout=httpx.Timeout(CONNECT_TIMEOUT_SECONDS),
                    follow_redirects=False, trust_env=False) as client:
                response = client.post(
                    f"{endpoint}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "User-Agent": "EnterpriseQABase-HermesModelSettings/1.0",
                    },
                    json={
                        "model": chosen,
                        "messages": [{"role": "user", "content": "Reply with OK."}],
                        "max_tokens": 8,
                        "temperature": 0,
                        "stream": False,
                    },
                )
        except httpx.TimeoutException:
            raise HermesModelError("连接 DeepSeek 超时，请检查网络后重试", 502)
        except httpx.HTTPError:
            raise HermesModelError("连接 DeepSeek 失败，请检查网络或代理设置", 502)

        if response.status_code in (401, 403):
            raise HermesModelError(
                "DeepSeek 拒绝了 API Key 或当前账号权限（HTTP 401/403）", 502)
        if 300 <= response.status_code < 400:
            raise HermesModelError("DeepSeek 返回重定向，已拒绝跟随", 502)
        if not 200 <= response.status_code < 300:
            raise HermesModelError(
                f"DeepSeek 返回 HTTP {response.status_code}", 502)
        try:
            body = response.json()
        except ValueError:
            raise HermesModelError("DeepSeek 返回了无法解析的响应", 502)
        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices:
            raise HermesModelError("DeepSeek 响应中没有可用的回答", 502)

        latency_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "Hermes model connectivity test model=%s endpoint=%s latency_ms=%s",
            chosen, TRUSTED_ENDPOINT, latency_ms)
        return {
            "ok": True, "model": chosen, "endpoint": TRUSTED_ENDPOINT,
            "latency_ms": latency_ms, "tested_at": _now_iso(),
        }

    def _hermes_executable(self) -> Path:
        for name in ("hermes.exe", "hermes"):
            candidate = self.home / "bin" / name
            if candidate.is_file():
                return candidate
        raise HermesModelError(
            "未找到 Hermes 可执行文件，无法重载网关", 503)

    def _ensure_notifications_suppressed(self) -> bool:
        text, config = self._read_config()
        platforms = config.get("platforms")
        weixin = platforms.get("weixin") if isinstance(platforms, dict) else None
        current = weixin.get("gateway_restart_notification") \
            if isinstance(weixin, dict) else None
        if current is False:
            return False
        updated_text, _ = _set_notifications_text(text)
        try:
            updated = yaml.safe_load(updated_text)
        except yaml.YAMLError:
            raise HermesModelError("无法关闭 Hermes 重启通知：配置校验失败", 500)
        if not isinstance(updated, dict):
            raise HermesModelError("无法关闭 Hermes 重启通知：配置格式无效", 500)
        actual = ((updated.get("platforms") or {}).get("weixin") or {}).get(
            "gateway_restart_notification")
        if actual is not False:
            raise HermesModelError("无法关闭 Hermes 重启通知", 500)
        _validate_patch(
            config, updated,
            ("platforms", "weixin", "gateway_restart_notification"))
        self._atomic_write(updated_text)
        return True

    def _run_reload(self) -> tuple[int | None, bool]:
        executable = self._hermes_executable()
        # No ``-p wechat-online``: the named profile is served by the default
        # multiplexer, and a per-profile restart would refuse or double-bind.
        command = [str(executable), *RELOAD_ARGS]
        environment = os.environ.copy()
        environment["HERMES_HOME"] = str(self.home)
        environment.pop("HERMES_PROFILE", None)
        options: dict[str, Any] = {
            "cwd": str(self.home),
            "env": environment,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "timeout": RELOAD_COMMAND_TIMEOUT_SECONDS,
            "check": False,
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            completed = subprocess.run(command, **options)
        except subprocess.TimeoutExpired:
            return None, True
        except OSError:
            raise HermesModelError("无法执行 Hermes 重载命令", 503)
        return completed.returncode, False

    def _wait_for_reload(self, previous_start: Any) -> tuple[dict, float]:
        started = time.monotonic()
        deadline = started + RELOAD_CONNECT_TIMEOUT_SECONDS
        while True:
            gateway, state = self._gateway_snapshot()
            current_start = (state or {}).get("start_time")
            changed = previous_start is None or current_start != previous_start
            if (gateway.get("running") is True and gateway.get("connected") is True
                    and gateway.get("profile_served") and changed):
                return gateway, time.monotonic() - started
            if time.monotonic() >= deadline:
                return gateway, time.monotonic() - started
            time.sleep(0.5)

    def reload_gateway(self) -> dict:
        """Explicitly restart the gateway with fixed argv, then read its state."""
        with _WRITE_LOCK:
            _, config = self._read_config()
            if _saved_model(config)[1] not in ALLOWED_MODELS:
                raise HermesModelError(
                    "已保存的模型不在允许列表内，请先保存 deepseek-flash 或 deepseek-v4-pro",
                    409)
            notifications_changed = self._ensure_notifications_suppressed()
            _, before_state = self._gateway_snapshot()
            previous_start = (before_state or {}).get("start_time")
            returncode, timed_out = self._run_reload()

        if timed_out or returncode != 0:
            # A failed/timed-out command may have left the old gateway running;
            # report that actual state instead of spending the full wait window.
            gateway, _ = self._gateway_snapshot()
            waited = 0.0
            restarted = False
        else:
            gateway, waited = self._wait_for_reload(previous_start)
            _, after_state = self._gateway_snapshot()
            restarted = previous_start is None or (
                (after_state or {}).get("start_time") != previous_start)
        ok = (
            returncode == 0 and not timed_out
            and gateway.get("running") is True
            and gateway.get("connected") is True
            and gateway.get("profile_served") is True
        )
        if timed_out:
            message = "重载命令超时；网关状态未知，请检查 Hermes 日志"
        elif returncode != 0:
            message = "重载命令返回失败；请检查 Hermes 日志"
        elif not ok:
            message = "网关未在限定时间内报告微信已连接；请检查 Hermes 日志"
        elif not restarted:
            message = "网关报告微信已连接，但未观察到新的网关进程；请检查 Hermes 日志"
        else:
            message = "网关已重载并报告微信已连接"
        logger.info(
            "Hermes gateway reload returncode=%s timed_out=%s connected=%s",
            returncode, timed_out, gateway.get("connected"))
        status = self.status()
        return {
            "reload": {
                "ok": ok,
                "returncode": returncode,
                "timed_out": timed_out,
                "restarted": restarted,
                "waited_seconds": round(waited, 1),
                "notifications_suppressed": True,
                "notifications_changed": notifications_changed,
                "message": message,
                "gateway": gateway,
            },
            **status,
        }
