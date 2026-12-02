"""T22 微信持久偏好后端契约：CRUD、身份隔离、权限范围、迁移/init.sql。

使用内存 SQLite 和临时凭据文件；不连接 MySQL、Chroma、Ollama，也不读取真实
集成 token，不发送微信消息。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t22_wechat_memory -v
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

from flask import Flask

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.integration import integration_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import User, WechatPreference  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.integration_auth import IntegrationAuthService  # noqa: E402


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class WechatMemoryApiTests(unittest.TestCase):
    TOKEN_A = "t22-token-a-0123456789abcdef"
    TOKEN_B = "t22-token-b-0123456789abcdef"

    def setUp(self) -> None:
        runtime_root = SERVER_DIR / "tests" / ".runtime"
        runtime_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=runtime_root)
        self.tmp_path = Path(self.tmp.name)
        self._old_config = {
            name: getattr(Config, name) for name in (
                "INTEGRATION_ENABLED", "INTEGRATION_CREDENTIALS_FILE",
            )
        }
        Config.INTEGRATION_ENABLED = True
        Config.INTEGRATION_CREDENTIALS_FILE = str(self.tmp_path / "credentials.json")
        self._reset_auth_cache()
        self.addCleanup(self._restore)

        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown_db)
        db.create_all()
        self.app.register_blueprint(integration_bp, url_prefix="/api/integration")
        self.client = self.app.test_client()

        self.user = User(username="hermes", password=AuthService.hash_password(
            "not-a-real-password"), nickname="hermes", role="user", status=1)
        self.other = User(username="other", password=AuthService.hash_password(
            "not-a-real-password"), nickname="other", role="user", status=1)
        db.session.add_all([self.user, self.other])
        db.session.commit()
        self.write_credentials()

    def _reset_auth_cache(self) -> None:
        IntegrationAuthService._clients = None
        IntegrationAuthService._cache_key = None

    def _restore(self) -> None:
        self._reset_auth_cache()
        for name, value in self._old_config.items():
            setattr(Config, name, value)
        self.tmp.cleanup()

    def _teardown_db(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _client(self, name: str, token: str, permissions: list[str],
                username: str = "hermes") -> dict:
        return {
            "name": name,
            "token_sha256": sha256_text(token),
            "username": username,
            "kb_ids": [1],
            "permissions": permissions,
        }

    def write_credentials(self, clients: list[dict] | None = None) -> None:
        if clients is None:
            clients = [self._client("wechat-install-a", self.TOKEN_A, ["memory"])]
        Path(Config.INTEGRATION_CREDENTIALS_FILE).write_text(
            json.dumps({"clients": clients}), encoding="utf-8")
        self._reset_auth_cache()

    def headers(self, token: str = TOKEN_A) -> dict:
        return {"Authorization": f"Bearer {token}"}

    def identity(self, sender: str = "wxid_alice", chat: str = "dm_alice",
                 chat_type: str = "dm", account: str = "") -> dict:
        return {"sender_id": sender, "chat_id": chat, "chat_type": chat_type,
                "account_id": account}

    def post(self, path: str, body: dict, token: str = TOKEN_A):
        return self.client.post(path, json=body, headers=self.headers(token))

    def remember(self, key: str, value: str, identity: dict | None = None,
                 token: str = TOKEN_A):
        return self.post("/api/integration/memory/remember", {
            "identity": identity or self.identity(),
            "preference": {"key": key, "value": value},
        }, token)

    def update(self, key: str, value: str, identity: dict | None = None,
               token: str = TOKEN_A):
        return self.post("/api/integration/memory/update", {
            "identity": identity or self.identity(),
            "preference": {"key": key, "value": value},
        }, token)

    def forget(self, key=None, identity: dict | None = None, token: str = TOKEN_A):
        return self.post("/api/integration/memory/forget", {
            "identity": identity or self.identity(),
            "key": key,
        }, token)

    def list_memory(self, identity: dict | None = None, token: str = TOKEN_A):
        return self.post("/api/integration/memory/list", {
            "identity": identity or self.identity(),
        }, token)

    def test_remember_list_update_forget_roundtrip(self) -> None:
        self.assertEqual(self.remember("name", "张三").status_code, 200)
        self.assertEqual(self.remember("reply_language", "英语").status_code, 200)
        self.assertEqual(self.remember("reply_format", "MD").status_code, 200)

        listed = self.list_memory().get_json()["data"]["preferences"]
        self.assertEqual([item["key"] for item in listed],
                         ["name", "reply_language", "reply_format"])
        values = {item["key"]: item["value"] for item in listed}
        self.assertEqual(values, {"name": "张三", "reply_language": "en",
                                  "reply_format": "markdown"})

        # 同一身份的新请求（跨会话/跨轮次）仍然读到同一组偏好。
        again = self.list_memory().get_json()["data"]["preferences"]
        self.assertEqual(again, listed)

        updated = self.update("name", "李四").get_json()["data"]
        self.assertFalse(updated["created"])
        self.assertEqual(updated["preference"]["value"], "李四")

        deleted = self.forget("name").get_json()["data"]
        self.assertEqual(deleted, {"deleted": 1, "key": "name"})
        remaining = self.list_memory().get_json()["data"]["preferences"]
        self.assertEqual([item["key"] for item in remaining],
                         ["reply_language", "reply_format"])

        cleared = self.forget().get_json()["data"]
        self.assertEqual(cleared, {"deleted": 2, "key": None})
        self.assertEqual(self.list_memory().get_json()["data"]["preferences"], [])

    def test_sender_and_group_isolation(self) -> None:
        alice_dm = self.identity("wxid_alice", "dm_alice")
        bob_dm = self.identity("wxid_bob", "dm_bob")
        alice_group_1 = self.identity("wxid_alice", "group_1@chatroom", "group")
        alice_group_2 = self.identity("wxid_alice", "group_2@chatroom", "group")

        self.remember("name", "艾丽丝", alice_dm)
        self.assertEqual(self.list_memory(bob_dm).get_json()["data"]["preferences"], [])
        self.assertEqual(self.list_memory(alice_group_1).get_json()["data"]["preferences"], [])

        self.remember("name", "群里的艾丽丝", alice_group_1)
        self.assertEqual(self.list_memory(alice_group_2).get_json()["data"]["preferences"], [])
        self.assertEqual(
            self.list_memory(alice_dm).get_json()["data"]["preferences"][0]["value"],
            "艾丽丝")

        self.remember("name", "鲍勃", bob_dm)
        self.assertEqual(
            self.list_memory(alice_dm).get_json()["data"]["preferences"][0]["value"],
            "艾丽丝")

    def test_wechat_account_isolation(self) -> None:
        bot_a = self.identity("wxid_alice", "dm_alice", account="bot_a")
        bot_b = self.identity("wxid_alice", "dm_alice", account="bot_b")
        self.remember("name", "A 账号的张三", bot_a)
        self.assertEqual(self.list_memory(bot_b).get_json()["data"]["preferences"], [])
        self.remember("name", "B 账号的张三", bot_b)
        self.assertEqual(
            self.list_memory(bot_a).get_json()["data"]["preferences"][0]["value"],
            "A 账号的张三")
        self.assertEqual(
            self.list_memory(bot_b).get_json()["data"]["preferences"][0]["value"],
            "B 账号的张三")

    def test_installation_isolation_by_token(self) -> None:
        self.write_credentials([
            self._client("wechat-install-a", self.TOKEN_A, ["memory"]),
            self._client("wechat-install-b", self.TOKEN_B, ["memory"]),
        ])
        identity = self.identity()
        self.remember("name", "张三", identity, token=self.TOKEN_A)
        self.assertEqual(
            self.list_memory(identity, token=self.TOKEN_B).get_json()["data"]["preferences"],
            [])
        self.remember("name", "另一位张三", identity, token=self.TOKEN_B)
        self.assertEqual(
            self.list_memory(identity, token=self.TOKEN_A).get_json()["data"]["preferences"][0]["value"],
            "张三")
        self.assertEqual(
            self.list_memory(identity, token=self.TOKEN_B).get_json()["data"]["preferences"][0]["value"],
            "另一位张三")

    def test_scope_denial_without_memory_permission(self) -> None:
        self.write_credentials([
            self._client("kb-only", self.TOKEN_A, ["kb:read"]),
        ])
        for response in (
            self.list_memory(),
            self.remember("name", "张三"),
            self.forget(),
        ):
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.get_json()["data"]["error_code"], "scope_denied")

    def test_memory_permission_does_not_grant_kb(self) -> None:
        response = self.client.get("/api/integration/knowledge", headers=self.headers())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["data"]["error_code"], "scope_denied")

    def test_spoofed_identity_fields_are_ignored(self) -> None:
        alice = self.identity("wxid_alice", "dm_alice")
        bob = self.identity("wxid_bob", "dm_bob")
        response = self.post("/api/integration/memory/remember", {
            "identity": alice,
            # 这些账号覆盖字段都不参与 subject_key；模型/请求不能指定另一个
            # 集成安装或项目账号。
            "client_name": "attacker-install",
            "username": "other",
            "user_id": self.other.id,
            "preference": {"key": "name", "value": "张三"},
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.list_memory(bob).get_json()["data"]["preferences"], [])
        rows = WechatPreference.query.all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].client_name, "wechat-install-a")
        self.assertNotIn("attacker", rows[0].subject_key)
        self.assertEqual(
            self.list_memory(alice).get_json()["data"]["preferences"][0]["value"],
            "张三")

    def test_invalid_input_is_rejected_without_rows(self) -> None:
        cases = (
            {"identity": self.identity(), "preference": {"key": "free_text", "value": "x"}},
            {"identity": self.identity(), "preference": {"key": "name", "value": "张" * 41}},
            {"identity": self.identity(), "preference": {"key": "name", "value": "张:三"}},
            {"identity": self.identity(), "preference": {"key": "reply_language", "value": "klingon"}},
            {"identity": self.identity(), "preference": {"key": "reply_format", "value": "html"}},
            {"identity": {"chat_id": "x", "chat_type": "dm"},
             "preference": {"key": "name", "value": "张三"}},
            {"identity": {"sender_id": "wxid_a", "chat_type": "dm"},
             "preference": {"key": "name", "value": "张三"}},
            {"identity": {"sender_id": "wxid_a", "chat_id": "x", "chat_type": "world"},
             "preference": {"key": "name", "value": "张三"}},
            {"identity": {"account_id": "bad account", "sender_id": "wxid_a",
                          "chat_id": "x", "chat_type": "dm"},
             "preference": {"key": "name", "value": "张三"}},
            {"identity": self.identity(), "preference": "not-an-object"},
        )
        for body in cases:
            response = self.post("/api/integration/memory/remember", body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.get_json()["data"]["error_code"], "invalid_request")
        self.assertEqual(WechatPreference.query.count(), 0)

    def test_update_requires_existing_preference(self) -> None:
        response = self.update("name", "李四")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["data"]["error_code"], "not_found")
        self.assertEqual(WechatPreference.query.count(), 0)

    def test_no_chat_or_attachment_content_is_stored(self) -> None:
        columns = set(WechatPreference.__table__.columns.keys())
        self.assertEqual(columns, {
            "id", "client_name", "subject_key", "pref_key", "pref_value",
            "created_at", "updated_at",
        })
        response = self.post("/api/integration/memory/remember", {
            "identity": self.identity(),
            "preference": {"key": "name", "value": "张三"},
            "message": "这是一段不应入库的聊天原文",
            "text": "附件里的敏感原文",
            "attachment": "private.pdf",
            "history": [{"role": "user", "content": "旧会话"}],
        })
        self.assertEqual(response.status_code, 200)
        row = WechatPreference.query.one()
        serialized = "|".join(str(getattr(row, column)) for column in columns)
        self.assertNotIn("不应入库", serialized)
        self.assertNotIn("敏感原文", serialized)
        self.assertNotIn("private.pdf", serialized)
        self.assertNotIn("旧会话", serialized)
        self.assertEqual(row.pref_key, "name")
        self.assertEqual(row.pref_value, "张三")

    def test_bounded_values_accept_unicode_and_aliases(self) -> None:
        self.assertEqual(self.remember("name", "阿卜杜拉·买买提").status_code, 200)
        self.assertEqual(self.remember("reply_language", "日语").status_code, 200)
        self.assertEqual(self.remember("reply_format", "要点").status_code, 200)
        values = {item["key"]: item["value"] for item in
                  self.list_memory().get_json()["data"]["preferences"]}
        self.assertEqual(values["reply_language"], "ja")
        self.assertEqual(values["reply_format"], "bullet")

    def test_migration_and_init_sql_contract(self) -> None:
        up = (SERVER_DIR / "sql" / "migrations"
              / "20261209_t22_wechat_preference_up.sql").read_text(encoding="utf-8")
        down = (SERVER_DIR / "sql" / "migrations"
                / "20261209_t22_wechat_preference_down.sql").read_text(encoding="utf-8")
        init = (SERVER_DIR / "sql" / "init.sql").read_text(encoding="utf-8")
        for text in (up, init):
            self.assertIn("t_wechat_preference", text)
            self.assertIn("uk_wechat_pref_subject_key", text)
            self.assertIn("subject_key", text)
            self.assertIn("pref_key", text)
        self.assertIn("DROP TABLE IF EXISTS t_wechat_preference", down)
        self.assertIn("DROP TABLE IF EXISTS t_wechat_preference", init)


if __name__ == "__main__":
    unittest.main()
