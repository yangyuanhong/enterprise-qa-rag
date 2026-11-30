"""
认证接口：登录、获取个人信息、修改密码
"""
from flask import Blueprint, current_app, g, request

from config import Config
from extensions import db
from services.auth_service import AuthService
from services.login_limiter import login_limiter
from utils.decorators import login_required
from utils.response import error, success

auth_bp = Blueprint("auth", __name__)


@auth_bp.post("/login")
def login():
    """
    用户登录。

    请求体：{"username": "admin", "password": "123456"}
    返回：{"token": "...", "user": {...}}

    防暴力破解：按账号和来源 IP 计数，窗口内连续失败达到上限后短时锁定（T13）。
    """
    body = request.get_json(silent=True) or {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    if not username or not password:
        return error("请输入用户名和密码")

    ip = request.remote_addr or "unknown"
    user_key = f"user:{username}"
    ip_key = f"ip:{ip}"

    # 先检查账号或来源 IP 是否处于锁定期，锁定期内不校验密码，避免继续被猜。
    user_wait = login_limiter.retry_after(user_key)
    ip_wait = login_limiter.retry_after(ip_key)
    wait = user_wait or ip_wait
    if wait:
        current_app.logger.warning(
            "登录被锁定 username=%r ip=%r retry_after=%s", username, ip, wait)
        return error(f"登录失败次数过多，请 {wait} 秒后再试", code=429, http_status=429)

    user, err = AuthService.login(username, password)
    if err:
        login_limiter.record_failure(user_key)
        login_limiter.record_failure(ip_key)
        current_app.logger.warning("登录失败 username=%r ip=%r", username, ip)
        return error(err)

    login_limiter.record_success(user_key)
    login_limiter.record_success(ip_key)
    return success({"token": AuthService.create_token(user), "user": user.to_dict()}, "登录成功")


@auth_bp.get("/profile")
@login_required
def profile():
    """获取当前登录用户信息。"""
    return success(g.current_user.to_dict())


@auth_bp.put("/password")
@login_required
def change_password():
    """
    修改自己的密码。

    请求体：{"old_password": "...", "new_password": "..."}
    """
    body = request.get_json(silent=True) or {}
    old_pwd = body.get("old_password") or ""
    new_pwd = body.get("new_password") or ""
    user = g.current_user

    ok, _needs_migration = AuthService.verify_password(user, old_pwd)
    if not ok:
        return error("原密码错误")
    if len(new_pwd) < 6:
        return error("新密码长度不能少于 6 位")
    if Config.is_production() and AuthService.is_default_password(new_pwd):
        return error("生产环境不允许使用默认密码，请设置更强的密码")

    user.password = AuthService.hash_password(new_pwd)
    # T13：修改密码后让所有旧 token 失效，需要重新登录。
    user.token_version = (user.token_version or 0) + 1
    db.session.commit()
    return success(msg="密码修改成功，请重新登录")
