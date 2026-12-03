"""T09 内部集成接口：MCP/Hermes 通过独立 token 访问同一套业务服务。

所有接口都要求 ``Authorization: Bearer <integration-token>``；token 只在服务端
映射到用户和允许的知识库，请求体不能覆盖身份或扩大知识库范围。这里不启动任务
执行器，文档导入只写持久化队列，由唯一的业务进程执行。
"""
import re

from flask import Blueprint, g, request

from config import Config
from services.document_intent import classify as classify_local_document_intent
from services.image_generation import ImageGenerationService
from services.integration_auth import integration_required
from services.kb_intent import classify as classify_kb_intent
from services.integration_service import IntegrationError, IntegrationService
from services.local_summary import summarize as summarize_local
from services.wechat_preference_service import WechatPreferenceService
from services.resource_scheduler import (
    MODEL_KIND,
    ResourceBusy,
    ResourceLeaseTimeout,
    ResourceQueueFull,
    ResourceScheduler,
)
from utils.response import integration_error, success

integration_bp = Blueprint("integration", __name__)

_POSITIVE_INT_RE = re.compile(r"^[0-9]+$")


@integration_bp.errorhandler(IntegrationError)
def handle_integration_error(exc: IntegrationError):
    """把业务异常映射成稳定的字符串 error_code，不泄露内部路径/堆栈。"""
    return integration_error(exc.message, exc.error_code, exc.http_status,
                             exc.extra)


def _int_arg(value, name: str) -> int:
    """只接受正整数或纯数字字符串，拒绝 bool、浮点和 "1.5" 这类截断。"""
    if isinstance(value, bool):
        raise IntegrationError(f"{name} 必须是正整数", "invalid_request")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and _POSITIVE_INT_RE.match(value.strip()):
        number = int(value.strip())
    else:
        raise IntegrationError(f"{name} 必须是正整数", "invalid_request")
    if number <= 0:
        raise IntegrationError(f"{name} 必须是正整数", "invalid_request")
    return number


def _json_object() -> dict:
    body = request.get_json(silent=True)
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise IntegrationError("请求体必须是 JSON 对象", "invalid_request")
    return body


def _preference_pair(body: dict) -> tuple:
    preference = body.get("preference")
    if not isinstance(preference, dict):
        raise IntegrationError("preference 必须是对象", "invalid_request")
    return preference.get("key"), preference.get("value")


@integration_bp.get("/knowledge")
@integration_required("kb:read")
def list_knowledge():
    """列出凭据授权的知识库。"""
    return success(IntegrationService.list_knowledge(g.integration_principal))


@integration_bp.get("/documents")
@integration_required("document:read")
def list_documents():
    """分页列出授权知识库内的文档，可按知识库和文件名筛选。"""
    kb_id = request.args.get("kb_id", type=int)
    page = request.args.get("page", 1, type=int)
    size = request.args.get("size", 10, type=int)
    keyword = request.args.get("keyword") or request.args.get("file_name") or ""
    return success(IntegrationService.list_documents(
        g.integration_principal, page=page or 1, size=size or 10,
        kb_id=kb_id, keyword=keyword))


@integration_bp.get("/documents/<int:doc_id>")
@integration_required("document:read")
def document_status(doc_id: int):
    """查询文档处理阶段、最近任务、尝试次数和可读错误。"""
    return success(IntegrationService.document_status(
        g.integration_principal, doc_id))


@integration_bp.get("/documents/<int:doc_id>/ocr")
@integration_required("document:read")
def document_ocr(doc_id: int):
    """回读图片文档的 OCR 原文（有界、授权、精确重建，绝不通过检索拼凑）。

    返回稳定 ``ocr_status``：``available`` / ``empty`` / ``invalid_image`` /
    ``infrastructure`` / ``failed`` / ``pending`` / ``unavailable`` / ``not_image``。
    """
    return success(IntegrationService.document_ocr(
        g.integration_principal, doc_id))


