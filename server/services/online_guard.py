"""
线上模型外发守卫：按知识库禁止把原文片段和对话历史发送给 OpenAI 兼容中转站。

背景：切到 openai 提供方后，检索到的原文片段和对话历史都会发给第三方中转站。
对于标注为“禁止线上处理”的知识库，需要在外发前拦截，避免敏感资料离开本机。

边界：
* 只拦截真正会把内容发给线上模型（openai）的问答；本地 Ollama 不受影响。
* 守卫放在 ``AgentService.stream_answer`` 最前面，在读取历史、检索原文、构建模型
  之前执行，因此“上下文（原文片段）”和“历史（对话消息）”都不会被外发。
* 检索范围 ``kb_id`` 为 None 表示全部知识库：只要其中任一知识库禁止线上处理就拦截。
* 默认 ``allow_online=True``，保持原有行为；只有显式把知识库设为禁止才生效。
"""
from __future__ import annotations

import logging

from extensions import db
from models import KnowledgeBase

logger = logging.getLogger(__name__)


class OnlineGuard:
    """按知识库范围判断是否允许调用线上模型。"""

    @staticmethod
    def provider_is_online(settings: dict) -> bool:
        """当前模型服务是否为线上中转站。"""
        return bool(settings) and settings.get("provider") == "openai"

    @classmethod
    def blocks_scope(cls, kb_id: int | None) -> bool:
        """
        返回该检索范围是否包含禁止线上处理的知识库。

        :param kb_id: 限定知识库，None 表示全部知识库
        """
        if kb_id is not None:
            kb = db.session.get(KnowledgeBase, kb_id)
            return kb is not None and not kb.allow_online
        return db.session.query(
            KnowledgeBase.query.filter_by(allow_online=False).exists()
        ).scalar()

    @classmethod
    def check(cls, kb_id: int | None, settings: dict | None = None) -> str | None:
        """
        返回禁止外发的原因字符串；允许时返回 None。

        调用方可在未提供 settings 时由本方法读取模型配置；读取失败按“非线上”
        处理，不因此阻断本地问答。
        """
        if settings is None:
            try:
                from services.model_provider import load_settings
                settings = load_settings()
            except Exception as exc:  # noqa: BLE001 配置读取失败时不拦截本地问答
                logger.warning("读取模型配置失败，跳过线上外发校验：%s", exc)
                return None
        if not cls.provider_is_online(settings):
            return None
        if cls.blocks_scope(kb_id):
            return "该知识库禁止将内容发送到线上模型，请改用本地模型或关闭该知识库的线上限制"
        return None
