"""
问答接口：会话管理、消息历史、流式提问。
用户只能访问自己的会话。
"""
from flask import Blueprint, Response, g, request, stream_with_context

from config import Config
from extensions import db
from models import ChatMessage, ChatSession
from services.agent_service import AgentService
from services.chat_state import ChatGenerationRegistry
from services.voice_service import VoiceService
from utils.decorators import login_required
from utils.response import clamp_page, error, page_data, success

chat_bp = Blueprint("chat", __name__)


def _get_own_session(session_id: int):
    """
    获取属于当前用户的会话。

    :param session_id: 会话ID
    :return: ChatSession 或 None
    """
    return ChatSession.query.filter_by(id=session_id, user_id=g.current_user.id).first()


@chat_bp.get("/sessions")
@login_required
def list_sessions():
    """查询当前用户的会话列表（分页），按最后活跃时间倒序。"""
    page, size = clamp_page(request.args.get("page", 1, type=int),
                            request.args.get("size", 20, type=int),
                            default_size=20, max_size=Config.LIST_MAX_PAGE_SIZE)
    query = (ChatSession.query.filter_by(user_id=g.current_user.id)
             .order_by(ChatSession.updated_at.desc(), ChatSession.id.desc()))
    pagination = query.paginate(page=page, per_page=size, error_out=False)
    return success(page_data([s.to_dict() for s in pagination.items],
                             pagination.total, page, size))


@chat_bp.post("/sessions")
@login_required
def create_session():
    """新建会话。"""
    session = ChatSession(user_id=g.current_user.id, title="新对话")
    db.session.add(session)
    db.session.commit()
    return success(session.to_dict())


@chat_bp.delete("/sessions/<int:session_id>")
@login_required
def delete_session(session_id):
    """删除会话及其消息；生成中的会话先停止生成，不删除生成中的消息。"""
    session = _get_own_session(session_id)
    if session is None:
        return error("会话不存在")
    # T07c：生成中的会话不能直接删除，否则生成线程结束后会写出孤儿消息或覆盖状态。
    if ChatGenerationRegistry.is_generating(session_id):
        return error("该会话正在生成回答，请先停止生成或等待完成后再删除")
    # T21：先收集语音文件路径，删除消息（级联）后再清理磁盘文件，避免留下孤儿语音。
    audio_paths = [m.audio_path for m in session.messages if m.audio_path]
    db.session.delete(session)
    db.session.commit()
    for path in audio_paths:
        VoiceService.delete_audio_file(path)
    return success(msg="删除成功")


@chat_bp.post("/sessions/<int:session_id>/cancel")
@login_required
def cancel_generation(session_id):
    """
    停止当前会话的生成：置位取消标记，并立即把 generating 消息落为 cancelled。

    生成线程可能正阻塞在模型调用上，无法被强杀；它会在此后的 token 边界看到
    标记并停止，最终状态仍是 cancelled，不会被覆盖成 completed。
    """
    session = _get_own_session(session_id)
    if session is None:
        return error("会话不存在")
    if not ChatGenerationRegistry.cancel(session_id):
        return success(msg="当前没有正在生成的回答")
    generation = ChatGenerationRegistry.get(session_id)
    if generation is not None and generation.message_id:
        msg = db.session.get(ChatMessage, generation.message_id)
        if msg is not None and msg.status == ChatMessage.STATUS_GENERATING:
            msg.status = ChatMessage.STATUS_CANCELLED
            msg.error_msg = "用户已取消"
            db.session.commit()
    return success(msg="已停止生成")


@chat_bp.get("/sessions/<int:session_id>/messages")
@login_required
def list_messages(session_id):
    """
    分页查询会话消息（按 id 正序返回当前页；page 从最新一页起算）。

    进程崩溃/重启后可能残留 status=generating 的消息；单进程服务下，只有当前进程
    注册表里的消息才是真正生成中，其余 generating 消息按 failed 归一化，刷新即恢复
    真实状态，不会永远显示“生成中”。
    """
    session = _get_own_session(session_id)
    if session is None:
        return error("会话不存在")
    page, size = clamp_page(request.args.get("page", 1, type=int),
                            request.args.get("size", 50, type=int),
                            default_size=50, max_size=Config.LIST_MAX_PAGE_SIZE)
    # 倒序取页后反转，保证前端按时间正序展示，同时最新消息落在第 1 页。
    pagination = (ChatMessage.query.filter_by(session_id=session_id)
                  .order_by(ChatMessage.id.desc())
                  .paginate(page=page, per_page=size, error_out=False))
    rows = list(reversed(pagination.items))
    active_ids = ChatGenerationRegistry.active_ids()
    changed = False
    for row in rows:
        if (row.role == "assistant"
                and row.status == ChatMessage.STATUS_GENERATING
                and (session_id, row.id) not in active_ids):
            row.status = ChatMessage.STATUS_FAILED
            row.error_msg = "生成被中断，请重新提问"
            changed = True
    if changed:
        db.session.commit()
    return success(page_data([m.to_dict() for m in rows],
                             pagination.total, page, size))


@chat_bp.post("/ask")
@login_required
def ask():
    """
    流式提问，返回 text/event-stream。
    请求体：{"session_id":1, "question":"...", "kb_id":可选}
    """
    body = request.get_json(silent=True) or {}
    question = (body.get("question") or "").strip()
    if not question:
        return error("问题不能为空")
    if len(question) > 1000:
        return error("问题不能超过 1000 字")

    session = _get_own_session(body.get("session_id") or 0)
    if session is None:
        return error("会话不存在")

    # T07c：同会话并发限制，快速失败；生成器里的 acquire 仍是权威锁。
    if ChatGenerationRegistry.is_generating(session.id):
        return error("该会话正在生成回答，请稍候")

    generator = AgentService.stream_answer(session.id, question, body.get("kb_id") or None)
    return Response(
        stream_with_context(generator),
        mimetype="text/event-stream",
        # 禁止缓存和代理缓冲，保证逐字推送
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