@integration_bp.get("/documents/<int:doc_id>/excerpts")
@integration_required("document:read")
def document_excerpts(doc_id: int):
    """读取一个已授权文档当前有效版本的有界摘录（宽泛总结兜底，不做跨文档猜测）。"""
    limit = request.args.get("limit", 6, type=int) or 6
    return success(IntegrationService.document_excerpts(
        g.integration_principal, doc_id, limit=limit))


@integration_bp.get("/resources/status")
@integration_required("document:read")
def resource_status():
    """授权范围内的图片/PDF 处理状态 + 当前独占资源租约。"""
    kb_id = request.args.get("kb_id", type=int)
    return success(IntegrationService.resource_status(
        g.integration_principal, kb_id))


@integration_bp.post("/resources/lease")
@integration_required("document:read")
def acquire_resource_lease():
    """为微信本地模型回合租用 GPU 资源；只接受 weixin_model 类型。"""
    body = request.get_json(silent=True) or {}
    if str(body.get("kind") or MODEL_KIND) != MODEL_KIND:
        raise IntegrationError("资源类型不支持", "invalid_request")
    owner = str(body.get("owner") or "").strip()
    if not owner or len(owner) > 160 or any(ord(ch) < 32 for ch in owner):
        raise IntegrationError("资源 owner 无效", "invalid_request")
    doc_id = body.get("doc_id")
    if doc_id is not None:
        doc_id = _int_arg(doc_id, "doc_id")
    try:
        wait_seconds = float(body.get("wait_seconds", Config.RESOURCE_MODEL_WAIT_SECONDS))
        ttl_seconds = float(body.get("ttl_seconds", Config.RESOURCE_LEASE_TTL_SECONDS))
    except (TypeError, ValueError):
        raise IntegrationError("等待/租约时间必须是数字", "invalid_request")
    if not 0 <= wait_seconds <= 60:
        raise IntegrationError("wait_seconds 必须在 0..60 之间", "invalid_request")
    if not 1 <= ttl_seconds <= 3600:
        raise IntegrationError("ttl_seconds 必须在 1..3600 之间", "invalid_request")
    try:
        lease = ResourceScheduler.acquire(
            MODEL_KIND, owner, doc_id=doc_id,
            wait_seconds=wait_seconds, ttl_seconds=ttl_seconds)
    except ResourceQueueFull as exc:
        raise IntegrationError(str(exc), "resource_queue_full", 429)
    except ResourceLeaseTimeout as exc:
        raise IntegrationError(str(exc), "resource_timeout", 409)
    except ResourceBusy as exc:
        raise IntegrationError(str(exc), "resource_busy", 409)
    return success({
        "lease_id": lease.lease_id,
        "kind": lease.kind,
        "expires_in": lease.as_dict()["expires_in"],
    }, "资源租约已获取")


@integration_bp.post("/resources/release")
@integration_required("document:read")
def release_resource_lease():
    """释放自己持有的资源租约；错误/重复释放返回 released=False。"""
    body = request.get_json(silent=True) or {}
    lease_id = str(body.get("lease_id") or "").strip()
    owner = str(body.get("owner") or "").strip()
    if not lease_id or not owner:
        raise IntegrationError("lease_id 和 owner 必填", "invalid_request")
    released = ResourceScheduler.release(lease_id, owner)
    return success({"released": bool(released)})


@integration_bp.get("/tasks/<int:task_id>")
@integration_required("document:read")
def task_status(task_id: int):
    """按任务ID查询状态；任务所属文档必须在授权知识库内。"""
    return success(IntegrationService.task_status(
        g.integration_principal, task_id))


@integration_bp.post("/search")
@integration_required("search")
def search():
    """检索真实原文，返回稳定 chunk_id、归属信息和分数类型。"""
    body = request.get_json(silent=True) or {}
    raw_doc_ids = body.get("doc_ids")
    if raw_doc_ids is None and body.get("doc_id") is not None:
        raw_doc_ids = [body.get("doc_id")]
    if raw_doc_ids is not None and (
            isinstance(raw_doc_ids, (str, bytes))
            or not isinstance(raw_doc_ids, list)):
        raise IntegrationError("doc_ids 必须是文档ID数组", "invalid_request")
    return success(IntegrationService.search(
        g.integration_principal,
        body.get("query") or body.get("q") or "",
        kb_id=body.get("kb_id"),
        doc_ids=raw_doc_ids,
        limit=body.get("limit"),
    ))


