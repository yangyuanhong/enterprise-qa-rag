"""T09/T11 离线契约检查：集成凭据、范围强制、导入幂等和可选问答。

使用内存 SQLite、临时上传/收件目录和 mock 的检索/Chroma 结果，不连接 MySQL、
Chroma、Ollama，也不读取真实上传目录或凭据。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t09_integration -v
"""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

import sys

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
BRIDGE_DIR = SERVER_DIR / "integrations" / "weixin_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from api.integration import integration_bp  # noqa: E402
from api.search import search_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    ChatSession,
    Document,
    DocumentVersion,
    IndexTask,
    KnowledgeBase,
    User,
)
from services.agent_service import AgentService  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.integration_auth import (  # noqa: E402
    IntegrationAuthService,
    IntegrationConfigError,
)
from services.integration_service import IntegrationService  # noqa: E402
from services.retrieval_service import RetrievalHit, RetrievalService  # noqa: E402
from services.vector_store import VectorStore  # noqa: E402

from bridge import _multipart_upload_body  # noqa: E402


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class T09AppBase(unittest.TestCase):
    TOKEN_A = "t09-token-a-0123456789abcdef"
    TOKEN_B = "t09-token-b-0123456789abcdef"

    def setUp(self) -> None:
        runtime_root = SERVER_DIR / "tests" / ".runtime"
        runtime_root.mkdir(parents=True, exist_ok=True)
        # 与 server/ 同一盘符，DocumentService 的“相对 server 目录”路径才能成立。
        self.tmp = tempfile.TemporaryDirectory(dir=runtime_root)
        self.tmp_path = Path(self.tmp.name)
        self._old_config = {
            name: getattr(Config, name) for name in (
                "UPLOAD_DIR", "IMAGE_DIR", "INTEGRATION_ENABLED",
                "INTEGRATION_CREDENTIALS_FILE", "INTEGRATION_INBOX_DIR",
                "INTEGRATION_UPLOAD_DIR", "INTEGRATION_MAX_UPLOAD_BYTES",
                "JWT_SECRET", "DB_NAME",
            )
        }
        Config.UPLOAD_DIR = str(self.tmp_path / "uploads")
        Config.IMAGE_DIR = str(self.tmp_path / "uploads" / "images")
        Config.INTEGRATION_ENABLED = True
        Config.INTEGRATION_CREDENTIALS_FILE = str(self.tmp_path / "credentials.json")
        Config.INTEGRATION_INBOX_DIR = str(self.tmp_path / "inbox")
        Config.INTEGRATION_UPLOAD_DIR = str(self.tmp_path / "uploads" / "integration")
        Config.INTEGRATION_MAX_UPLOAD_BYTES = 1024 * 1024
        Config.JWT_SECRET = "t09-offline-jwt-secret-0123456789abcdef"
        Config.DB_NAME = "db_enterprise_qa_t09_test"
        (self.tmp_path / "inbox").mkdir(parents=True)
        self._reset_auth_cache()
        self.addCleanup(self._restore)

        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET=Config.JWT_SECRET,
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown_db)
        db.create_all()
        self.app.register_blueprint(search_bp, url_prefix="/api/search")
        self.app.register_blueprint(integration_bp, url_prefix="/api/integration")
        self.client = self.app.test_client()

        self.user = User(username="hermes", password=AuthService.hash_password(
            "not-a-real-password"), nickname="hermes", role="user", status=1)
        self.other = User(username="other", password=AuthService.hash_password(
            "not-a-real-password"), nickname="other", role="user", status=1)
        self.kb1 = KnowledgeBase(name="集成授权库", description="")
        self.kb2 = KnowledgeBase(name="未授权库", description="")
        db.session.add_all([self.user, self.other, self.kb1, self.kb2])
        db.session.commit()

        self.doc1 = Document(kb_id=self.kb1.id, file_name="allowed.txt",
                             file_path="tests/.runtime/t09/allowed.txt",
                             file_type="txt", file_size=10, chunk_count=1,
                             status=Document.STATUS_DONE, uploaded_by=self.user.id)
        self.doc2 = Document(kb_id=self.kb2.id, file_name="other.txt",
                             file_path="tests/.runtime/t09/other.txt",
                             file_type="txt", file_size=10, chunk_count=1,
                             status=Document.STATUS_DONE, uploaded_by=self.user.id)
        db.session.add_all([self.doc1, self.doc2])
        db.session.commit()
        self.version1 = DocumentVersion(
            doc_id=self.doc1.id, version_no=1, status=DocumentVersion.STATUS_READY,
            chunk_count=1, expected_chunk_count=1)
        self.version2 = DocumentVersion(
            doc_id=self.doc2.id, version_no=1, status=DocumentVersion.STATUS_READY,
            chunk_count=1, expected_chunk_count=1)
        db.session.add_all([self.version1, self.version2])
        db.session.commit()
        self.doc1.active_version_id = self.version1.id
        self.doc2.active_version_id = self.version2.id
        self.task1 = IndexTask(doc_id=self.doc1.id, kb_id=self.kb1.id,
                               status=IndexTask.STATUS_QUEUED, active_slot=1,
                               progress="排队中")
        self.task2 = IndexTask(doc_id=self.doc2.id, kb_id=self.kb2.id,
                               status=IndexTask.STATUS_QUEUED, active_slot=1,
                               progress="排队中")
        db.session.add_all([self.task1, self.task2])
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

    def write_credentials(self, clients: list[dict] | None = None) -> None:
        if clients is None:
            clients = [{
                "name": "test-client",
                "token_sha256": sha256_text(self.TOKEN_A),
                "username": self.user.username,
                "kb_ids": [self.kb1.id],
                "permissions": ["kb:read", "document:read", "document:write",
                                "search", "ask"],
            }]
        Path(Config.INTEGRATION_CREDENTIALS_FILE).write_text(
            json.dumps({"clients": clients}), encoding="utf-8")
        self._reset_auth_cache()

    def int_headers(self, token: str | None = None) -> dict:
        return {"Authorization": f"Bearer {token or self.TOKEN_A}"}

    def jwt_headers(self, user: User | None = None) -> dict:
        return {"Authorization": f"Bearer {AuthService.create_token(user or self.user)}"}

    def import_inbox(self, identifier: str = "note.txt", *, kb_id: int | None = None,
                     source: str | None = "hermes",
                     source_message_id: str | None = "msg-1",
                     idempotency_key: str | None = None):
        form = {
            "kb_id": str(kb_id or self.kb1.id),
            "inbox_file": identifier,
        }
        if source is not None:
            form["source"] = source
        if source_message_id is not None:
            form["source_message_id"] = source_message_id
        if idempotency_key is not None:
            form["idempotency_key"] = idempotency_key
        return self.client.post("/api/integration/documents/import", data=form,
                                headers=self.int_headers())


