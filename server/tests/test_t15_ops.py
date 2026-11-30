"""T15 运维加固离线检查：waitress 单进程、分页上限与 LIKE 转义、日志轮转。

Covers:
* ``run_server`` 用 waitress 单进程服务，先恢复并启动索引执行器，服务结束后关闭
  执行器；执行器启动失败时阻止启动；
* 分页参数收敛到 1..上限，文档/用户/会话/消息列表都受上限约束；
* 文档/用户关键字搜索转义 %、_，避免通配符扩大结果集；
* 统一日志配置幂等，按天滚动写文件（目录不可写时降级到控制台）。

全部离线：waitress 用 mock 注入，数据库用内存 SQLite，日志写到临时目录。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t15_ops -v
"""
from __future__ import annotations

import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.chat import chat_bp  # noqa: E402
from api.document import document_bp  # noqa: E402
from api.user import user_bp  # noqa: E402
from app import run_server  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import ChatMessage, ChatSession, Document, KnowledgeBase, User  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from utils.logging import configure_logging  # noqa: E402
from utils.response import clamp_page, escape_like  # noqa: E402


class PaginationHelperTests(unittest.TestCase):
    def test_clamp_page_caps_size_and_page(self) -> None:
        self.assertEqual(clamp_page(0, 0, default_size=10, max_size=100), (1, 10))
        self.assertEqual(clamp_page(-1, 9999, default_size=10, max_size=100), (1, 100))
        self.assertEqual(clamp_page(None, True, default_size=20, max_size=100), (1, 20))
        self.assertEqual(clamp_page(3, 25, default_size=10, max_size=100), (3, 25))

    def test_escape_like_neutralises_wildcards(self) -> None:
        self.assertEqual(escape_like("100%"), "100\\%")
        self.assertEqual(escape_like("a_b"), "a\\_b")
        self.assertEqual(escape_like(r"a\b"), "a\\\\b")
        self.assertEqual(escape_like(""), "")


