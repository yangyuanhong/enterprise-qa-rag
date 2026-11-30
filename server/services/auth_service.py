"""
认证服务：PBKDF2 专用密码哈希、旧 MD5 兼容与透明迁移、登录校验、JWT 生成与解析。
"""
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from flask import current_app

from config import Config
from models import User

# 专用密码哈希参数：PBKDF2-HMAC-SHA256，随机盐，迭代次数足够抵御暴力破解。
PBKDF2_ALGORITHM = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 260_000

# 已知默认/弱口令。生产环境拒绝用这些口令登录或重置，避免个人知识库用弱口令暴露。
_DEFAULT_PASSWORDS = frozenset({
    "123456", "12345678", "123456789", "password", "admin", "admin123",
})


class PasswordHasher:
    """专用密码哈希，格式 ``pbkdf2_sha256$iterations$salt$hash``。"""

    @staticmethod
    def hash(raw_password: str) -> str:
        """用随机盐计算 PBKDF2-HMAC-SHA256，返回可持久化的哈希串。"""
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac(
            "sha256", raw_password.encode("utf-8"), salt.encode("ascii"),
            PBKDF2_ITERATIONS).hex()
        return f"{PBKDF2_ALGORITHM}${PBKDF2_ITERATIONS}${salt}${digest}"

    @staticmethod
    def verify(raw_password: str, stored: str) -> bool:
        """校验 PBKDF2 哈希；格式不对或算法不符返回 False。"""
        try:
            algorithm, iterations, salt, digest = (stored or "").split("$")
            if algorithm != PBKDF2_ALGORITHM:
                return False
            candidate = hashlib.pbkdf2_hmac(
                "sha256", raw_password.encode("utf-8"), salt.encode("ascii"),
                int(iterations)).hex()
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(candidate, digest)


class AuthService:
    """认证相关的静态方法集合。"""

    @staticmethod
    def md5(raw_password: str) -> str:
        """
        旧版 MD5 哈希（仅用于兼容历史数据与离线测试创建旧账户）。

        注意：新密码一律使用 :meth:`hash_password`；本方法仅保留给迁移兼容，
        不要在业务里再用于保存新密码。
        """
        return hashlib.md5(raw_password.encode("utf-8")).hexdigest()

    @staticmethod
    def hash_password(raw_password: str) -> str:
        """新密码专用哈希：PBKDF2-HMAC-SHA256。"""
        return PasswordHasher.hash(raw_password)

    @staticmethod
    def _is_legacy_md5(stored: str) -> bool:
        """判断存储值是否为旧版 32 位小写十六进制 MD5。"""
        value = stored or ""
        return len(value) == 32 and all(c in "0123456789abcdef" for c in value)

    @staticmethod
    def verify_password(user: User, raw_password: str) -> tuple[bool, bool]:
        """
        校验用户密码。

        :return: ``(是否通过, 是否需要迁移)``；旧 MD5 校验通过时 ``需要迁移=True``。
        """
        stored = user.password or ""
        if PasswordHasher.verify(raw_password, stored):
            return True, False
        if AuthService._is_legacy_md5(stored) and AuthService.md5(raw_password) == stored:
            return True, True
        return False, False

    @staticmethod
    def is_default_password(raw_password: str) -> bool:
        """是否为已知默认/弱口令。"""
        return (raw_password or "") in _DEFAULT_PASSWORDS

    @staticmethod
    def login(username: str, password: str):
        """
        校验用户名和密码；旧 MD5 账户首次登录时透明迁移为 PBKDF2 哈希。

        :param username: 账号
        :param password: 明文密码
        :return: (User, None) 成功；(None, 错误信息) 失败
        """
        user = User.query.filter_by(username=username).first()
        ok, needs_migration = AuthService.verify_password(user, password) if user else (False, False)
        if not ok:
            return None, "用户名或密码错误"
        if Config.is_production() and AuthService.is_default_password(password):
            # 防御性保护：生产环境禁止用已知默认口令登录，要求先修改密码。
            return None, "生产环境禁止使用默认密码登录，请先通过管理员修改密码"
        if needs_migration:
            user.password = AuthService.hash_password(password)
            from extensions import db
            db.session.commit()
        if user.status != 1:
            return None, "账号已被禁用，请联系管理员"
        return user, None

    @staticmethod
    def create_token(user: User) -> str:
        """
        为用户生成 JWT，载荷中包含用户ID、角色、令牌版本和过期时间。
        eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOjEsInJvbGUiOiJhZG1pbiIsInZlciI6MCwiZXhwIjoxNzYwfQ.签名
        头部（算法）            载荷（uid、role、令牌版本 ver、过期时间 exp）   用 JWT_SECRET 计算

        ``ver`` 为 ``user.token_version``，改密/重置/改角色时 +1；校验时与库中值比对，
        不一致视为已吊销（T13 JWT 主动失效）。

        :param user: 用户对象
        :return: token 字符串
        """
        expire = datetime.now(timezone.utc) + timedelta(hours=current_app.config["JWT_EXPIRE_HOURS"])
        payload = {"uid": user.id, "role": user.role,
                   "ver": user.token_version or 0, "exp": expire}
        return jwt.encode(payload, current_app.config["JWT_SECRET"], algorithm="HS256")

    @staticmethod
    def decode_token(token: str):
        """
        解析并校验 JWT。

        :param token: token 字符串
        :return: 载荷 dict: 无效时间或过期返回Node
        """
        try:
            return jwt.decode(token, current_app.config["JWT_SECRET"], algorithms=["HS256"])
        except jwt.PyJWTError:
            return None