class IntegrationAuthTests(T09AppBase):
    def test_disabled_integration_is_503(self) -> None:
        Config.INTEGRATION_ENABLED = False
        response = self.client.get("/api/integration/knowledge",
                                   headers=self.int_headers())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["data"]["error_code"],
                         "integration_disabled")

    def test_missing_and_invalid_token_are_401(self) -> None:
        response = self.client.get("/api/integration/knowledge")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["data"]["error_code"], "unauthorized")
        response = self.client.get("/api/integration/knowledge",
                                   headers=self.int_headers("wrong-" + "x" * 30))
        self.assertEqual(response.status_code, 401)

    def test_permission_denied_is_403(self) -> None:
        self.write_credentials([{
            "name": "read-only",
            "token_sha256": sha256_text(self.TOKEN_A),
            "username": self.user.username,
            "kb_ids": [self.kb1.id],
            "permissions": ["kb:read"],
        }])
        response = self.client.post("/api/integration/search",
                                    json={"query": "x", "kb_id": self.kb1.id},
                                    headers=self.int_headers())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["data"]["error_code"], "scope_denied")

    def test_invalid_credentials_config_fails_closed(self) -> None:
        Path(Config.INTEGRATION_CREDENTIALS_FILE).write_text(
            '{"clients":[{"name":"bad","token_sha256":"short",'
            '"username":"hermes","kb_ids":[1],"permissions":["kb:read"]}]}',
            encoding="utf-8")
        self._reset_auth_cache()
        with self.assertRaises(IntegrationConfigError):
            IntegrationAuthService.validate_config()
        response = self.client.get("/api/integration/knowledge",
                                   headers=self.int_headers())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["data"]["error_code"],
                         "integration_misconfigured")

    def test_credentials_file_has_no_plaintext_token(self) -> None:
        content = Path(Config.INTEGRATION_CREDENTIALS_FILE).read_text(encoding="utf-8")
        self.assertNotIn(self.TOKEN_A, content)
        self.assertIn(sha256_text(self.TOKEN_A), content)


