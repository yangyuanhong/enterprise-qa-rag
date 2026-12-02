"""WeChat-only context engine for the local Ollama 4096-token served window.

Ollama serves ``n_ctx=4096`` but reserves half for generation, so the effective input
limit is about 2050 tokens. Hermes' model metadata reports the GGUF's 262144-token
advertised window and therefore never compacts in time. This engine's
``select_context`` replaces only the *request* view: it keeps the persisted transcript
untouched (the sanctioned context-engine contract) while fitting the current request.

It is selected globally via ``context.engine: wechat-context`` but returns None unless
the assembled system prompt names ``Platform: weixin``, so CLI and other platform
requests are unchanged.
"""
from __future__ import annotations

import logging
import os
import re

from agent.context_compressor import ContextCompressor

from .budget import DEFAULT_INPUT_TOKENS, compact_copy

logger = logging.getLogger(__name__)
_WEIXIN_PLATFORM_LINE = re.compile(r"(?m)^Platform:[ \t]*weixin[ \t]*$")


def _compressor_kwargs() -> dict:
    """Mirror the configured built-in compressor for non-WeChat sessions."""
    try:
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly().get("compression") or {}
        return {
            "threshold_percent": float(cfg.get("threshold", 0.50)),
            "protect_first_n": int(cfg.get("protect_first_n", 3)),
            "protect_last_n": int(cfg.get("protect_last_n", 20)),
            "summary_target_ratio": float(cfg.get("target_ratio", 0.20)),
            "threshold_tokens_cap": cfg.get("threshold_tokens"),
            "proactive_prune_tokens": int(cfg.get("proactive_prune_tokens", 0) or 0),
            "min_tail_user_messages": int(cfg.get("min_tail_user_messages", 1)),
        }
    except Exception:  # noqa: BLE001 - plugin must still load with a partial config
        return {}


class WeChatContextEngine(ContextCompressor):
    """Compact only WeChat requests; inherit normal compression everywhere else."""

    def __init__(self) -> None:
        # Mirror the host's compressor policy so non-WeChat sessions keep their settings.
        super().__init__(model="local-ollama", provider="custom", **_compressor_kwargs())

    @property
    def name(self) -> str:
        return "wechat-context"

    def select_context(self, request_messages, *, conversation_messages=None,
                       incoming_message=None, budget_tokens=0):
        messages = request_messages if isinstance(request_messages, list) else []
        system = next((str(m.get("content") or "") for m in messages
                       if isinstance(m, dict)
                       and str(m.get("role") or "").lower() in {"system", "developer"}), "")
        if not _WEIXIN_PLATFORM_LINE.search(system):
            return None
        tool_tokens = int(os.getenv("KB_BRIDGE_TOOL_TOKENS", "966"))
        compacted, stats = compact_copy(
            messages, tool_tokens=tool_tokens,
            max_input_tokens=int(os.getenv("KB_BRIDGE_INPUT_TOKENS", str(DEFAULT_INPUT_TOKENS))))
        logger.info(
            "weixin-context: budget=%s tools=%s before=%s after=%s trimmed=%s fits=%s",
            stats["budget"], stats["tool_tokens"], stats["before"],
            stats["after"], stats["trimmed"], stats["fits"])
        if not stats["fits"]:
            logger.warning("weixin-context: request still exceeds the local input budget")
        return compacted


def register_context_engine(ctx):
    ctx.register_context_engine(WeChatContextEngine())
