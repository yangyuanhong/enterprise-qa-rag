"""T08 offline checks: dedicated password hash, legacy migration, config safety.

Covers:
* PBKDF2 专用哈希格式、加盐与校验；
* 旧 MD5 账户首次登录透明迁移为 PBKDF2，迁移后仍可登录；
* 生产环境拒绝默认密钥 / debug / 通配 Web 来源（阻止启动）；
* 生产环境拒绝默认密码登录 / 重置 / 新建；
* 维护模式阻止上传、删除、重建；
* 未捕获异常只返回通用提示，详情只进日志，不泄露内部信息。

全部使用内存 SQLite 与内存 Flask 应用，不连接 MySQL、Chroma、Ollama 或真实上传目录。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t08_security -v
"""
from __future__ import annotations

import hashlib
import unittest
from unittest.mock import patch

from flask import Flask

import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.auth import auth_bp  # noqa: E402
from api.document import document_bp  # noqa: E402
from api.user import user_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import User  # noqa: E402
from services.auth_service import AuthService, PasswordHasher  # noqa: E402


class T08AppBase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t08-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.app.register_blueprint(auth_bp, url_prefix="/api/auth")
        self.app.register_blueprint(user_bp, url_prefix="/api/users")
        self.app.register_blueprint(document_bp, url_prefix="/api/documents")
        self.client = self.app.test_client()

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

    def admin_headers(self) -> dict:
        admin = User.query.filter_by(username="t08_admin").first()
        if admin is None:
            admin = self.make_user("t08_admin", "StrongPass123", role="admin")
        token = AuthService.create_token(admin)
        return {"Authorization": f"Bearer {token}"}


class PasswordHashTests(T08AppBase):
    def test_hash_format_and_verify(self) -> None:
        stored = AuthService.hash_password("secret-密码")
        self.assertTrue(stored.startswith("pbkdf2_sha256$"), stored[:20])
        self.assertNotIn("secret-密码", stored)
        self.assertTrue(PasswordHasher.verify("secret-密码", stored))
        self.assertFalse(PasswordHasher.verify("wrong", stored))

    def test_hash_is_salted(self) -> None:
        a = AuthService.hash_password("same-password")
        b = AuthService.hash_password("same-password")
        self.assertNotEqual(a, b)
        self.assertTrue(PasswordHasher.verify("same-password", a))
        self.assertTrue(PasswordHasher.verify("same-password", b))

    def test_md5_kept_for_compat(self) -> None:
        # 保留旧辅助函数，离线测试与历史数据仍可用。
        self.assertEqual(AuthService.md5("x"),
                         hashlib.md5(b"x").hexdigest())

    def test_legacy_verify_requests_migration(self) -> None:
        user = User(username="legacy", password=AuthService.md5("old-pass"),
                    nickname="", role="user", status=1)
        db.session.add(user)
        db.session.commit()
        ok, migrate = AuthService.verify_password(user, "old-pass")
        self.assertTrue(ok)
        self.assertTrue(migrate)
        ok2, migrate2 = AuthService.verify_password(user, "nope")
        self.assertFalse(ok2)
        self.assertFalse(migrate2)

    def test_pbkdf2_verify_no_migration(self) -> None:
        user = self.make_user("modern", "modern-pass")
        ok, migrate = AuthService.verify_password(user, "modern-pass")
        self.assertTrue(ok)
        self.assertFalse(migrate)

    def test_legacy_login_transparent_migration(self) -> None:
        user = User(username="old_user", password=AuthService.md5("legacy123"),
                    nickname="", role="user", status=1)
        db.session.add(user)
        db.session.commit()
        got, err = AuthService.login("old_user", "legacy123")
        self.assertIsNone(err)
        self.assertEqual(got.id, user.id)
        self.assertTrue(user.password.startswith("pbkdf2_sha256$"),
                        "登录后应透明迁移为 PBKDF2")
        # 迁移后旧密码仍能登录，错误密码仍被拒绝。
        again, err2 = AuthService.login("old_user", "legacy123")
        self.assertIsNone(err2)
        self.assertEqual(again.id, user.id)
        self.assertEqual(AuthService.login("old_user", "bad"), (None, "用户名或密码错误"))

    def test_login_default_password_blocked_in_production(self) -> None:
        self.make_user("weak_user", "123456")
        strong = self.make_user("strong_user", "StrongPass123")
        with patch.object(Config, "APP_ENV", "production"):
            got, err = AuthService.login("weak_user", "123456")
            self.assertIsNone(got)
            self.assertIn("默认密码", err)
            ok, no_err = AuthService.login("strong_user", "StrongPass123")
            self.assertIsNone(no_err)
            self.assertEqual(ok.id, strong.id)