class IntegrationScopeTests(T09AppBase):
    def test_knowledge_and_documents_limited_to_allowed_kb(self) -> None:
        response = self.client.get("/api/integration/knowledge",
                                   headers=self.int_headers())
        data = response.get_json()["data"]
        self.assertEqual([item["id"] for item in data], [self.kb1.id])

        response = self.client.get("/api/integration/documents",
                                   headers=self.int_headers())
        rows = response.get_json()["data"]["list"]
        self.assertEqual([row["id"] for row in rows], [self.doc1.id])

        response = self.client.get(f"/api/integration/documents/{self.doc2.id}",
                                   headers=self.int_headers())
        self.assertEqual(response.status_code, 403)
        response = self.client.get(f"/api/integration/tasks/{self.task2.id}",
                                   headers=self.int_headers())
        self.assertEqual(response.status_code, 403)

    def test_document_and_task_status_for_allowed_doc(self) -> None:
        response = self.client.get(f"/api/integration/documents/{self.doc1.id}",
                                   headers=self.int_headers())
        data = response.get_json()["data"]
        self.assertEqual(data["status_name"], "indexed")
        self.assertEqual(data["task"]["id"], self.task1.id)
        response = self.client.get(f"/api/integration/tasks/{self.task1.id}",
                                   headers=self.int_headers())
        self.assertEqual(response.get_json()["data"]["task"]["id"], self.task1.id)

    def test_search_scope_and_web_parity(self) -> None:
        hit = RetrievalHit(chunk_id=f"{self.doc1.id}:v1:c0", doc_id=self.doc1.id,
                           file_name="allowed.txt", section="一", content="25 分钟",
                           version=1, score=0.9, score_type="rerank")
        with patch.object(RetrievalService, "search", return_value=[hit]) as mocked:
            web = self.client.post("/api/search",
                                   json={"query": "25 分钟", "kb_id": self.kb1.id,
                                         "limit": 4},
                                   headers=self.jwt_headers())
            api = self.client.post("/api/integration/search",
                                   json={"query": "25 分钟", "kb_id": self.kb1.id,
                                         "limit": 4},
                                   headers=self.int_headers())
        self.assertEqual(web.status_code, 200)
        self.assertEqual(api.status_code, 200)
        self.assertEqual(web.get_json()["data"]["results"],
                         api.get_json()["data"]["results"])
        self.assertEqual(mocked.call_count, 2)

        denied = self.client.post("/api/integration/search",
                                  json={"query": "x", "kb_id": self.kb2.id},
                                  headers=self.int_headers())
        self.assertEqual(denied.status_code, 403)
        denied_doc = self.client.post("/api/integration/search",
                                      json={"query": "x", "doc_ids": [self.doc2.id]},
                                      headers=self.int_headers())
        self.assertEqual(denied_doc.status_code, 403)

    def test_search_duplicate_provenance_survives_web_and_integration_payloads(self) -> None:
        hit = RetrievalHit(
            chunk_id=f"{self.doc1.id}:v1:c0", doc_id=self.doc1.id,
            file_name="allowed.txt", section="一", content="25 分钟",
            version=1, score=0.9, score_type="rerank",
            duplicate_chunk_ids=(f"{self.doc1.id}:v1:c1",),
            duplicate_sources=({"chunk_id": f"{self.doc1.id}:v1:c1",
                                "doc_id": self.doc1.id,
                                "file_name": "allowed.txt", "section": "一",
                                "version": 1},),
        )
        with patch.object(RetrievalService, "search", return_value=[hit]):
            web = self.client.post("/api/search",
                                   json={"query": "25 分钟", "kb_id": self.kb1.id},
                                   headers=self.jwt_headers())
            api = self.client.post("/api/integration/search",
                                   json={"query": "25 分钟", "kb_id": self.kb1.id},
                                   headers=self.int_headers())

        for response in (web, api):
            self.assertEqual(response.status_code, 200)
            result = response.get_json()["data"]["results"][0]
            self.assertEqual(result["chunk_id"], f"{self.doc1.id}:v1:c0")
            self.assertEqual(result["duplicate_chunk_ids"],
                             [f"{self.doc1.id}:v1:c1"])
            self.assertEqual(result["duplicate_sources"][0]["file_name"],
                             "allowed.txt")

    def test_search_requires_kb_when_multiple_allowed(self) -> None:
        self.write_credentials([{
            "name": "multi",
            "token_sha256": sha256_text(self.TOKEN_A),
            "username": self.user.username,
            "kb_ids": [self.kb1.id, self.kb2.id],
            "permissions": ["kb:read", "search"],
        }])
        response = self.client.post("/api/integration/search",
                                    json={"query": "x"},
                                    headers=self.int_headers())
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["data"]["error_code"], "kb_required")

    def test_chunk_get_scope_and_active_version(self) -> None:
        good = {
            "id": f"{self.doc1.id}:v1:c0",
            "content": "一个番茄钟包含 25 分钟专注和 5 分钟休息。",
            "metadata": {"doc_id": self.doc1.id, "kb_id": self.kb1.id,
                         "version": 1,
                         "ver_key": f"{self.doc1.id}:v1",
                         "chunk_id": f"{self.doc1.id}:v1:c0",
                         "file_name": "allowed.txt", "section": "一、基本节奏"},
        }
        with patch.object(VectorStore, "get_chunk", return_value=good):
            response = self.client.get(
                f"/api/integration/chunks/{self.doc1.id}:v1:c0",
                headers=self.int_headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["content"],
                         good["content"])

        denied = dict(good)
        denied["metadata"] = dict(good["metadata"], kb_id=self.kb2.id,
                                  doc_id=self.doc2.id,
                                  ver_key=f"{self.doc2.id}:v1")
        with patch.object(VectorStore, "get_chunk", return_value=denied):
            response = self.client.get(
                f"/api/integration/chunks/{self.doc2.id}:v1:c0",
                headers=self.int_headers())
        self.assertEqual(response.status_code, 403)

        stale = dict(good)
        stale["metadata"] = dict(good["metadata"], version=9,
                                 ver_key=f"{self.doc1.id}:v9")
        with patch.object(VectorStore, "get_chunk", return_value=stale):
            response = self.client.get(
                f"/api/integration/chunks/{self.doc1.id}:v9:c0",
                headers=self.int_headers())
        self.assertEqual(response.status_code, 404)

    def test_document_excerpts_are_bounded_and_same_document_only(self) -> None:
        self.version1.expected_chunk_count = 3
        self.version1.chunk_count = 3
        self.doc1.chunk_count = 3
        db.session.commit()
        ver_key = f"{self.doc1.id}:v1"
        rows = {
            f"{self.doc1.id}:v1:c{seq}": {
                "id": f"{self.doc1.id}:v1:c{seq}",
                "content": f"合成原文片段 {seq}",
                "metadata": {"doc_id": self.doc1.id, "kb_id": self.kb1.id,
                             "version": 1, "ver_key": ver_key,
                             "chunk_id": f"{self.doc1.id}:v1:c{seq}",
                             "seq": seq, "section": "经历", "page": seq + 1},
            }
            for seq in range(3)
        }
        with patch.object(VectorStore, "get_chunks", return_value=rows):
            response = self.client.get(
                f"/api/integration/documents/{self.doc1.id}/excerpts?limit=2",
                headers=self.int_headers())
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()["data"]
        self.assertEqual(data["doc_id"], self.doc1.id)
        self.assertEqual(data["kb_id"], self.kb1.id)
        self.assertEqual(data["active_version"], 1)
        self.assertEqual(data["chunk_count"], 3)
        self.assertEqual([row["seq"] for row in data["excerpts"]], [0, 2])
        self.assertTrue(all(row["doc_id"] == self.doc1.id
                            for row in data["excerpts"]))
        self.assertEqual(data["excerpts"][0]["page"], 1)

        denied = self.client.get(
            f"/api/integration/documents/{self.doc2.id}/excerpts",
            headers=self.int_headers())
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.get_json()["data"]["error_code"], "scope_denied")

        # A row that claims another document must never leak into this document's excerpts.
        wrong = dict(rows)
        first = dict(wrong[f"{self.doc1.id}:v1:c0"])
        first["metadata"] = dict(first["metadata"], doc_id=self.doc2.id,
                                 ver_key=f"{self.doc2.id}:v1")
        wrong[f"{self.doc1.id}:v1:c0"] = first
        with patch.object(VectorStore, "get_chunks", return_value=wrong):
            response = self.client.get(
                f"/api/integration/documents/{self.doc1.id}/excerpts?limit=2",
                headers=self.int_headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["seq"] for row in response.get_json()["data"]["excerpts"]],
                         [2])

    def test_import_out_of_scope_rejected_before_save(self) -> None:
        (self.tmp_path / "inbox" / "note.txt").write_text("合成内容", encoding="utf-8")
        before = Document.query.count()
        response = self.import_inbox(kb_id=self.kb2.id)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["data"]["error_code"], "scope_denied")
        self.assertEqual(Document.query.count(), before)

    def test_request_user_id_cannot_override_identity(self) -> None:
        (self.tmp_path / "inbox" / "note.txt").write_text("身份测试内容",
                                                          encoding="utf-8")
        response = self.client.post(
            "/api/integration/documents/import",
            data={"kb_id": str(self.kb1.id), "inbox_file": "note.txt",
                  "source": "hermes", "source_message_id": "identity-1",
                  "user_id": str(self.other.id), "username": self.other.username},
            headers=self.int_headers())
        self.assertEqual(response.status_code, 200, response.get_json())
        doc_id = response.get_json()["data"]["doc_id"]
        doc = db.session.get(Document, doc_id)
        self.assertEqual(doc.uploaded_by, self.user.id)
        self.assertNotEqual(doc.uploaded_by, self.other.id)
        # 查询参数同样不能扩大知识库范围。
        response = self.client.get(
            f"/api/integration/knowledge?user_id={self.other.id}",
            headers=self.int_headers())
        self.assertEqual([item["id"] for item in response.get_json()["data"]],
                         [self.kb1.id])


