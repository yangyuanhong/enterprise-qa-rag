from cryptography.fernet import InvalidToken
from flask import Blueprint, request
from langchain_core.tools import tool

from config import Config
from services.model_provider import load_settings, openai_chat, prepare_settings, save_settings
from utils.decorators import admin_required
from utils.response import error, success

model_settings_bp = Blueprint("model_settings", __name__)


def public_settings(settings: dict) -> dict:
    return {
        "provider": settings["provider"], "base_url": settings["base_url"],
        "model": settings["model"], "has_api_key": bool(settings["api_key"]),
        "local_model": Config.LLM_MODEL,
    }


@model_settings_bp.get("")
@admin_required
def read():
    try:
        return success(public_settings(load_settings()))
    except (InvalidToken, OSError, ValueError):
        return error("无法读取模型配置，请检查服务端的配置密钥或文件")


@model_settings_bp.put("")
@admin_required
def update():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return error("模型配置格式有误")
    try:
        settings = prepare_settings(body, load_settings())
        save_settings(settings)
        return success(public_settings(settings))
    except ValueError as exc:
        return error(str(exc))
    except (InvalidToken, OSError):
        return error("无法保存模型配置，请检查服务端的配置密钥或文件权限")


@tool
def connection_check() -> str:
    """Return the connection check acknowledgement."""
    return "ok"


@model_settings_bp.post("/test")
@admin_required
def test_connection():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("provider") != "openai":
        return error("请选择 OpenAI 兼容服务")
    try:
        settings = prepare_settings(body, load_settings())
    except ValueError as exc:
        return error(str(exc))
    except (InvalidToken, OSError):
        return error("无法读取已保存的模型配置")
    try:
        model = openai_chat(settings, timeout=20)
        with model.http_client:
            reply = model.bind_tools([connection_check], tool_choice="connection_check").invoke(
                "Call connection_check with no arguments."
            )
        if not any(call["name"] == "connection_check" for call in reply.tool_calls):
            return error("服务可以响应，但未按要求返回工具调用，请检查模型兼容性")
    except Exception:
        return error("连接测试失败，请检查地址、API Key、模型名和网络")
    return success(msg="连接及工具调用测试通过")