class ConfigSecurityTests(unittest.TestCase):
    def test_web_origins_list_parsing(self) -> None:
        with patch.object(Config, "WEB_ORIGINS", " http://a , http://b "):
            self.assertEqual(Config.web_origins_list(),
                             ["http://a", "http://b"])

    def test_development_skips_validation(self) -> None:
        with patch.object(Config, "APP_ENV", "development"):
            with patch.object(Config, "JWT_SECRET", "dev-secret"):
                with patch.object(Config, "DEBUG", True):
                    with patch.object(Config, "WEB_ORIGINS", ""):
                        Config.validate_security()  # 不应抛出

    def test_production_blocks_default_secret(self) -> None:
        with patch.object(Config, "APP_ENV", "production"):
            with patch.object(Config, "JWT_SECRET", "dev-secret"):
                with patch.object(Config, "DEBUG", False):
                    with patch.object(Config, "WEB_ORIGINS", "http://localhost:5173"):
                        with self.assertRaises(ValueError):
                            Config.validate_security()

    def test_production_blocks_short_secret(self) -> None:
        with patch.object(Config, "APP_ENV", "production"):
            with patch.object(Config, "JWT_SECRET", "short"):
                with patch.object(Config, "DEBUG", False):
                    with patch.object(Config, "WEB_ORIGINS", "http://localhost:5173"):
                        with self.assertRaises(ValueError):
                            Config.validate_security()

    def test_production_blocks_debug(self) -> None:
        with patch.object(Config, "APP_ENV", "production"):
            with patch.object(Config, "JWT_SECRET", "x" * 40):
                with patch.object(Config, "DEBUG", True):
                    with patch.object(Config, "WEB_ORIGINS", "http://localhost:5173"):
                        with self.assertRaises(ValueError):
                            Config.validate_security()

    def test_production_blocks_empty_or_star_origins(self) -> None:
        secret = "x" * 40
        with patch.object(Config, "APP_ENV", "production"):
            with patch.object(Config, "JWT_SECRET", secret):
                with patch.object(Config, "DEBUG", False):
                    with patch.object(Config, "WEB_ORIGINS", ""):
                        with self.assertRaises(ValueError):
                            Config.validate_security()
                    with patch.object(Config, "WEB_ORIGINS", "*"):
                        with self.assertRaises(ValueError):
                            Config.validate_security()

    def test_production_passes_with_valid_config(self) -> None:
        with patch.object(Config, "APP_ENV", "production"):
            with patch.object(Config, "JWT_SECRET", "x" * 40):
                with patch.object(Config, "DEBUG", False):
                    with patch.object(Config, "WEB_ORIGINS", "http://localhost:5173"):
                        Config.validate_security()  # 不应抛出


class ApiSecurityTests(T08AppBase):
    def test_create_user_uses_pbkdf2(self) -> None:
        resp = self.client.post("/api/users", headers=self.admin_headers(),
                                json={"username": "new_user", "nickname": "新",
                                      "role": "user", "password": "secret123"})
        self.assertEqual(resp.status_code, 200)
        user = User.query.filter_by(username="new_user").first()
        self.assertIsNotNone(user)
        self.assertTrue(user.password.startswith("pbkdf2_sha256$"))

    def test_create_user_rejects_default_in_production(self) -> None:
        with patch.object(Config, "APP_ENV", "production"):
            resp = self.client.post("/api/users", headers=self.admin_headers(),
                                    json={"username": "weak_new", "nickname": "",
                                          "role": "user", "password": "123456"})
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertNotEqual(data["code"], 0)
            self.assertIn("默认密码", data["msg"])

    def test_reset_password_uses_pbkdf2_and_production_guard(self) -> None:
        user = self.make_user("reset_me", "old-pass123")
        with patch.object(Config, "APP_ENV", "production"):
            resp = self.client.put(f"/api/users/{user.id}/reset-password",
                                   headers=self.admin_headers())
            self.assertEqual(resp.status_code, 200)
            self.assertIn("默认密码", resp.get_json()["msg"])
        # 开发环境允许重置，且结果用 PBKDF2 存储。
        resp = self.client.put(f"/api/users/{user.id}/reset-password",
                               headers=self.admin_headers())
        self.assertEqual(resp.status_code, 200)
        db.session.refresh(user)
        self.assertTrue(user.password.startswith("pbkdf2_sha256$"))

    def test_change_password_migrates_and_hashes(self) -> None:
        user = User(username="changer", password=AuthService.md5("old-pass"),
                    nickname="", role="user", status=1)
        db.session.add(user)
        db.session.commit()
        token = AuthService.create_token(user)
        headers = {"Authorization": f"Bearer {token}"}
        resp = self.client.put("/api/auth/password", headers=headers,
                               json={"old_password": "old-pass",
                                     "new_password": "NewPass123"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["code"], 0)
        db.session.refresh(user)
        self.assertTrue(user.password.startswith("pbkdf2_sha256$"))
        self.assertEqual(AuthService.login("changer", "old-pass")[1],
                         "用户名或密码错误")
        self.assertIsNone(AuthService.login("changer", "NewPass123")[1])

    def test_change_password_rejects_default_in_production(self) -> None:
        user = self.make_user("weak_changer", "OldPass123")
        token = AuthService.create_token(user)
        with patch.object(Config, "APP_ENV", "production"):
            resp = self.client.put("/api/auth/password",
                                   headers={"Authorization": f"Bearer {token}"},
                                   json={"old_password": "OldPass123",
                                         "new_password": "123456"})
            self.assertEqual(resp.status_code, 200)
            self.assertIn("默认密码", resp.get_json()["msg"])

    def test_maintenance_mode_blocks_writes(self) -> None:
        headers = self.admin_headers()
        with patch.object(Config, "MAINTENANCE_MODE", True):
            upload = self.client.post("/api/documents/upload", headers=headers,
                                      data={})
            reindex = self.client.post("/api/documents/999/reindex",
                                       headers=headers)
            delete = self.client.delete("/api/documents/999", headers=headers)
        for resp in (upload, reindex, delete):
            self.assertEqual(resp.status_code, 503)
            self.assertEqual(resp.get_json()["code"], 503)
            self.assertIn("维护", resp.get_json()["msg"])

    def test_error_handler_does_not_leak_internals(self) -> None:
        from app import register_error_handlers

        @self.app.get("/boom")
        def boom():
            raise RuntimeError("SECRET_INTERNAL_TOKEN_XYZ")

        register_error_handlers(self.app)
        resp = self.client.get("/boom")
        self.assertEqual(resp.status_code, 500)
        data = resp.get_json()
        self.assertEqual(data["msg"], "服务器内部错误，请稍后重试")
        self.assertNotIn("SECRET_INTERNAL_TOKEN_XYZ", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