class IntegrationImportTests(T09AppBase):
    def test_inbox_import_idempotency_and_hash_hint(self) -> None:
        note = self.tmp_path / "inbox" / "note.txt"
        note.write_text("第一版合成内容", encoding="utf-8")
        first = self.import_inbox()
        self.assertEqual(first.status_code, 200, first.get_json())
        first_data = first.get_json()["data"]
        self.assertFalse(first_data["deduplicated"])
        self.assertEqual(first_data["idempotency_key"], "hermes:msg-1")
        self.assertEqual(first_data["status"], "queued")
        self.assertEqual(first_data["file_name"], "note.txt")
        doc_count = Document.query.count()

        # 改内容但沿用同一稳定来源消息ID：只返回首次导入，不新建文档。
        note.write_text("第二版合成内容", encoding="utf-8")
        second = self.import_inbox()
        self.assertEqual(second.status_code, 200, second.get_json())
        second_data = second.get_json()["data"]
        self.assertTrue(second_data["deduplicated"])
        self.assertEqual(second_data["doc_id"], first_data["doc_id"])
        self.assertTrue(any("different_content" in warning
                            for warning in second_data["warnings"]))
        self.assertEqual(Document.query.count(), doc_count)

        # 无稳定键：明确警告重复投递风险，不能静默当成功去重。
        no_key = self.import_inbox(source=None, source_message_id=None)
        self.assertEqual(no_key.status_code, 200, no_key.get_json())
        no_key_data = no_key.get_json()["data"]
        self.assertFalse(no_key_data["deduplicated"])
        self.assertTrue(any("no_stable_idempotency_key" in warning
                            for warning in no_key_data["warnings"]))

    def test_same_content_same_kb_is_reused_not_reindexed(self) -> None:
        note = self.tmp_path / "inbox" / "note.txt"
        note.write_text("相同内容", encoding="utf-8")
        first = self.import_inbox(source_message_id="msg-a").get_json()["data"]
        doc_count = Document.query.count()
        second = self.import_inbox(source_message_id="msg-b").get_json()["data"]
        # 相同字节、同一知识库：复用已有文档，不再新建文档、不再重复 OCR。
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["idempotency_source"], "content_sha256")
        self.assertEqual(second["doc_id"], first["doc_id"])
        self.assertEqual(Document.query.count(), doc_count)

    def test_inbox_traversal_and_absolute_paths_rejected(self) -> None:
        outside = self.tmp_path / "outside.txt"
        outside.write_text("目录外内容", encoding="utf-8")
        for identifier in ("../outside.txt", str(outside), "file:///etc/passwd",
                           "C:\\Windows\\win.ini", "\\\\server\\share\\x.txt"):
            response = self.import_inbox(identifier=identifier)
            self.assertIn(response.status_code, (400, 404),
                          f"{identifier}: {response.get_json()}")

    def test_controlled_upload_then_import(self) -> None:
        response = self.client.post(
            "/api/integration/uploads",
            data={"file": (io.BytesIO("受控上传内容".encode("utf-8")), "u.txt")},
            content_type="multipart/form-data",
            headers=self.int_headers())
        self.assertEqual(response.status_code, 200, response.get_json())
        upload_id = response.get_json()["data"]["upload_id"]
        self.assertEqual(len(upload_id), 32)

        imported = self.client.post(
            "/api/integration/documents/import",
            data={"kb_id": str(self.kb1.id), "upload_id": upload_id,
                  "source": "hermes", "source_message_id": "upload-msg-1"},
            headers=self.int_headers())
        self.assertEqual(imported.status_code, 200, imported.get_json())
        self.assertEqual(imported.get_json()["data"]["file_name"], "u.txt")

        reused = self.client.post(
            "/api/integration/documents/import",
            data={"kb_id": str(self.kb1.id), "upload_id": upload_id},
            headers=self.int_headers())
        self.assertEqual(reused.status_code, 409)
        self.assertEqual(reused.get_json()["data"]["error_code"], "upload_consumed")

        invalid = self.client.post(
            "/api/integration/documents/import",
            data={"kb_id": str(self.kb1.id), "upload_id": "not-valid"},
            headers=self.int_headers())
        self.assertEqual(invalid.status_code, 400)

    def test_bridge_multipart_keeps_chinese_pdf_filename(self) -> None:
        import pymupdf

        name = "杨元鸿-个人简历.pdf"
        pdf = pymupdf.open()
        page = pdf.new_page()
        page.insert_text((72, 72), "synthetic resume filename test")
        content = pdf.tobytes()
        pdf.close()
        boundary = "----t09-bridge"
        body = _multipart_upload_body(name, content, boundary)
        response = self.client.post(
            "/api/integration/uploads", data=body,
            content_type=f"multipart/form-data; boundary={boundary}",
            headers=self.int_headers())
        self.assertEqual(response.status_code, 200, response.get_json())
        upload_id = response.get_json()["data"]["upload_id"]

        imported = self.client.post(
            "/api/integration/documents/import",
            data={"kb_id": str(self.kb1.id), "upload_id": upload_id,
                  "source": "hermes", "source_message_id": "cn-pdf-1"},
            headers=self.int_headers())
        self.assertEqual(imported.status_code, 200, imported.get_json())
        data = imported.get_json()["data"]
        self.assertEqual(data["file_name"], name)
        doc = db.session.get(Document, data["doc_id"])
        self.assertEqual(doc.file_name, name)
        self.assertTrue(doc.file_name.endswith(".pdf"))
        self.assertNotIn("-____.pdf", doc.file_name)

    def test_upload_id_is_bound_to_client(self) -> None:
        self.write_credentials([
            {
                "name": "client-a",
                "token_sha256": sha256_text(self.TOKEN_A),
                "username": self.user.username,
                "kb_ids": [self.kb1.id],
                "permissions": ["kb:read", "document:read", "document:write"],
            },
            {
                "name": "client-b",
                "token_sha256": sha256_text(self.TOKEN_B),
                "username": self.user.username,
                "kb_ids": [self.kb1.id],
                "permissions": ["kb:read", "document:read", "document:write"],
            },
        ])
        response = self.client.post(
            "/api/integration/uploads",
            data={"file": (io.BytesIO(b"content"), "u.txt")},
            content_type="multipart/form-data",
            headers=self.int_headers(self.TOKEN_A))
        upload_id = response.get_json()["data"]["upload_id"]
        other = self.client.post(
            "/api/integration/documents/import",
            data={"kb_id": str(self.kb1.id), "upload_id": upload_id},
            headers=self.int_headers(self.TOKEN_B))
        self.assertEqual(other.status_code, 404)
        self.assertEqual(other.get_json()["data"]["error_code"],
                         "upload_not_found")

    def test_empty_and_oversized_upload_rejected(self) -> None:
        empty = self.client.post(
            "/api/integration/uploads",
            data={"file": (io.BytesIO(b""), "empty.txt")},
            content_type="multipart/form-data",
            headers=self.int_headers())
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(empty.get_json()["data"]["error_code"], "empty_file")
        Config.INTEGRATION_MAX_UPLOAD_BYTES = 4
        big = self.client.post(
            "/api/integration/uploads",
            data={"file": (io.BytesIO(b"12345"), "big.txt")},
            content_type="multipart/form-data",
            headers=self.int_headers())
        self.assertEqual(big.status_code, 400)
        self.assertEqual(big.get_json()["data"]["error_code"], "file_too_large")

    def test_import_does_not_start_worker(self) -> None:
        from services import index_task
        (self.tmp_path / "inbox" / "note.txt").write_text("内容", encoding="utf-8")
        self.assertIsNone(index_task._worker)
        response = self.import_inbox()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(index_task._worker)


