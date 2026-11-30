"""T10 MCP stdio 服务：把内部集成 API 暴露为稳定工具。

传输：stdio。stdout 只输出 MCP 协议消息；诊断日志统一写 stderr。
业务请求全部发往本机 Flask 内部集成接口，不直接访问 MySQL、Chroma 或上传目录，
也不会在 MCP 进程里启动第二个索引执行器。

环境变量：
* ``KB_API_BASE_URL``：Flask 服务地址，默认 ``http://127.0.0.1:5000``；
* ``KB_INTEGRATION_TOKEN``：内部集成 token（必填，不写日志）；
* ``KB_MCP_TIMEOUT_SECONDS``：普通工具超时，默认 30；
* ``KB_MCP_ASK_TIMEOUT_SECONDS``：可选问答超时，默认 300。

启动（在 server/ 下）：
    .venv\\Scripts\\python.exe integrations/mcp_server.py
"""
from __future__ import annotations

import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from mcp.server import MCPServer

logger = logging.getLogger("kb_mcp")

DEFAULT_BASE_URL = "http://127.0.0.1:5000"
MAX_TEXT_RETURN = 20000


class APIError(RuntimeError):
    """集成 API 返回的可区分错误。"""

    def __init__(self, message: str, *, code: str = "api_error",
                 status: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
        return value if value > 0 else default
    except ValueError:
        return default


class IntegrationClient:
    """最小 HTTP 客户端；不读取本地文件，只接收 upload_id 或可信收件标识。"""

    def __init__(self) -> None:
        self.base_url = (os.getenv("KB_API_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.token = os.getenv("KB_INTEGRATION_TOKEN", "").strip()
        self.timeout = _env_float("KB_MCP_TIMEOUT_SECONDS", 30.0)
        self.ask_timeout = _env_float("KB_MCP_ASK_TIMEOUT_SECONDS", 300.0)

    def request(self, method: str, path: str, *, body: dict | None = None,
                form: dict | None = None, timeout: float | None = None) -> Any:
        if not self.token:
            raise APIError("MCP 未配置 KB_INTEGRATION_TOKEN", code="missing_token")
        url = self.base_url + path
        headers = {"Authorization": f"Bearer {self.token}",
                   "Accept": "application/json"}
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif form is not None:
            data = urllib.parse.urlencode(form, doseq=True).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
        try:
            with urllib.request.urlopen(
                    request, timeout=timeout or self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = self._read_error(exc)
            error = (payload.get("data") or {}).get("error_code") or "http_error"
            raise APIError(payload.get("msg") or "集成 API 请求失败",
                           code=str(error), status=exc.code) from exc
        except urllib.error.URLError as exc:
            raise APIError("无法连接知识库服务", code="service_unreachable") from exc
        except TimeoutError as exc:
            raise APIError("知识库服务请求超时", code="timeout") from exc
        except json.JSONDecodeError as exc:
            raise APIError("知识库服务返回了非 JSON 响应", code="bad_response") from exc
        if not isinstance(payload, dict) or payload.get("code") != 0:
            error = (payload.get("data") or {}).get("error_code") if isinstance(
                payload, dict) else "bad_response"
            raise APIError(
                (payload.get("msg") if isinstance(payload, dict) else "")
                or "知识库服务返回错误", code=str(error or "api_error"))
        return payload.get("data")

    @staticmethod
    def _read_error(exc: urllib.error.HTTPError) -> dict:
        try:
            raw = exc.read().decode("utf-8", "replace")
            payload = json.loads(raw)
            return payload if isinstance(payload, dict) else {}
        except Exception:  # noqa: BLE001 错误响应不是 JSON 时只保留状态码
            return {}

    def get(self, path: str, timeout: float | None = None) -> Any:
        return self.request("GET", path, timeout=timeout)

    def post(self, path: str, body: dict | None = None,
             timeout: float | None = None) -> Any:
        return self.request("POST", path, body=body, timeout=timeout)

    def post_form(self, path: str, form: dict,
                  timeout: float | None = None) -> Any:
        return self.request("POST", path, form=form, timeout=timeout)


client = IntegrationClient()
server = MCPServer(
    name="enterprise-kb",
    title="个人知识库",
    version="0.1.0",
    instructions=(
        "通过内部集成 token 访问用户授权的知识库。导入文档只返回任务标识，"
        "不要假设已完成；需要原文证据时调用 knowledge_search 或 chunk_get。"
        "不得尝试传入 user_id、绝对路径或任意 URL。"
    ),
)


def _limit_text(value: Any) -> Any:
    """限制单次工具结果里的长文本，避免把超大片段/答案塞给调用方。"""
    if isinstance(value, str):
        if len(value) > MAX_TEXT_RETURN:
            return value[:MAX_TEXT_RETURN] + "\n[truncated by MCP]"
        return value
    if isinstance(value, dict):
        return {key: _limit_text(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_limit_text(item) for item in value]
    return value


def _ok(data: Any) -> dict:
    return {"ok": True, "data": _limit_text(data)}


def _error(exc: APIError) -> dict:
    return {"ok": False, "error": {
        "code": exc.code,
        "message": str(exc)[:500],
        "status": exc.status,
    }}


def _call(action, *args, **kwargs):
    try:
        return _ok(action(*args, **kwargs))
    except APIError as exc:
        logger.warning("工具调用失败：code=%s status=%s", exc.code, exc.status)
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 不把内部异常细节返回给模型
        logger.exception("工具内部错误：%s", type(exc).__name__)
        return _error(APIError("工具内部错误", code="internal_error"))


def _int_positive(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise APIError(f"{name} 必须是正整数", code="invalid_request")
    return value


@server.tool(description="列出当前集成凭据授权的知识库，不返回未授权的知识库。")
def kb_list() -> dict:
    return _call(client.get, "/api/integration/knowledge")


@server.tool(description=(
    "提交文档导入，立即返回 doc_id、task_id 和排队状态，不同步等待解析。"
    "kb_id 必填；inbox_file 与 upload_id 必须且只能提供一个。"
    "inbox_file 是服务端可信收件目录内的相对标识，绝对路径、..、URL 会被拒绝；"
    "upload_id 由受信附件适配器先通过受控上传接口取得。"
    "source 与 source_message_id 同时提供时形成稳定幂等键，重复投递只入库一次。"
))
def document_import(kb_id: int, inbox_file: str = "", upload_id: str = "",
                    source: str = "", source_message_id: str = "",
                    idempotency_key: str = "") -> dict:
    try:
        _int_positive(kb_id, "kb_id")
        inbox_file = (inbox_file or "").strip()
        upload_id = (upload_id or "").strip()
        if bool(inbox_file) == bool(upload_id):
            raise APIError("inbox_file 和 upload_id 必须且只能提供一个",
                           code="invalid_request")
        form = {"kb_id": str(kb_id)}
        if inbox_file:
            form["inbox_file"] = inbox_file
        else:
            form["upload_id"] = upload_id
        if idempotency_key:
            form["idempotency_key"] = idempotency_key
        if source:
            form["source"] = source
        if source_message_id:
            form["source_message_id"] = source_message_id
        return _ok(client.post_form("/api/integration/documents/import", form))
    except APIError as exc:
        return _error(exc)
    except Exception:  # noqa: BLE001 工具异常不能破坏 MCP 会话
        logger.exception("document_import 内部错误")
        return _error(APIError("工具内部错误", code="internal_error"))


@server.tool(description="查询文档处理状态。传入整数 doc_id，例如 {\"doc_id\": 6}。")
def document_status(doc_id: int | None = None, document_id: int | None = None) -> dict:
    try:
        if doc_id is not None and document_id is not None and doc_id != document_id:
            raise APIError("doc_id 与 document_id 不一致", code="invalid_request")
        doc_id = doc_id if doc_id is not None else document_id
        _int_positive(doc_id, "doc_id")
    except APIError as exc:
        return _error(exc)
    return _call(client.get, f"/api/integration/documents/{doc_id}")


@server.tool(description="分页列出授权知识库内的文档，可按知识库和文件名筛选。")
def document_list(page: int = 1, size: int = 10, kb_id: int = 0,
                  file_name: str = "") -> dict:
    try:
        if page <= 0 or size <= 0:
            raise APIError("page/size 必须是正整数", code="invalid_request")
    except APIError as exc:
        return _error(exc)
    params = {"page": page, "size": size}
    if kb_id:
        params["kb_id"] = kb_id
    if file_name:
        params["keyword"] = file_name
    return _call(client.get, "/api/integration/documents?" +
                 urllib.parse.urlencode(params))


@server.tool(description=(
    "按问题检索授权知识库的真实原文，返回稳定 chunk_id、文件、章节和分数类型。"
    "授权多个知识库时必须显式传 kb_id。"
))
def knowledge_search(query: str, kb_id: int = 0, doc_ids: list[int] | None = None,
                     limit: int = 0) -> dict:
    try:
        if not (query or "").strip():
            raise APIError("检索内容不能为空", code="invalid_request")
        body: dict[str, Any] = {"query": query}
        if kb_id:
            body["kb_id"] = kb_id
        if doc_ids:
            body["doc_ids"] = doc_ids
        if limit:
            body["limit"] = limit
        return _ok(client.post("/api/integration/search", body))
    except APIError as exc:
        return _error(exc)


@server.tool(description=(
    "按稳定 chunk_id 读取当前有效版本中的完整片段；失效版本和越界知识库返回错误。"
))
def chunk_get(chunk_id: str) -> dict:
    try:
        chunk_id = (chunk_id or "").strip()
        if not chunk_id:
            raise APIError("chunk_id 不能为空", code="invalid_request")
        path = "/api/integration/chunks/" + urllib.parse.quote(chunk_id, safe=":")
        return _ok(client.get(path))
    except APIError as exc:
        return _error(exc)


@server.tool(description=(
    "可选：由项目模型基于知识库原文生成一次回答，返回答案、引用和会话ID。"
    "超时时间由 KB_MCP_ASK_TIMEOUT_SECONDS 控制；不要假设未返回前已入库。"
))
def knowledge_ask(question: str, kb_id: int = 0, session_id: int = 0) -> dict:
    try:
        if not (question or "").strip():
            raise APIError("问题不能为空", code="invalid_request")
        body: dict[str, Any] = {"question": question}
        if kb_id:
            body["kb_id"] = kb_id
        if session_id:
            body["session_id"] = session_id
        return _ok(client.post("/api/integration/ask", body,
                                timeout=client.ask_timeout))
    except APIError as exc:
        return _error(exc)


def main() -> None:
    if not client.token:
        print("KB_INTEGRATION_TOKEN 未配置，MCP 服务不启动", file=sys.stderr)
        raise SystemExit(2)
    # MCP 协议独占 stdout；日志必须走 stderr。
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logger.info("MCP stdio 启动：base_url=%s", client.base_url)
    server.run("stdio")


if __name__ == "__main__":
    main()
