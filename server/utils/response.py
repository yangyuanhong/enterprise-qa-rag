"""
统一响应格式：所有接口都返回 {"code": 0, "msg": "...", "data": ...}。
code 为 0 表示成功，非 0 表示失败，前端据此统一处理。
"""
from flask import jsonify


def success(data=None, msg="success"):
    """
    返回成功响应

    :param data: 业务数据
    :param msg: 提示信息
    :return: Flask Response，HTTP 状态码 200
    """
    return jsonify({"code": 0, "msg": msg, "data": data})


def error(msg="error", code=1, http_status=200):
    """
    返回失败响应。

    :param msg: 错误提示
    :param code: 业务错误码，401 未登录，403无权限，其它为普通业务错误
    :param http_status: HTTP 状态码，鉴权失败时使用 401/403
    :return: (Response, 状态码) 元组
    """
    return jsonify({"code": code, "msg": msg, "data": None}), http_status


def page_data(items, total, page, size):
    """
    构造分页数据结构。

    :param items: 当前页数据列表
    :param total: 总条数
    :param page: 当前页码
    :param size: 每页条数
    :return: dict
    """
    return {"list": items, "total": total, "page": page, "size": size}


def clamp_page(page, size, default_size=10, max_size=100):
    """
    收敛分页参数到合法区间：page 至少为 1；size 限制在 1..max_size。

    非法输入（缺省、非整数、布尔）回退到安全默认值，避免超大数据量查询。
    """
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        page = 1
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        size = default_size
    if size > max_size:
        size = max_size
    return page, size


def escape_like(value: str) -> str:
    """转义 SQL LIKE 通配符（%、_、\\），配合 ``like(..., escape='\\\\')`` 使用。

    避免用户输入里的 %、_ 被当作模糊匹配通配符，造成意外的宽泛匹配或性能问题。
    """
    return (value or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def integration_error(msg: str, error_code: str, http_status: int = 400,
                      extra: dict | None = None):
    """内部集成接口的错误响应。

    与 Web 的 ``code=0/1`` 风格保持兼容（HTTP 状态仍可被 MCP 客户端读取），
    同时提供稳定的字符串 ``error_code``，避免工具调用方解析中文提示。
    """
    data = {"error_code": error_code}
    if extra:
        data.update(extra)
    return jsonify({"code": http_status, "msg": msg, "data": data}), http_status
