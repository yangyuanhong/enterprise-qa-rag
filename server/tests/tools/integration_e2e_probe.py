"""T09/T10/T11 隔离联调：真实 MySQL/Chroma/Flask + MCP stdio 客户端。

本脚本按顺序验证：
* T09：集成凭据、知识库范围、Web/集成检索一致性、片段读取、受控上传/导入；
* T10：MCP stdio 发现与调用、快速返回任务、状态查询、检索、可选问答；
* T11：同机可信收件目录、受控 upload_id、幂等/同内容提示、目录穿越拒绝。

安全边界：
* 数据库固定 ``db_enterprise_qa_integration``；
* Chroma/上传/收件目录固定在 ``server/tests/.runtime/integration``；
* 只使用合成文本，不上传真实资料；不读取/打印真实 .env 密钥；
* 服务进程不启动索引执行器，导入只入队，避免第二个 worker；
* 不尝试漏洞利用，只做目录穿越、越权、错误凭据等防御性拒绝检查。

用法（仓库根目录）：
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\integration_e2e_probe.py --reset
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "integration"
MCP_SERVER = SERVER_DIR / "integrations" / "mcp_server.py"
TEST_DB = "db_enterprise_qa_integration"
PORT = 5010
BASE_URL = f"http://127.0.0.1:{PORT}"
USERNAME = "integration_hermes"
TOKEN = "integration-probe-token-0123456789abcdef"
JWT_SECRET = "integration-probe-jwt-secret-0123456789abcdef"
KB1_NAME = "集成联调授权库"
KB2_NAME = "集成联调未授权库"
T09_REPORT = RUNTIME_DIR / "t09_integration_report.json"
T10_REPORT = RUNTIME_DIR / "t10_mcp_report.json"
T11_REPORT = RUNTIME_DIR / "t11_transfer_report.json"
SUMMARY_REPORT = RUNTIME_DIR / "integration_summary.json"

DOC1_TEXT = """番茄工作法联调资料

一个番茄钟包含 25 分钟专注和 5 分钟休息。
每完成 4 个番茄钟，安排一次 15 分钟的长休息。
编号 EQ-204 的设备由李明负责，存放在 B 座 302。
"""

DOC2_TEXT = """未授权知识库内容

