"""T13 安全加固离线检查：登录限流、JWT 主动失效、模型配置密钥与校验。

Covers:
* 登录防暴力破解：按账号与来源 IP 计数，窗口内连续失败后短时锁定，成功登录重置计数；
* JWT 主动失效：token 携带 ver（token_version），改密/重置/改角色后 +1，旧 token 失效，
  旧 token（无 ver）按版本 0 兼容；
* 模型配置密钥：生产环境保存中转站配置强制单独 MODEL_SETTINGS_SECRET，旧 JWT_SECRET
  派生密钥的加密文件透明升级；prepare_settings 的 URL 校验、Key 保留与解密失败用例。

全部使用内存 SQLite、临时加密文件和 mock，不连接 MySQL、Chroma、Ollama，也不读写
真实的 server/model-provider.enc。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t13_security_hardening -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import jwt as pyjwt
from cryptography.fernet import InvalidToken
from flask import Flask

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.auth import auth_bp  # noqa: E402
from api.user import user_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import User  # noqa: E402
from services import model_provider  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.login_limiter import LoginRateLimiter, login_limiter  # noqa: E402


class LoginRateLimiterTests(unittest.TestCase):
    """纯单元：登录限流器计数、锁定、剪枝与 key 隔离。"""

    def test_lockout_after_max_failures(self) -> None:
        limiter = LoginRateLimiter()
        with patch.object(Config, "LOGIN_MAX_FAILURES", 3), \
                patch.object(Config, "LOGIN_WINDOW_SECONDS", 60), \
                patch.object(Config, "LOGIN_LOCKOUT_SECONDS", 120):
            self.assertIsNone(limiter.retry_after("user:a"))
            limiter.record_failure("user:a")
            limiter.record_failure("user:a")
            self.assertIsNone(limiter.retry_after("user:a"))
            limiter.record_failure("user:a")  # 第 3 次触发锁定
            wait = limiter.retry_after("user:a")
            self.assertIsNotNone(wait)
            self.assertGreater(wait, 0)

    def test_success_clears_failures(self) -> None:
        limiter = LoginRateLimiter()
        with patch.object(Config, "LOGIN_MAX_FAILURES", 3), \
                patch.object(Config, "LOGIN_WINDOW_SECONDS", 60), \
                patch.object(Config, "LOGIN_LOCKOUT_SECONDS", 120):
            limiter.record_failure("k")
            limiter.record_failure("k")
            limiter.record_success("k")
            limiter.record_failure("k")
            limiter.record_failure("k")
            self.assertIsNone(limiter.retry_after("k"))  # 未达到上限，不锁定

    def test_keys_are_independent(self) -> None:
        limiter = LoginRateLimiter()
        with patch.object(Config, "LOGIN_MAX_FAILURES", 2), \
                patch.object(Config, "LOGIN_WINDOW_SECONDS", 60), \
                patch.object(Config, "LOGIN_LOCKOUT_SECONDS", 120):
            limiter.record_failure("user:a")
            limiter.record_failure("user:a")
            self.assertIsNotNone(limiter.retry_after("user:a"))
            self.assertIsNone(limiter.retry_after("user:b"))

    def test_failures_outside_window_are_pruned(self) -> None:
        limiter = LoginRateLimiter()
        with patch.object(Config, "LOGIN_MAX_FAILURES", 3), \
                patch.object(Config, "LOGIN_WINDOW_SECONDS", 10), \
                patch.object(Config, "LOGIN_LOCKOUT_SECONDS", 120), \
                patch.object(LoginRateLimiter, "_now", return_value=100.0):
            limiter.record_failure("k")
            limiter.record_failure("k")
        with patch.object(Config, "LOGIN_MAX_FAILURES", 3), \
                patch.object(Config, "LOGIN_WINDOW_SECONDS", 10), \
                patch.object(Config, "LOGIN_LOCKOUT_SECONDS", 120), \
                patch.object(LoginRateLimiter, "_now", return_value=120.0):
            # 窗口外的旧失败被剪枝，重新计数不会触发锁定。
            limiter.record_failure("k")
            self.assertIsNone(limiter.retry_after("k"))


class T13AppBase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t13-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.app.register_blueprint(auth_bp, url_prefix="/api/auth")
        self.app.register_blueprint(user_bp, url_prefix="/api/users")
        self.client = self.app.test_client()
        # 清空登录限流单例状态，避免跨测试污染。
        login_limiter._failures.clear()
        login_limiter._locked_until.clear()

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make_user(self, username: str, password: str, role: str = "user") -> User:
        user = User(username=username, password=AuthService.hash_password(password),
                    nickname=username, role=role, status=1)
        db.session.add(user)
        db.session.commit()
        return user

    def headers_for(self, user: User) -> dict:
        return {"Authorization": f"Bearer {AuthService.create_token(user)}"}


class LoginApiTests(T13AppBase):
    def test_lockout_after_repeated_failures(self) -> None:
        self.make_user("victim", "CorrectPass123")
        with patch.object(Config, "LOGIN_MAX_FAILURES", 3), \
                patch.object(Config, "LOGIN_WINDOW_SECONDS", 60), \
                patch.object(Config, "LOGIN_LOCKOUT_SECONDS", 120):
            for _ in range(3):
                resp = self.client.post("/api/auth/login",
                                        json={"username": "victim", "password": "wrong"})
                self.assertEqual(resp.status_code, 200)
                self.assertNotEqual(resp.get_json()["code"], 0)
            # 锁定期内即使密码正确也拒绝
            resp = self.client.post("/api/auth/login",
                                    json={"username": "victim", "password": "CorrectPass123"})
            self.assertEqual(resp.status_code, 429)
            data = resp.get_json()
            self.assertEqual(data["code"], 429)
            self.assertIn("再试", data["msg"])

    def test_successful_login_resets_counter(self) -> None:
        self.make_user("reset_user", "GoodPass123")
        with patch.object(Config, "LOGIN_MAX_FAILURES", 3), \
                patch.object(Config, "LOGIN_WINDOW_SECONDS", 60), \
                patch.object(Config, "LOGIN_LOCKOUT_SECONDS", 120):
            self.client.post("/api/auth/login",
                             json={"username": "reset_user", "password": "bad"})
            self.client.post("/api/auth/login",
                             json={"username": "reset_user", "password": "bad"})
            ok = self.client.post("/api/auth/login",
                                  json={"username": "reset_user", "password": "GoodPass123"})
            self.assertEqual(ok.get_json()["code"], 0)
            # 成功重置后，再失败一次不会立即锁定
            self.client.post("/api/auth/login",
                             json={"username": "reset_user", "password": "bad"})
            again = self.client.post("/api/auth/login",
                                     json={"username": "reset_user", "password": "GoodPass123"})
            self.assertEqual(again.get_json()["code"], 0)

    def test_ip_lockout_blocks_other_usernames(self) -> None:
        self.make_user("alice", "PassAlice123")
        self.make_user("bob", "PassBob123")
        with patch.object(Config, "LOGIN_MAX_FAILURES", 2), \
                patch.object(Config, "LOGIN_WINDOW_SECONDS", 60), \
                patch.object(Config, "LOGIN_LOCKOUT_SECONDS", 120):
            for _ in range(2):
                self.client.post("/api/auth/login",
                                 json={"username": "alice", "password": "bad"},
                                 environ_overrides={"REMOTE_ADDR": "9.9.9.9"})
            # 同一 IP 上的其他账号也被锁定
            resp = self.client.post("/api/auth/login",
                                    json={"username": "bob", "password": "PassBob123"},
                                    environ_overrides={"REMOTE_ADDR": "9.9.9.9"})
            self.assertEqual(resp.status_code, 429)
            # 不同 IP 不受影响
            other = self.client.post("/api/auth/login",
                                     json={"username": "bob", "password": "PassBob123"},
                                     environ_overrides={"REMOTE_ADDR": "8.8.8.8"})
            self.assertEqual(other.get_json()["code"], 0)


class TokenVersionTests(T13AppBase):
    def test_create_token_contains_version(self) -> None:
        user = self.make_user("tv_user", "Pass123456")
        payload = AuthService.decode_token(AuthService.create_token(user))
        self.assertEqual(payload["ver"], 0)

    def test_version_mismatch_is_rejected(self) -> None:
        user = self.make_user("tv_mismatch", "Pass123456")
        token = AuthService.create_token(user)
        user.token_version = 1
        db.session.commit()
        resp = self.client.get("/api/auth/profile",
                               headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(resp.status_code, 401)
        self.assertIn("失效", resp.get_json()["msg"])

    def test_change_password_invalidates_old_token(self) -> None:
        user = self.make_user("tv_change", "OldPass123")
        token = AuthService.create_token(user)
        resp = self.client.put("/api/auth/password",
                               headers={"Authorization": f"Bearer {token}"},
                               json={"old_password": "OldPass123",
                                     "new_password": "NewPass456"})
        self.assertEqual(resp.get_json()["code"], 0)
        db.session.refresh(user)
        self.assertEqual(user.token_version, 1)
        profile = self.client.get("/api/auth/profile",
                                  headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(profile.status_code, 401)
        # 新登录的 token 可用
        new_headers = {"Authorization": f"Bearer {AuthService.create_token(user)}"}
        self.assertEqual(self.client.get("/api/auth/profile", headers=new_headers).status_code, 200)

    def test_reset_password_invalidates_target_token(self) -> None:
        admin = self.make_user("tv_admin", "AdminPass123", role="admin")
        target = self.make_user("tv_target", "TargetPass123")
        target_token = AuthService.create_token(target)
        resp = self.client.put(f"/api/users/{target.id}/reset-password",
                               headers=self.headers_for(admin))
        self.assertEqual(resp.get_json()["code"], 0)
        db.session.refresh(target)
        self.assertEqual(target.token_version, 1)
        profile = self.client.get("/api/auth/profile",
                                  headers={"Authorization": f"Bearer {target_token}"})
        self.assertEqual(profile.status_code, 401)

    def test_role_change_invalidates_target_token(self) -> None:
        admin = self.make_user("tv_admin2", "AdminPass123", role="admin")
        target = self.make_user("tv_target2", "TargetPass123")
        target_token = AuthService.create_token(target)
        resp = self.client.put(f"/api/users/{target.id}",
                               headers=self.headers_for(admin), json={"role": "admin"})
        self.assertEqual(resp.get_json()["code"], 0)
        db.session.refresh(target)
        self.assertEqual(target.role, "admin")
        self.assertEqual(target.token_version, 1)
        profile = self.client.get("/api/auth/profile",
                                  headers={"Authorization": f"Bearer {target_token}"})
        self.assertEqual(profile.status_code, 401)

    def test_legacy_token_without_version_treated_as_zero(self) -> None:
        user = self.make_user("tv_legacy", "Pass123456")
        # 手工构造无 ver 字段的旧 token（升级前签发）
        legacy = pyjwt.encode(
            {"uid": user.id, "role": user.role,
             "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
            self.app.config["JWT_SECRET"], algorithm="HS256")
        resp = self.client.get("/api/auth/profile",
                               headers={"Authorization": f"Bearer {legacy}"})
        self.assertEqual(resp.status_code, 200)  # 版本 0 仍有效
        user.token_version = 1
        db.session.commit()
        resp2 = self.client.get("/api/auth/profile",
                                headers={"Authorization": f"Bearer {legacy}"})
        self.assertEqual(resp2.status_code, 401)


class ModelSettingsTests(unittest.TestCase):
    """纯函数 + 临时加密文件，绝不读写真实 server/model-provider.enc。"""

    LEGACY_JWT = "legacy-jwt-secret-0123456789abcdef"

    def setUp(self) -> None:
        runtime_root = SERVER_DIR / "tests" / ".runtime"
        runtime_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=runtime_root)
        self.tmp_path = Path(self.tmp.name) / "model-provider.enc"
        self.addCleanup(self.tmp.cleanup)
        self.patcher = patch.object(model_provider, "settings_path",
                                    return_value=self.tmp_path)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def _legacy_env(self, jwt_secret: str | None = None):
        return patch.object(Config, "JWT_SECRET", jwt_secret or self.LEGACY_JWT)

    def test_prepare_settings_rejects_invalid_urls(self) -> None:
        prev = {"provider": "ollama", "base_url": "", "model": "", "api_key": ""}
        bad = [
            {"provider": "openai", "base_url": "http://x.com/v1", "model": "m", "api_key": "k"},
            {"provider": "openai", "base_url": "https://", "model": "m", "api_key": "k"},
            {"provider": "openai", "base_url": "https://user@x.com/v1", "model": "m", "api_key": "k"},
            {"provider": "openai", "base_url": "https://x.com/v1?k=v", "model": "m", "api_key": "k"},
            {"provider": "openai", "base_url": "https://x.com/v1#f", "model": "m", "api_key": "k"},
            {"provider": "openai", "base_url": "https://x.com\\v1", "model": "m", "api_key": "k"},
            {"provider": "openai", "base_url": "https://x.com /v1", "model": "m", "api_key": "k"},
            {"provider": "openai", "base_url": "https://x.com/v1", "model": "m", "api_key": "k\x00"},
        ]
        for body in bad:
            with self.assertRaises(ValueError, msg=repr(body)):
                model_provider.prepare_settings(body, prev)

    def test_prepare_settings_accepts_https_and_strips_slash(self) -> None:
        prev = {"provider": "ollama", "base_url": "", "model": "", "api_key": ""}
        out = model_provider.prepare_settings(
            {"provider": "openai", "base_url": "https://api.example.com/v1/",
             "model": "gpt", "api_key": "sk-123"}, prev)
        self.assertEqual(out["base_url"], "https://api.example.com/v1")
        self.assertEqual(out["api_key"], "sk-123")

    def test_prepare_settings_preserves_api_key_when_url_unchanged(self) -> None:
        prev = {"provider": "openai", "base_url": "https://api.example.com/v1",
                "model": "gpt", "api_key": "sk-secret"}
        out = model_provider.prepare_settings(
            {"provider": "openai", "base_url": "https://api.example.com/v1",
             "model": "gpt", "api_key": ""}, prev)
        self.assertEqual(out["api_key"], "sk-secret")

    def test_prepare_settings_requires_key_when_url_changed(self) -> None:
        prev = {"provider": "openai", "base_url": "https://a.com/v1",
                "model": "gpt", "api_key": "sk-old"}
        with self.assertRaises(ValueError):
            model_provider.prepare_settings(
                {"provider": "openai", "base_url": "https://b.com/v1",
                 "model": "gpt", "api_key": ""}, prev)

    def test_load_settings_decrypt_failure(self) -> None:
        secret_a = "a" * 40
        with patch.object(Config, "MODEL_SETTINGS_SECRET", secret_a), \
                self._legacy_env(), patch.object(Config, "APP_ENV", "development"):
            model_provider.save_settings(
                {"provider": "openai", "base_url": "https://x.com/v1",
                 "model": "m", "api_key": "k"})
        with patch.object(Config, "MODEL_SETTINGS_SECRET", "b" * 40), \
                self._legacy_env(), patch.object(Config, "APP_ENV", "development"):
            with self.assertRaises(InvalidToken):
                model_provider.load_settings()

    def test_load_settings_migrates_legacy_jwt_key(self) -> None:
        new_secret = "new-model-secret-0123456789abcdef"
        # 旧版：未设置 MODEL_SETTINGS_SECRET，文件用 JWT_SECRET 派生密钥加密。
        with patch.object(Config, "MODEL_SETTINGS_SECRET", ""), \
                self._legacy_env(), patch.object(Config, "APP_ENV", "development"):
            model_provider.save_settings(
                {"provider": "openai", "base_url": "https://x.com/v1",
                 "model": "m", "api_key": "sk-legacy"})
        # 升级：设置独立密钥后读取，透明重写为独立密钥。
        with patch.object(Config, "MODEL_SETTINGS_SECRET", new_secret), \
                self._legacy_env(), patch.object(Config, "APP_ENV", "production"):
            self.assertEqual(model_provider.load_settings()["api_key"], "sk-legacy")
        # 文件已被重写：只有新密钥能解密。
        with patch.object(Config, "MODEL_SETTINGS_SECRET", new_secret), \
                self._legacy_env(), patch.object(Config, "APP_ENV", "production"):
            self.assertEqual(model_provider.load_settings()["api_key"], "sk-legacy")

    def test_cipher_production_requires_dedicated_secret(self) -> None:
        with patch.object(Config, "MODEL_SETTINGS_SECRET", ""), \
                self._legacy_env(), patch.object(Config, "APP_ENV", "production"):
            with self.assertRaises(ValueError):
                model_provider.cipher()

    def test_cipher_rejects_weak_secret(self) -> None:
        with patch.object(Config, "MODEL_SETTINGS_SECRET", "short"), \
                patch.object(Config, "JWT_SECRET", "dev-secret"), \
                patch.object(Config, "APP_ENV", "development"):
            with self.assertRaises(ValueError):
                model_provider.cipher()


if __name__ == "__main__":
    unittest.main(verbosity=2)
