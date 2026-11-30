"""enterprise-kb-weixin-bridge — Weixin attachment bridge plugin for Hermes.

Bridges Weixin (WeChat) incoming image/document attachments into EnterpriseQABase. The bridge is a
Hermes ``standalone`` plugin: ``register(ctx)`` subscribes the ``pre_gateway_dispatch`` hook, which
fires once per gateway-ingress ``MessageEvent`` (after the Weixin adapter's own DM/group intake gate
and before the Hermes pairing/auth ladder). See :mod:`.bridge` and ``README.md`` for the full
behaviour contract and setup guidance.
"""

from .bridge import register

__all__ = ["register"]