@integration_bp.get("/chunks/<path:chunk_id>")
@integration_required("kb:read")
def chunk_get(chunk_id: str):
    """读取当前有效版本中的完整片段；越界或失效片段被拒绝。"""
    return success(IntegrationService.chunk_get(
        g.integration_principal, chunk_id))


@integration_bp.post("/uploads")
@integration_required("document:write")
def create_upload():
    """受控上传：保存到隔离暂存区并返回 upload_id；不创建文档、不入队。"""
    file = request.files.get("file")
    if file is None or not file.filename:
        raise IntegrationError("请选择文件", "invalid_request")
    return success(IntegrationService.save_intake_upload(
        g.integration_principal, file), "文件已接收，请用 upload_id 导入")


@integration_bp.post("/documents/import")
@integration_required("document:write")
def import_document():
    """从 upload_id 或可信收件目录的相对标识导入文档；立即返回任务ID。"""
    if not Config.INTEGRATION_ENABLED:
        raise IntegrationError("集成接口未启用", "integration_disabled", 503)
    form = request.form
    kb_id = _int_arg(form.get("kb_id"), "kb_id")
    upload_id = (form.get("upload_id") or "").strip()
    inbox_file = (form.get("inbox_file") or "").strip()
    if bool(upload_id) == bool(inbox_file):
        raise IntegrationError(
            "upload_id 和 inbox_file 必须且只能提供一个", "invalid_request")
    common = {
        "kb_id": kb_id,
        "idempotency_key": form.get("idempotency_key"),
        "source": form.get("source"),
        "source_message_id": form.get("source_message_id"),
    }
    if upload_id:
        result = IntegrationService.import_upload(
            g.integration_principal, upload_id, **common)
    else:
        result = IntegrationService.import_inbox(
            g.integration_principal, inbox_file, **common)
    return success(result, "已加入处理队列")


@integration_bp.post("/memory/list")
@integration_required("memory")
def memory_list():
    """列出当前可信微信发送者、当前会话范围内的显式偏好。"""
    body = _json_object()
    return success(WechatPreferenceService.list_preferences(
        g.integration_principal, body.get("identity")))


@integration_bp.post("/memory/remember")
@integration_required("memory")
def memory_remember():
    """记住/覆盖一个允许的偏好；不接收聊天原文或附件。"""
    body = _json_object()
    key, value = _preference_pair(body)
    return success(WechatPreferenceService.remember(
        g.integration_principal, body.get("identity"), key, value))


@integration_bp.post("/memory/update")
@integration_required("memory")
def memory_update():
    """更新一个已经存在的偏好；不存在时返回 not_found。"""
    body = _json_object()
    key, value = _preference_pair(body)
    return success(WechatPreferenceService.update(
        g.integration_principal, body.get("identity"), key, value))


@integration_bp.post("/memory/forget")
@integration_required("memory")
def memory_forget():
    """删除一个偏好；不传 key 表示删除该发送者当前会话范围的全部偏好。"""
    body = _json_object()
    return success(WechatPreferenceService.forget(
        g.integration_principal, body.get("identity"), body.get("key")))


