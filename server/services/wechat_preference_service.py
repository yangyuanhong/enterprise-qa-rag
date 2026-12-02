"""T22：微信持久偏好服务。

只允许三类显式偏好：用户名字、回复语言、回复格式。身份和会话范围由服务端根据
集成凭据和可信网关请求计算；请求体里的 ``user_id``/``username``/``client_name``
等账号覆盖字段一律忽略，模型无法指定另一个集成安装或项目账号。``account_id``
是可信网关注入的 WeChat bot 账号命名空间，和 sender/chat 一样只由持有集成 token
的桥接进程填写。

本服务不读写聊天内容、附件、文档片段或 profile 历史，也不提供自由文本记忆。
"""
from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from datetime import datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from extensions import db
from models import WechatPreference
from services.integration_auth import IntegrationPrincipal
from services.integration_service import IntegrationError

logger = logging.getLogger(__name__)

ALLOWED_KEYS = ("name", "reply_language", "reply_format")
ALLOWED_CHAT_TYPES = frozenset({"dm", "group", "thread", "channel"})
MAX_IDENTIFIER_CHARS = 128
MAX_NAME_CHARS = 40
MAX_VALUE_CHARS = 64

# 只接受可见、非空白的标识；真正的隔离靠服务端哈希，不靠客户端格式猜测。
_IDENTIFIER_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{1,%d}$" % MAX_IDENTIFIER_CHARS)

# 有界的语言/格式别名表；未列出的值一律拒绝，避免把任意文本写进数据库。
_LANGUAGE_ALIASES = {
    "zh": "zh", "zh-cn": "zh", "zh_cn": "zh", "chinese": "zh", "mandarin": "zh",
    "中文": "zh", "简体中文": "zh", "汉语": "zh", "普通话": "zh", "华语": "zh",
    "en": "en", "en-us": "en", "en_us": "en", "english": "en", "英文": "en", "英语": "en",
    "ja": "ja", "jp": "ja", "japanese": "ja", "日文": "ja", "日语": "ja",
    "ko": "ko", "kr": "ko", "korean": "ko", "韩文": "ko", "韩语": "ko",
    "fr": "fr", "french": "fr", "法文": "fr", "法语": "fr",
    "de": "de", "german": "de", "德文": "de", "德语": "de",
    "es": "es", "spanish": "es", "西班牙文": "es", "西班牙语": "es",
}
_FORMAT_ALIASES = {
    "markdown": "markdown", "md": "markdown",
    "plain": "plain", "plain text": "plain", "纯文本": "plain", "纯文字": "plain",
    "普通文本": "plain",
    "concise": "concise", "brief": "concise", "简洁": "concise", "简短": "concise",
    "精简": "concise",
    "detailed": "detailed", "详细": "detailed", "详尽": "detailed",
    "bullet": "bullet", "bullets": "bullet", "bullet points": "bullet",
    "列表": "bullet", "条列": "bullet", "要点": "bullet", "要点列表": "bullet",
    "项目符号": "bullet",
}

_PREF_LABELS = {
    "name": "名字",
    "reply_language": "回复语言",
    "reply_format": "回复格式",
}


def preference_label(key: str) -> str:
    """供 API 响应和本地命令回复使用的固定中文标签。"""
    return _PREF_LABELS.get(key, key)


def _clean_text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise IntegrationError(f"{field} 必须是字符串", "invalid_request")
    text = unicodedata.normalize("NFC", value.strip())
    if not text:
        raise IntegrationError(f"{field} 不能为空", "invalid_request")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise IntegrationError(f"{field} 不能包含换行或控制字符", "invalid_request")
    return text


def _clean_identifier(value: Any, field: str) -> str:
    text = _clean_text(value, field)
    if not _IDENTIFIER_RE.match(text):
        raise IntegrationError(f"{field} 格式非法", "invalid_request")
    return text


def _canonical_language(value: Any) -> str:
    text = _clean_text(value, "reply_language").lower()
    canonical = _LANGUAGE_ALIASES.get(text)
    if canonical is None:
        raise IntegrationError(
            "回复语言只支持 zh/en/ja/ko/fr/de/es 或其中文名称", "invalid_request")
    return canonical


def _canonical_format(value: Any) -> str:
    text = _clean_text(value, "reply_format").lower()
    canonical = _FORMAT_ALIASES.get(text)
    if canonical is None:
        raise IntegrationError(
            "回复格式只支持 plain/markdown/concise/detailed/bullet", "invalid_request")
    return canonical


def _canonical_name(value: Any) -> str:
    text = _clean_text(value, "name")
    if len(text) > MAX_NAME_CHARS:
        raise IntegrationError(f"名字最多 {MAX_NAME_CHARS} 个字符", "invalid_request")
    allowed_punctuation = frozenset(" .·-_'’")
    if not all(ch.isalnum() or ch in allowed_punctuation for ch in text):
        raise IntegrationError("名字只能包含文字、数字、空格和 .·-_'’", "invalid_request")
    if not any(ch.isalnum() for ch in text):
        raise IntegrationError("名字必须包含文字或数字", "invalid_request")
    return text


def _canonical_key(value: Any) -> str:
    if not isinstance(value, str):
        raise IntegrationError("key 必须是字符串", "invalid_request")
    key = value.strip()
    if key not in ALLOWED_KEYS:
        raise IntegrationError(
            "只支持 name/reply_language/reply_format", "invalid_request")
    return key