class IntegrationAskTests(T09AppBase):
    def _fake_stream(self, session_id, question, kb_id=None, doc_ids=None):
        yield ('data: {"type":"token","content":"答案来自原文"}\n\n')
        yield ('data: {"type":"sources","answer":"答案来自原文","sources":['
               '{"chunk_id":"1:v1:c0","file_name":"allowed.txt",'
               '"content":"原文","cited":true,"in_context":true}],'
               '"retrieval_query":"独立查询"}\n\n')
        yield 'data: {"type":"done","message_id":1,"status":"completed"}\n\n'

    def test_ask_returns_answer_and_persists_own_session(self) -> None:
        with patch.object(AgentService, "stream_answer", new=self._fake_stream):
            response = self.client.post(
                "/api/integration/ask",
                json={"question": "问题", "kb_id": self.kb1.id},
                headers=self.int_headers())
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()["data"]
        self.assertEqual(data["answer"], "答案来自原文")
        self.assertEqual(data["sources"][0]["chunk_id"], "1:v1:c0")
        session = db.session.get(ChatSession, data["session_id"])
        self.assertEqual(session.user_id, self.user.id)

    def test_ask_scope_and_foreign_session(self) -> None:
        denied = self.client.post(
            "/api/integration/ask",
            json={"question": "问题", "kb_id": self.kb2.id},
            headers=self.int_headers())
        self.assertEqual(denied.status_code, 403)
        foreign = ChatSession(user_id=self.other.id, title="other")
        db.session.add(foreign)
        db.session.commit()
        response = self.client.post(
            "/api/integration/ask",
            json={"question": "问题", "kb_id": self.kb1.id,
                  "session_id": foreign.id},
            headers=self.int_headers())
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