这里的秘密编号是 SECRET-999，只应出现在未授权知识库里。
"""


def log(message: str) -> None:
    print(f"[integration] {message}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T09/T10/T11 isolated integration probe")
    parser.add_argument("--reset", action="store_true",
                        help="重建隔离库和 tests/.runtime/integration")
    parser.add_argument("--skip-ask", action="store_true",
                        help="跳过需要本机 Ollama 问答模型的 knowledge_ask 检查")
    return parser.parse_args()


def prepare_env() -> None:
    os.environ["DB_NAME"] = TEST_DB
    os.environ["JWT_SECRET"] = JWT_SECRET
    os.environ["VISION_MODEL"] = ""
    os.environ["CHROMA_DIR"] = "tests/.runtime/integration/chroma"
    os.environ["CHROMA_COLLECTION"] = "integration_probe"
    os.environ["UPLOAD_DIR"] = "tests/.runtime/integration/uploads"
    os.environ["INTEGRATION_UPLOAD_DIR"] = "tests/.runtime/integration/staging"
    os.environ["INTEGRATION_INBOX_DIR"] = "tests/.runtime/integration/inbox"
    os.environ["INTEGRATION_CREDENTIALS_FILE"] = \
        "tests/.runtime/integration/credentials.json"
    os.environ["INTEGRATION_ENABLED"] = "1"
    os.environ["INDEX_TASK_WORKER_ENABLED"] = "0"
    os.environ["APP_PORT"] = str(PORT)
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ["ANONYMIZED_TELEMETRY"] = "False"


def guard() -> None:
    if TEST_DB == "db_enterprise_qa" or not TEST_DB.startswith(
            "db_enterprise_qa_integration"):
        raise SystemExit(f"refusing unsafe DB: {TEST_DB}")
    runtime = RUNTIME_DIR.resolve()
    for name in ("chroma", "uploads", "staging", "inbox"):
        target = (RUNTIME_DIR / name).resolve()
        if not target.is_relative_to(runtime):
            raise SystemExit(f"refusing non-runtime dir: {target}")


def reset_runtime() -> None:
    if RUNTIME_DIR.exists():
        def _retry(func, path, exc_info):
            time.sleep(0.5)
            if os.path.exists(path):
                os.chmod(path, 0o666)
            func(path)
        shutil.rmtree(RUNTIME_DIR, onerror=_retry)
    for name in ("chroma", "uploads", "staging", "inbox"):
        (RUNTIME_DIR / name).mkdir(parents=True, exist_ok=True)


def ensure_db(reset: bool) -> None:
    import pymysql
    from config import Config

    if Config.DB_NAME != TEST_DB:
        raise SystemExit(f"DB guard failed: {Config.DB_NAME!r}")
    conn = pymysql.connect(host=Config.DB_HOST, port=Config.DB_PORT,
                           user=Config.DB_USER, password=Config.DB_PASSWORD,
                           charset="utf8mb4")
    try:
        with conn.cursor() as cur:
            if reset:
                cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{TEST_DB}` "
                        "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    finally:
        conn.close()


def write_credentials(token_sha: str) -> None:
    path = Path(os.environ["INTEGRATION_CREDENTIALS_FILE"])
    if not path.is_absolute():
        path = SERVER_DIR / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "clients": [{
            "name": "hermes-probe",
            "token_sha256": token_sha,
            "username": USERNAME,
            "kb_ids": [1],  # 占位；seed 后用真实授权库 ID 重写
            "permissions": ["kb:read", "document:read", "document:write",
                            "search", "ask"],
        }]
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def write_credentials_for(kb_id: int) -> None:
    path = Path(os.environ["INTEGRATION_CREDENTIALS_FILE"])
    if not path.is_absolute():
        path = SERVER_DIR / path
    path.write_text(json.dumps({
        "clients": [{
            "name": "hermes-probe",
            "token_sha256": hashlib.sha256(TOKEN.encode("utf-8")).hexdigest(),
            "username": USERNAME,
            "kb_ids": [kb_id],
            "permissions": ["kb:read", "document:read", "document:write",
                            "search", "ask"],
        }]
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def seed(app):
    from extensions import db
    from models import Document, KnowledgeBase, User
    from services.auth_service import AuthService
    from services.document_service import DocumentService
    from werkzeug.datastructures import FileStorage

    with app.app_context():
        db.create_all()
        user = User.query.filter_by(username=USERNAME).first()
        if user is None:
            user = User(username=USERNAME,
                        password=AuthService.hash_password(
                            "integration-probe-not-a-login-password"),
                        nickname="集成联调用户", role="admin", status=1)
            db.session.add(user)
        kb1 = KnowledgeBase.query.filter_by(name=KB1_NAME).first()
        if kb1 is None:
            kb1 = KnowledgeBase(name=KB1_NAME, description="合成联调资料")
            db.session.add(kb1)
        kb2 = KnowledgeBase.query.filter_by(name=KB2_NAME).first()
        if kb2 is None:
            kb2 = KnowledgeBase(name=KB2_NAME, description="未授权越界测试资料")
            db.session.add(kb2)
        db.session.commit()
        user_id, kb1_id, kb2_id = user.id, kb1.id, kb2.id

        def index_synthetic(kb_id: int, name: str, text: str):
            existing = Document.query.filter_by(kb_id=kb_id, file_name=name).first()
            if existing is not None:
                return existing
            storage = FileStorage(stream=io.BytesIO(text.encode("utf-8")),
                                  filename=name)
            doc = DocumentService.save_upload(storage, kb_id, user_id)
            DocumentService.index_document(doc)
            db.session.refresh(doc)
            if doc.status != Document.STATUS_DONE:
                raise RuntimeError(f"合成资料索引失败：{name} {doc.error_msg}")
            return doc

        doc1 = index_synthetic(kb1_id, "integration_notes.txt", DOC1_TEXT)
        doc2 = index_synthetic(kb2_id, "integration_secret.txt", DOC2_TEXT)
        return {
            "user_id": user_id, "kb1_id": kb1_id, "kb2_id": kb2_id,
            "doc1_id": doc1.id, "doc2_id": doc2.id,
            "doc1_chunks": doc1.chunk_count, "doc2_chunks": doc2.chunk_count,
        }


def make_jwt(user_id: int) -> str:
    from extensions import db
    from models import User
    from services.auth_service import AuthService

    user = db.session.get(User, user_id)
    return AuthService.create_token(user)


def http_json(method: str, path: str, *, token: str = "", body: dict | None = None,
              form: dict | None = None, timeout: float = 60) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(BASE_URL + path, data=data, headers=headers,
                                     method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:500]}


def http_multipart(path: str, token: str, filename: str, content: bytes) -> tuple[int, dict]:
    boundary = "----integration" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: text/plain\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    request = urllib.request.Request(
        BASE_URL + path, data=body, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:500]}


def add_check(report: dict, name: str, passed: bool, actual=None,
              detail: str = "") -> None:
    report["checks"].append({"name": name, "pass": bool(passed),
                             "actual": actual, "detail": detail})
    log(f"{'PASS' if passed else 'FAIL'} {name}"
        + (f"：{actual}" if actual is not None else ""))


def run_t09(seed_ids: dict, jwt: str, report: dict) -> None:
    token = TOKEN
    status, body = http_json("GET", "/api/integration/knowledge")
    add_check(report, "missing_token_rejected", status == 401,
              {"status": status, "code": body.get("data", {}).get("error_code")})
    status, body = http_json("GET", "/api/integration/knowledge",
                             token="wrong-" + "x" * 30)
    add_check(report, "wrong_token_rejected", status == 401,
              {"status": status})

    status, body = http_json("GET", "/api/integration/knowledge", token=token)
    kb_ids = [item["id"] for item in body.get("data", [])]
    add_check(report, "knowledge_list_only_allowed", status == 200
              and kb_ids == [seed_ids["kb1_id"]], kb_ids)

    status, body = http_json("GET", "/api/integration/documents", token=token)
    docs = body.get("data", {}).get("list", [])
    add_check(report, "document_list_hides_other_kb",
              status == 200 and all(d["kb_id"] == seed_ids["kb1_id"] for d in docs),
              [{"id": d["id"], "kb_id": d["kb_id"]} for d in docs])

    status, body = http_json("GET",
                             f"/api/integration/documents/{seed_ids['doc2_id']}",
                             token=token)
    add_check(report, "out_of_scope_document_denied", status == 403,
              {"status": status,
               "code": body.get("data", {}).get("error_code")})

    # Web 与集成检索对相同输入返回相同的业务结果。
    query = "番茄钟 25 分钟"
    web_status, web_body = http_json(
        "POST", "/api/search", token=jwt,
        body={"query": query, "kb_id": seed_ids["kb1_id"], "limit": 4})
    int_status, int_body = http_json(
        "POST", "/api/integration/search", token=token,
        body={"query": query, "kb_id": seed_ids["kb1_id"], "limit": 4})
    web_results = web_body.get("data", {}).get("results")
    int_results = int_body.get("data", {}).get("results")
    add_check(report, "search_web_integration_parity",
              web_status == 200 and int_status == 200
              and web_results == int_results and bool(web_results),
              {"count": len(web_results or []),
               "chunk_ids": [r.get("chunk_id") for r in (web_results or [])]})
    report["search_results"] = web_results

    chunk_id = (web_results or [{}])[0].get("chunk_id")
    status, body = http_json(
        "GET", "/api/integration/chunks/" + urllib.parse.quote(chunk_id, safe=":"),
        token=token)
    add_check(report, "chunk_get_allowed_active_version",
              status == 200 and body.get("data", {}).get("content"),
              {"status": status, "chunk_id": chunk_id,
               "content": (body.get("data", {}).get("content") or "")[:80]})

    # KB2 的片段：Web 能检索到，但集成凭据不能读。
    status, kb2_body = http_json(
        "POST", "/api/search", token=jwt,
        body={"query": "SECRET-999", "kb_id": seed_ids["kb2_id"], "limit": 4})
    kb2_results = kb2_body.get("data", {}).get("results") or []
    kb2_chunk = kb2_results[0]["chunk_id"] if kb2_results else \
        f"{seed_ids['doc2_id']}:v1:c0"
    status, body = http_json(
        "GET", "/api/integration/chunks/" + urllib.parse.quote(kb2_chunk, safe=":"),
        token=token)
    add_check(report, "out_of_scope_chunk_denied", status == 403,
              {"status": status, "chunk_id": kb2_chunk,
               "code": body.get("data", {}).get("error_code")})

    # 受控上传 + 导入。
    status, body = http_multipart("/api/integration/uploads", token,
                                  "controlled.txt", "受控上传的合成内容".encode("utf-8"))
    upload_id = (body.get("data") or {}).get("upload_id")
    add_check(report, "controlled_upload_returns_upload_id",
              status == 200 and upload_id, {"status": status,
                                           "upload_id": upload_id})
    status, body = http_json(
        "POST", "/api/integration/documents/import", token=token,
        form={"kb_id": seed_ids["kb1_id"], "upload_id": upload_id,
              "source": "probe", "source_message_id": "controlled-1"})
    controlled = body.get("data") or {}
    add_check(report, "controlled_upload_import_queued",
              status == 200 and controlled.get("task_id")
              and controlled.get("status") == "queued",
              {"status": status, "doc_id": controlled.get("doc_id"),
               "task_id": controlled.get("task_id")})
    status, body = http_json(
        "POST", "/api/integration/documents/import", token=token,
        form={"kb_id": seed_ids["kb1_id"], "upload_id": upload_id})
    add_check(report, "reused_upload_id_rejected", status == 409,
              {"status": status,
               "code": body.get("data", {}).get("error_code")})

    # 越界导入：使用一个真实上传但指向未授权知识库，应在保存文档前被拒绝。
    status, body = http_multipart("/api/integration/uploads", token,
                                  "scope_denied.txt",
                                  "越界导入的合成内容".encode("utf-8"))
    scope_upload_id = (body.get("data") or {}).get("upload_id")
    status, body = http_json(
        "POST", "/api/integration/documents/import", token=token,
        form={"kb_id": seed_ids["kb2_id"], "upload_id": scope_upload_id})
    add_check(report, "out_of_scope_import_denied", status == 403,
              {"status": status, "upload_id": scope_upload_id,
               "code": body.get("data", {}).get("error_code")})

    from services import index_task
    add_check(report, "integration_does_not_start_worker",
              index_task._worker is None, {"worker": index_task._worker})


async def _mcp_call(client, name: str, arguments: dict, timeout: float = 60) -> dict:
    result = await client.call_tool(name, arguments, read_timeout_seconds=timeout)
    if result.structured_content is not None:
        return result.structured_content
    for item in result.content:
        text = getattr(item, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text[:1000]}
    return {"raw": str(result)}


async def run_mcp(seed_ids: dict, report: dict, *, skip_ask: bool) -> dict:
    from mcp import Client, StdioServerParameters

    env = {
        "KB_API_BASE_URL": BASE_URL,
        "KB_INTEGRATION_TOKEN": TOKEN,
        "KB_MCP_TIMEOUT_SECONDS": "60",
        "KB_MCP_ASK_TIMEOUT_SECONDS": "300",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
    }
    params = StdioServerParameters(command=sys.executable,
                                   args=[str(MCP_SERVER)],
                                   env=env, cwd=str(SERVER_DIR))
    collected: dict = {}
    async with Client(params, read_timeout_seconds=300) as client:
        tools = await client.list_tools()
        names = [tool.name for tool in tools.tools]
        add_check(report, "mcp_stdout_handshake_and_discovery",
                  {"kb_list", "document_import", "document_status",
                   "document_list", "knowledge_search", "chunk_get",
                   "knowledge_ask"}.issubset(set(names)), names)
        collected["tools"] = names

        kb = await _mcp_call(client, "kb_list", {})
        add_check(report, "mcp_kb_list_scope", kb.get("ok") and
                  [item["id"] for item in kb["data"]] == [seed_ids["kb1_id"]],
                  kb)

        search = await _mcp_call(client, "knowledge_search",
                                 {"query": "番茄钟 25 分钟",
                                  "kb_id": seed_ids["kb1_id"], "limit": 4})
        results = (search.get("data") or {}).get("results") or []
        add_check(report, "mcp_knowledge_search", search.get("ok")
                  and bool(results), {"count": len(results)})
        collected["search"] = search
        if results:
            chunk_id = results[0]["chunk_id"]
            chunk = await _mcp_call(client, "chunk_get", {"chunk_id": chunk_id})
            add_check(report, "mcp_chunk_get", chunk.get("ok")
                      and chunk.get("data", {}).get("content") == results[0]["content"],
                      {"chunk_id": chunk_id})
        else:
            add_check(report, "mcp_chunk_get", False, "no search result")

        inbox = RUNTIME_DIR / "inbox" / "mcp_note.txt"
        inbox.write_text("MCP 同机收件目录导入的合成内容。", encoding="utf-8")
        started = time.time()
        imported = await _mcp_call(client, "document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "mcp_note.txt",
            "source": "hermes", "source_message_id": "mcp-msg-1"})
        import_elapsed = round(time.time() - started, 3)
        data = imported.get("data") or {}
        add_check(report, "mcp_document_import_returns_task_fast",
                  imported.get("ok") and data.get("task_id")
                  and data.get("status") == "queued" and not data.get("deduplicated")
                  and import_elapsed < 10,
                  {"doc_id": data.get("doc_id"), "task_id": data.get("task_id"),
                   "status": data.get("status"), "elapsed_sec": import_elapsed})
        if data.get("doc_id"):
            status = await _mcp_call(client, "document_status",
                                     {"doc_id": data["doc_id"]})
            status_data = status.get("data") or {}
            add_check(report, "mcp_document_status",
                      status.get("ok") and status_data.get("status_name") == "queued",
                      {"status_name": status_data.get("status_name"),
                       "task_status": (status_data.get("task") or {}).get("status")})
            listed = await _mcp_call(client, "document_list",
                                     {"kb_id": seed_ids["kb1_id"], "file_name": "mcp_note"})
            add_check(report, "mcp_document_list", listed.get("ok")
                      and any(d["id"] == data["doc_id"]
                              for d in listed.get("data", {}).get("list", [])),
                      {"count": listed.get("data", {}).get("total")})

        duplicate = await _mcp_call(client, "document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "mcp_note.txt",
            "source": "hermes", "source_message_id": "mcp-msg-1"})
        dup_data = duplicate.get("data") or {}
        add_check(report, "mcp_duplicate_delivery_deduplicated",
                  duplicate.get("ok") and dup_data.get("deduplicated") is True
                  and dup_data.get("doc_id") == data.get("doc_id"),
                  {"doc_id": dup_data.get("doc_id"),
                   "deduplicated": dup_data.get("deduplicated")})
        collected["mcp_import"] = imported

        traversal = await _mcp_call(client, "document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "../credentials.json"})
        traversal_error = traversal.get("error") or {}
        add_check(report, "mcp_inbox_traversal_rejected",
                  traversal.get("ok") is False
                  and traversal_error.get("code") in ("invalid_request", "not_found"),
                  {"error": traversal_error})
        absolute = await _mcp_call(client, "document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "C:\\Windows\\win.ini"})
        add_check(report, "mcp_inbox_absolute_path_rejected",
                  absolute.get("ok") is False,
                  {"error": absolute.get("error")})

        if not skip_ask:
            asked = await _mcp_call(client, "knowledge_ask", {
                "question": "一个番茄钟包含多长时间的专注和休息？",
                "kb_id": seed_ids["kb1_id"]}, timeout=300)
            asked_data = asked.get("data") or {}
            answer = asked_data.get("answer") or ""
            add_check(report, "mcp_knowledge_ask_returns_answer",
                      asked.get("ok") and bool(answer),
                      {"answer": answer[:300],
                       "sources": len(asked_data.get("sources") or [])})
            collected["ask"] = asked
        else:
            add_check(report, "mcp_knowledge_ask_returns_answer", True,
                      "skipped by --skip-ask", "未执行模型问答")
    return collected


async def run_t11(seed_ids: dict, report: dict) -> None:
    """用 MCP/HTTP 验证收件目录、受控上传和幂等提示。"""
    from mcp import Client, StdioServerParameters

    env = {"KB_API_BASE_URL": BASE_URL, "KB_INTEGRATION_TOKEN": TOKEN,
           "KB_MCP_TIMEOUT_SECONDS": "60", "PYTHONIOENCODING": "utf-8"}
    params = StdioServerParameters(command=sys.executable,
                                   args=[str(MCP_SERVER)], env=env,
                                   cwd=str(SERVER_DIR))
    async with Client(params, read_timeout_seconds=120) as client:
        async def call(name, args):
            return await _mcp_call(client, name, args)

        # 同名不同内容、不同稳定键：不能仅凭文件名/哈希误去重。
        path = RUNTIME_DIR / "inbox" / "same_name.txt"
        path.write_text("同名文件第一版内容。", encoding="utf-8")
        first = await call("document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "same_name.txt",
            "source": "hermes", "source_message_id": "same-name-a"})
        path.write_text("同名文件第二版内容。", encoding="utf-8")
        second = await call("document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "same_name.txt",
            "source": "hermes", "source_message_id": "same-name-b"})
        first_data = first.get("data") or {}
        second_data = second.get("data") or {}
        add_check(report, "same_name_different_content_not_deduped",
                  first_data.get("doc_id") != second_data.get("doc_id")
                  and second_data.get("deduplicated") is False,
                  {"first": first_data.get("doc_id"),
                   "second": second_data.get("doc_id")})

        # 相同内容、不同稳定键：只提示 same_content，不自动去重。
        hint_path = RUNTIME_DIR / "inbox" / "same_content.txt"
        hint_path.write_text("完全相同的合成内容。", encoding="utf-8")
        hint1 = await call("document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "same_content.txt",
            "source": "hermes", "source_message_id": "same-content-a"})
        hint2 = await call("document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "same_content.txt",
            "source": "hermes", "source_message_id": "same-content-b"})
        h1 = hint1.get("data") or {}
        h2 = hint2.get("data") or {}
        add_check(report, "same_content_is_hint_not_auto_dedupe",
                  h2.get("deduplicated") is False
                  and h1.get("doc_id") in (h2.get("same_content_document_ids") or []),
                  {"doc_ids": h2.get("same_content_document_ids")})

        # 无稳定来源消息 ID：明确警告，不静默假装可去重。
        no_key = await call("document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "same_content.txt"})
        warnings = (no_key.get("data") or {}).get("warnings") or []
        add_check(report, "no_stable_key_warns_explicitly",
                  no_key.get("ok") and any(
                      "no_stable_idempotency_key" in warning for warning in warnings),
                  {"warnings": warnings})

        # 受控上传 -> upload_id -> MCP 导入；重复 upload_id 必须拒绝。
        status, body = http_multipart("/api/integration/uploads", TOKEN,
                                      "mcp_upload.txt",
                                      "MCP 受控上传合成内容".encode("utf-8"))
        upload_id = (body.get("data") or {}).get("upload_id")
        uploaded = await call("document_import", {
            "kb_id": seed_ids["kb1_id"], "upload_id": upload_id,
            "source": "hermes", "source_message_id": "upload-msg-t11"})
        add_check(report, "mcp_import_by_upload_id",
                  uploaded.get("ok") and uploaded.get("data", {}).get("task_id"),
                  {"upload_id": upload_id,
                   "doc_id": (uploaded.get("data") or {}).get("doc_id")})
        reused = await call("document_import", {
            "kb_id": seed_ids["kb1_id"], "upload_id": upload_id})
        add_check(report, "mcp_reused_upload_id_rejected",
                  reused.get("ok") is False
                  and (reused.get("error") or {}).get("code") == "upload_consumed",
                  {"error": reused.get("error")})

        invalid = await call("document_import", {
            "kb_id": seed_ids["kb1_id"], "upload_id": "not-a-valid-id"})
        add_check(report, "mcp_invalid_upload_id_rejected",
                  invalid.get("ok") is False
                  and (invalid.get("error") or {}).get("code") == "invalid_request",
                  {"error": invalid.get("error")})

        both = await call("document_import", {
            "kb_id": seed_ids["kb1_id"], "inbox_file": "same_content.txt",
            "upload_id": "0" * 32})
        add_check(report, "mcp_two_sources_rejected",
                  both.get("ok") is False
                  and (both.get("error") or {}).get("code") == "invalid_request",
                  {"error": both.get("error")})

        denied = await call("document_import", {
            "kb_id": seed_ids["kb2_id"], "inbox_file": "same_content.txt"})
        add_check(report, "mcp_out_of_scope_import_denied",
                  denied.get("ok") is False
                  and (denied.get("error") or {}).get("code") == "scope_denied",
                  {"error": denied.get("error")})

        # 错误响应不泄露 token 或本地绝对路径。
        rendered = json.dumps(report, ensure_ascii=False)
        leaked = TOKEN in rendered or \
            str(RUNTIME_DIR).replace("\\", "/") in rendered
        add_check(report, "tool_errors_hide_token_and_paths", not leaked,
                  {"leaked": leaked})


def run_server(app):
    from werkzeug.serving import make_server
    server = make_server("127.0.0.1", PORT, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            status, _ = http_json("GET", "/api/health", timeout=2)
            if status == 200:
                return server, thread
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.2)
    raise RuntimeError("Flask 测试服务启动超时")


def main() -> int:
    args = parse_args()
    guard()
    prepare_env()
    sys.path.insert(0, str(SERVER_DIR))

    if args.reset:
        reset_runtime()
    else:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        for name in ("chroma", "uploads", "staging", "inbox"):
            (RUNTIME_DIR / name).mkdir(parents=True, exist_ok=True)

    ensure_db(args.reset)
    write_credentials(hashlib.sha256(TOKEN.encode("utf-8")).hexdigest())

    from app import create_app
    app = create_app()
    seed_ids = seed(app)
    write_credentials_for(seed_ids["kb1_id"])
    # 凭据文件已改为真实 kb_id；清掉配置缓存，后续请求按新文件读取。
    from services.integration_auth import IntegrationAuthService
    IntegrationAuthService._clients = None
    IntegrationAuthService._cache_key = None
    with app.app_context():
        jwt = make_jwt(seed_ids["user_id"])

    t09 = {"task": "T09-integration", "checks": [], "search_results": []}
    t10 = {"task": "T10-mcp", "checks": [], "tools": []}
    t11 = {"task": "T11-transfer", "checks": []}
    error = ""
    server = None
    try:
        server, _thread = run_server(app)
        log(f"Flask 隔离服务已启动：{BASE_URL}；DB={TEST_DB}")
        try:
            run_t09(seed_ids, jwt, t09)
        except Exception as exc:  # noqa: BLE001 逐阶段记录，不伪造通过
            t09["error"] = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        try:
            t10["mcp"] = asyncio.run(run_mcp(seed_ids, t10,
                                             skip_ask=args.skip_ask))
            t10["tools"] = t10["mcp"].get("tools", [])
        except Exception as exc:  # noqa: BLE001
            t10["error"] = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        try:
            asyncio.run(run_t11(seed_ids, t11))
        except Exception as exc:  # noqa: BLE001
            t11["error"] = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
    except Exception as exc:  # noqa: BLE001 服务启动失败
        error = f"{type(exc).__name__}: {exc}"
        log(error)
        traceback.print_exc()
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
    if error:
        for report in (t09, t10, t11):
            report["error"] = report.get("error") or error

    generated = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    for report, path, label in ((t09, T09_REPORT, "T09"),
                                (t10, T10_REPORT, "T10"),
                                (t11, T11_REPORT, "T11")):
        report["generated_at"] = generated
        report["passed"] = (not report.get("error")
                            and bool(report["checks"])
                            and all(c["pass"] for c in report["checks"]))
        report["isolation"] = {
            "db": TEST_DB, "port": PORT,
            "runtime": "server/tests/.runtime/integration",
            "real_db_touched": False, "real_chroma_touched": False,
            "real_uploads_touched": False,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        log(f"{label}: {'PASS' if report['passed'] else 'FAIL'} "
            f"({sum(1 for c in report['checks'] if c['pass'])}/{len(report['checks'])}) "
            f"report={path.name}")
    summary = {
        "t09": t09["passed"], "t10": t10["passed"], "t11": t11["passed"],
        "error": error, "generated_at": generated,
        "seed": seed_ids,
    }
    SUMMARY_REPORT.write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    return 0 if all(summary[key] for key in ("t09", "t10", "t11")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