def canonical_preference(key: Any, value: Any) -> tuple[str, str]:
    """校验并规范化一个允许的偏好；不通过时抛 ``invalid_request``。"""
    cleaned_key = _canonical_key(key)
    if cleaned_key == "name":
        return cleaned_key, _canonical_name(value)
    if cleaned_key == "reply_language":
        return cleaned_key, _canonical_language(value)
    return cleaned_key, _canonical_format(value)


def _subject(principal: IntegrationPrincipal, raw_identity: Any) -> dict:
    """从服务端凭据 + 可信网关身份派生隔离键；忽略请求中的身份覆盖字段。"""
    if not isinstance(raw_identity, dict):
        raise IntegrationError("identity 必须是对象", "invalid_request")
    sender_id = _clean_identifier(raw_identity.get("sender_id"), "sender_id")
    chat_id = _clean_identifier(raw_identity.get("chat_id"), "chat_id")
    chat_type = str(raw_identity.get("chat_type") or "").strip().lower()
    if chat_type not in ALLOWED_CHAT_TYPES:
        raise IntegrationError("chat_type 不支持", "invalid_request")
    account_id = str(raw_identity.get("account_id") or "").strip()
    if account_id:
        if not _IDENTIFIER_RE.match(account_id):
            raise IntegrationError("account_id 格式非法", "invalid_request")
    # DM 不按单个 chat_id 再分叉；群/线程按会话隔离，避免同一个人在多个群之间串偏好。
    scope = "dm" if chat_type == "dm" else f"{chat_type}:{chat_id}"
    # 安装/账号来自 token 绑定，WeChat bot 账号来自可信网关环境，发送者和会话范围
    # 来自可信事件；请求体里的 user_id/username/client_name 都不参与计算。
    material = "\x1f".join((
        "weixin", principal.name, str(principal.user_id), account_id, scope, sender_id))
    return {
        "client_name": principal.name,
        "subject_key": hashlib.sha256(material.encode("utf-8")).hexdigest(),
        "scope": scope,
    }


def _db_unavailable(exc: SQLAlchemyError) -> IntegrationError:
    db.session.rollback()
    logger.warning("wechat preference storage failed: %s", type(exc).__name__)
    return IntegrationError(
        "微信偏好存储不可用，请确认已执行 T22 数据库迁移", "memory_unavailable", 503)


class WechatPreferenceService:
    """三类有界偏好的查询、写入和删除；所有入口都要求已认证的集成主体。"""

    @classmethod
    def list_preferences(cls, principal: IntegrationPrincipal,
                         identity: Any) -> dict:
        subject = _subject(principal, identity)
        try:
            rows = WechatPreference.query.filter_by(
                client_name=subject["client_name"],
                subject_key=subject["subject_key"],
            ).all()
        except SQLAlchemyError as exc:
            raise _db_unavailable(exc) from exc
        by_key = {row.pref_key: row for row in rows if row.pref_key in ALLOWED_KEYS}
        return {
            "preferences": [by_key[key].to_dict() for key in ALLOWED_KEYS if key in by_key],
        }

    @classmethod
    def remember(cls, principal: IntegrationPrincipal, identity: Any,
                 key: Any, value: Any) -> dict:
        return cls._write(principal, identity, key, value, update_only=False)

    @classmethod
    def update(cls, principal: IntegrationPrincipal, identity: Any,
               key: Any, value: Any) -> dict:
        return cls._write(principal, identity, key, value, update_only=True)

    @classmethod
    def _write(cls, principal: IntegrationPrincipal, identity: Any,
               key: Any, value: Any, *, update_only: bool) -> dict:
        subject = _subject(principal, identity)
        cleaned_key, cleaned_value = canonical_preference(key, value)
        try:
            row = WechatPreference.query.filter_by(
                client_name=subject["client_name"],
                subject_key=subject["subject_key"],
                pref_key=cleaned_key,
            ).first()
            if row is None and update_only:
                raise IntegrationError(
                    f"还没有设置{preference_label(cleaned_key)}偏好", "not_found", 404)
            created = row is None
            now = datetime.now()
            if row is None:
                row = WechatPreference(
                    client_name=subject["client_name"],
                    subject_key=subject["subject_key"],
                    pref_key=cleaned_key,
                    pref_value=cleaned_value,
                    created_at=now,
                    updated_at=now,
                )
                db.session.add(row)
            else:
                row.pref_value = cleaned_value
                row.updated_at = now
            db.session.commit()
        except SQLAlchemyError as exc:
            raise _db_unavailable(exc) from exc
        return {"preference": row.to_dict(), "created": created}

    @classmethod
    def forget(cls, principal: IntegrationPrincipal, identity: Any,
               key: Any = None) -> dict:
        subject = _subject(principal, identity)
        cleaned_key = None if key in (None, "") else _canonical_key(key)
        query = WechatPreference.query.filter_by(
            client_name=subject["client_name"],
            subject_key=subject["subject_key"],
        )
        if cleaned_key is not None:
            query = query.filter_by(pref_key=cleaned_key)
        try:
            rows = query.all()
            deleted = len(rows)
            for row in rows:
                db.session.delete(row)
            db.session.commit()
        except SQLAlchemyError as exc:
            raise _db_unavailable(exc) from exc
        return {"deleted": deleted, "key": cleaned_key}
