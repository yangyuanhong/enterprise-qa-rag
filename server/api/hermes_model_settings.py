"""Admin-only Hermes (WeChat) model settings API.

The home, profile, endpoint and allowlist live in the service; this module only
validates the small request bodies and translates service errors into the
Web API's ``{code, msg, data}`` envelope.  Request bodies never carry a path,
endpoint, provider or credential.
"""
from flask import Blueprint, request

from services.hermes_model_service import HermesModelError, HermesModelService
from utils.decorators import admin_required
from utils.response import error, success

hermes_model_settings_bp = Blueprint("hermes_model_settings", __name__)


@hermes_model_settings_bp.errorhandler(HermesModelError)
def handle_hermes_model_error(exc: HermesModelError):
    """Return only the service's safe message and status."""
    return error(str(exc), code=exc.http_status, http_status=exc.http_status)


def _body(allowed: set[str]) -> dict:
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise HermesModelError("请求体必须是 JSON 对象")
    extra = set(body) - allowed
    if extra:
        raise HermesModelError("请求包含不支持的字段")
    return body


@hermes_model_settings_bp.get("")
@admin_required
def read():
    """Read the saved model and the actual gateway state; no network call."""
    return success(HermesModelService().status())


@hermes_model_settings_bp.put("")
@admin_required
def save():
    """Save an allowed model to the isolated profile; never reloads."""
    body = _body({"model"})
    return success(
        HermesModelService().save_model(body.get("model")),
        "已保存；网关尚未重载",
    )


@hermes_model_settings_bp.post("/test")
@admin_required
def test():
    """Run a synthetic DeepSeek probe only when the administrator asks."""
    body = _body({"model"})
    return success(
        HermesModelService().test_connection(body.get("model")),
        "连接测试通过",
    )


@hermes_model_settings_bp.post("/reload")
@admin_required
def reload_gateway():
    """Explicitly restart the gateway and report its actual connection."""
    _body(set())
    return success(
        HermesModelService().reload_gateway(),
        "已执行网关重载",
    )