class RunServerTests(unittest.TestCase):
    def test_run_server_uses_waitress_and_keeps_executor_lifecycle(self) -> None:
        fake_app = object()
        with patch("services.index_task.recover_and_start", return_value=True) as rec, \
                patch("services.index_task.stop_worker", return_value=True) as stop, \
                patch("waitress.serve") as serve:
            run_server(fake_app)
        rec.assert_called_once_with(fake_app)
        serve.assert_called_once_with(
            fake_app, host=Config.APP_HOST, port=Config.APP_PORT,
            threads=Config.WAITRESS_THREADS)
        stop.assert_called_once_with(wait=True)

    def test_run_server_stops_worker_when_serving_raises(self) -> None:
        fake_app = object()
        with patch("services.index_task.recover_and_start", return_value=True), \
                patch("services.index_task.stop_worker", return_value=True) as stop, \
                patch("waitress.serve", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                run_server(fake_app)
        stop.assert_called_once_with(wait=True)

    def test_run_server_raises_when_executor_cannot_start(self) -> None:
        fake_app = object()
        with patch("services.index_task.recover_and_start", return_value=False), \
                patch("services.index_task.stop_worker"), \
                patch("waitress.serve") as serve, \
                patch.object(Config, "INDEX_TASK_WORKER_ENABLED", True):
            with self.assertRaises(SystemExit):
                run_server(fake_app)
        serve.assert_not_called()


class LoggingConfigTests(unittest.TestCase):
    def test_configure_logging_is_idempotent(self) -> None:
        import utils.logging as logging_module

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(Config, "LOG_DIR", tmp), \
                patch.object(Config, "LOG_LEVEL", "INFO"), \
                patch.object(Config, "LOG_BACKUP_COUNT", 3), \
                patch.object(logging_module, "_configured", False):
            root = logging.getLogger()
            before = list(root.handlers)
            configure_logging()
            after_one = list(root.handlers)
            configure_logging()
            after_two = list(root.handlers)
            # 第一次会追加文件与控制台 handler，第二次不重复追加。
            self.assertGreater(len(after_one), len(before))
            self.assertEqual(len(after_two), len(after_one))
            # 清理本次测试新增的 handler（先 close 释放文件锁），避免污染其它测试。
            for handler in after_one:
                if handler not in before:
                    root.removeHandler(handler)
                    handler.close()


class T15ApiBase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t15-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.client = self.app.test_client()

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make_admin(self) -> dict:
        user = User(username="t15admin", password=AuthService.md5("x"),
                    nickname="管理员", role="admin", status=1)
        db.session.add(user)
        db.session.commit()
        return {"Authorization": f"Bearer {AuthService.create_token(user)}"}


class ListCapAndEscapeTests(T15ApiBase):
    def setUp(self) -> None:
        super().setUp()
        self.app.register_blueprint(document_bp, url_prefix="/api/documents")
        self.app.register_blueprint(user_bp, url_prefix="/api/users")
        self.headers = self.make_admin()

    def test_document_size_is_capped(self) -> None:
        resp = self.client.get("/api/documents", headers=self.headers,
                               query_string={"size": 9999})
        body = resp.get_json()
        self.assertEqual(body["code"], 0)
        self.assertEqual(body["data"]["size"], Config.LIST_MAX_PAGE_SIZE)

    def test_document_keyword_escapes_like_wildcards(self) -> None:
        kb = KnowledgeBase(name="T15 库", description="", allow_online=True)
        db.session.add(kb)
        db.session.commit()
        for name in ("报告100%.txt", "报告100x.txt"):
            db.session.add(Document(kb_id=kb.id, file_name=name,
                                    file_path=f"uploads/{name}", file_type="txt",
                                    file_size=1, status=Document.STATUS_DONE))
        db.session.commit()

        resp = self.client.get("/api/documents", headers=self.headers,
                               query_string={"keyword": "100%"})
        items = resp.get_json()["data"]["list"]
        self.assertEqual([d["file_name"] for d in items], ["报告100%.txt"])

    def test_user_keyword_escapes_underscore(self) -> None:
        for username in ("user_1", "user1"):
            db.session.add(User(username=username, password=AuthService.md5("x"),
                                nickname=username, role="user", status=1))
        db.session.commit()
        resp = self.client.get("/api/users", headers=self.headers,
                               query_string={"keyword": "_"})
        items = resp.get_json()["data"]["list"]
        self.assertEqual([u["username"] for u in items], ["user_1"])


class ChatPaginationTests(T15ApiBase):
    def setUp(self) -> None:
        super().setUp()
        self.app.register_blueprint(chat_bp, url_prefix="/api/chat")
        user = User(username="t15_chat", password=AuthService.md5("x"),
                    nickname="聊天", role="user", status=1)
        db.session.add(user)
        db.session.commit()
        self.headers = {"Authorization": f"Bearer {AuthService.create_token(user)}"}
        session = ChatSession(user_id=user.id, title="分页会话")
        db.session.add(session)
        db.session.commit()
        for i in range(5):
            db.session.add(ChatMessage(session_id=session.id,
                                       role="user" if i % 2 == 0 else "assistant",
                                       content=f"消息 {i}"))
        db.session.commit()
        self.session_id = session.id

    def test_messages_are_paginated_newest_first_page_ascending(self) -> None:
        resp = self.client.get(f"/api/chat/sessions/{self.session_id}/messages",
                               headers=self.headers, query_string={"page": 1, "size": 2})
        body = resp.get_json()
        self.assertEqual(body["code"], 0)
        data = body["data"]
        self.assertEqual(data["total"], 5)
        self.assertEqual(data["size"], 2)
        # 最新两条（消息 3、4）按正序返回。
        self.assertEqual([m["content"] for m in data["list"]], ["消息 3", "消息 4"])

    def test_sessions_are_paginated(self) -> None:
        resp = self.client.get("/api/chat/sessions", headers=self.headers,
                               query_string={"page": 1, "size": 10})
        body = resp.get_json()
        self.assertEqual(body["code"], 0)
        self.assertEqual(body["data"]["total"], 1)
        self.assertEqual(len(body["data"]["list"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