@integration_bp.post("/image/generate")
@integration_required("image")
def image_generate():
    """提交一条私有生图任务；立即返回 queued，不等待图片生成完成。

    只接受当前提示词、稳定消息幂等键和聊天范围哈希；模型、尺寸、分辨率、画质和
    上游地址都由服务端固定，请求体不能覆盖。密钥只从后端环境变量读取。
    """
    body = _json_object()
    extra = set(body) - {
        "prompt", "idempotency_key", "message_id", "chat_scope",
        "recipient_key", "account_id", "reference_task_id",
    }
    if extra:
        raise IntegrationError(
            "只接受 prompt、idempotency_key、chat_scope、可选的 "
            "recipient_key/account_id/reference_task_id 和 message_id",
            "invalid_request")
    key = body.get("idempotency_key") or body.get("message_id")
    return success(ImageGenerationService.create(
        g.integration_principal, body.get("prompt"), key,
        body.get("chat_scope"), body.get("recipient_key"),
        body.get("account_id"), body.get("reference_task_id"),
    ), "已加入生图队列")


@integration_bp.get("/image/tasks/<int:task_id>")
@integration_required("image")
def image_task_status(task_id: int):
    """查询生图任务；queued/processing 时最多推进一次有界上游轮询。"""
    return success(ImageGenerationService.status(
        g.integration_principal, task_id, request.args.get("chat_scope")))


@integration_bp.post("/document-intent")
@integration_required("ask")
def document_intent():
    """在本地模型边界上分类一条微信文档意图；只接收当前消息和上传布尔值。

    模型永远看不到文件名、文档/知识库编号、原文片段或聊天历史。返回结构是有界的
    五布尔 JSON；``status`` 不是 ``ok`` 时调用方必须回退到保守的本地规则。
    """
    body = _json_object()
    extra = set(body) - {"text", "has_recent_upload"}
    if extra:
        raise IntegrationError("只接受 text 和 has_recent_upload", "invalid_request")
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise IntegrationError("text 必须是非空字符串", "invalid_request")
    has_recent_upload = body.get("has_recent_upload")
    if not isinstance(has_recent_upload, bool):
        raise IntegrationError("has_recent_upload 必须是布尔值", "invalid_request")
    return success(classify_local_document_intent(text, has_recent_upload))


@integration_bp.post("/kb-intent")
@integration_required("kb:intent")
def kb_intent():
    """在本地/可选 Flash 模型边界上判断当前消息的 chat/KB/preference 意图。

    只接收当前用户文本；不接收文档、附件、知识库编号、历史、发送者或窗口数据。
    返回 ``{status, source, intent:{kind:"chat"|"kb"|"preference"}}``；非 ok 时
    调用方必须使用自己的确定性规则回退。``preference`` 仅表示可能需要本地确认，
    不携带任何可写入值。该接口不读取数据库或任何原文片段。
    """
    body = _json_object()
    if set(body) != {"text"}:
        raise IntegrationError("只接受 text", "invalid_request")
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise IntegrationError("text 必须是非空字符串", "invalid_request")
    if len(text) > 500:
        raise IntegrationError("text 不能超过 500 字", "invalid_request")
    return success(classify_kb_intent(text))


@integration_bp.post("/summarize")
@integration_required("ask")
def summarize():
    body = _json_object()
    doc_id = body.get("doc_id")
    if doc_id is not None:
        doc_id = _int_arg(doc_id, "doc_id")
    display_name = body.get("display_name")
    if display_name is not None and not isinstance(display_name, str):
        raise IntegrationError("display_name 必须是字符串", "invalid_request")
    auto_probe = body.get("auto_probe", False)
    if not isinstance(auto_probe, bool):
        raise IntegrationError("auto_probe 必须是布尔值", "invalid_request")
    return success(summarize_local(
        g.integration_principal, body.get("question"), kb_id=body.get("kb_id"),
        doc_id=doc_id, display_name=display_name, auto_probe=auto_probe,
    ))


@integration_bp.post("/ask")
@integration_required("ask")
def ask():
    """可选问答：复用 Web 的 Agent/引用/会话持久化；一次性返回 JSON。"""
    body = request.get_json(silent=True) or {}
    session_id = body.get("session_id")
    if session_id is not None:
        session_id = _int_arg(session_id, "session_id")
    return success(IntegrationService.ask(
        g.integration_principal,
        body.get("question") or body.get("q") or "",
        kb_id=body.get("kb_id"),
        session_id=session_id,
    ))
