"""T19 offline checks: same-KB byte-exact SHA-256 dedup before OCR/index.

Covers:
* 同一知识库内复用已成功索引（DONE）的规范文档；
* 复用排队/处理中（active）的文档，避免并发上传重复 OCR/索引；
* 失败/已删除的文档不复用，重试能创建新文档；
* 知识库隔离（不跨库复用）与集成授权范围；
* 旧文档（哈希为空）原样保留、不参与去重、不被改动；
* Web 上传与集成/Hermes 导入都复用；
* 集成幂等键优先于内容去重；
* 迁移/init.sql 结构契约。

全部使用内存/文件 SQLite 与临时上传目录，不连接 MySQL、Chroma、Ollama，
也不读写真实上传目录、凭据或生产库。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t19_dedup -v
"""
from __future__ import annotations

import hashlib
import io
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from werkzeug.datastructures import FileStorage

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.document import document_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import Document, IndexTask, KnowledgeBase, User  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.document_service import DocumentService  # noqa: E402
from services.integration_auth import IntegrationPrincipal  # noqa: E402
from services.integration_service import IntegrationService  # noqa: E402


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def make_storage(content: bytes, filename: str = "note.txt") -> FileStorage:
    return FileStorage(stream=io.BytesIO(content), filename=filename)


class T19Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.uploads = self.root / "uploads"
        self.uploads.mkdir()

        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t19-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown_db)
        db.create_all()
        self.app.register_blueprint(document_bp, url_prefix="/api/documents")

        self.admin = User(username="t19_admin", password=AuthService.md5("x"),
                          nickname="T19", role="admin", status=1)
        self.kb1 = KnowledgeBase(name="T19 授权库", description="")
        self.kb2 = KnowledgeBase(name="T19 未授权库", description="")
        db.session.add_all([self.admin, self.kb1, self.kb2])
        db.session.commit()
        self.token = AuthService.create_token(self.admin)
        self.headers = {"Authorization": f"Bearer {self.token}"}
        self.client = self.app.test_client()

        self.base_patch = patch("services.document_service.BASE_DIR", str(self.root))
        self.base_patch.start()
        self.addCleanup(self.base_patch.stop)
        self.upload_patch = patch.object(Config, "UPLOAD_DIR", str(self.uploads))
        self.upload_patch.start()
        self.addCleanup(self.upload_patch.stop)

    def _teardown_db(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def make_doc(self, kb: KnowledgeBase, content: bytes, *,
                 status: int = Document.STATUS_DONE,
                 content_sha256: str | None = None,
                 file_name: str = "existing.txt") -> Document:
        """直接创建一条文档记录（不落盘），模拟已存在/在途/失败的文档。"""
        doc = Document(
            kb_id=kb.id,
            file_name=file_name,
            file_path=f"uploads/{file_name}",
            file_type="txt",
            file_size=len(content),
            status=status,
            content_sha256=(sha256_bytes(content)
                            if content_sha256 is None else content_sha256),
            uploaded_by=self.admin.id,
        )
        db.session.add(doc)
        db.session.commit()
        return doc

    def upload_web(self, content: bytes, kb: KnowledgeBase,
                   filename: str = "upload.txt"):
        return self.client.post(
            "/api/documents/upload",
            data={"kb_id": str(kb.id),
                  "file": (io.BytesIO(content), filename)},
            content_type="multipart/form-data",
            headers=self.headers)

    def integration_principal(self, kb_ids=None) -> IntegrationPrincipal:
        return IntegrationPrincipal(
            name="t19-client",
            username=self.admin.username,
            user_id=self.admin.id,
            kb_ids=tuple(kb_ids or [self.kb1.id]),
            permissions=frozenset({"kb:read", "document:read", "document:write"}),
        )

    def import_integration(self, principal: IntegrationPrincipal, kb: KnowledgeBase,
                           content: bytes, *, filename: str = "note.txt",
                           source: str = "hermes", source_message_id: str = "m1",
                           idempotency_key: str | None = None):
        return IntegrationService.import_document(
            principal, kb.id, make_storage(content, filename),
            idempotency_key=idempotency_key,
            source=source, source_message_id=source_message_id)


class T19ServiceTests(T19Base):
    def test_find_reusable_prefers_done_then_active(self) -> None:
        content = b"same bytes"
        h = sha256_bytes(content)
        active = self.make_doc(self.kb1, content, status=Document.STATUS_PROCESSING)
        done = self.make_doc(self.kb1, content, status=Document.STATUS_DONE,
                             file_name="done.txt")
        self.assertEqual(DocumentService.find_reusable(self.kb1.id, h).id, done.id)
        # 没有 DONE 时复用排队/处理中的文档，避免并发重复 OCR。
        db.session.delete(done)
        db.session.commit()
        self.assertEqual(DocumentService.find_reusable(self.kb1.id, h).id, active.id)

    def test_find_reusable_skips_failed_deleted_and_empty_hash(self) -> None:
        content = b"retry content"
        h = sha256_bytes(content)
        failed = self.make_doc(self.kb1, content, status=Document.STATUS_FAILED)
        self.assertIsNone(DocumentService.find_reusable(self.kb1.id, h))
        # 已删除：无行可匹配。
        db.session.delete(failed)
        db.session.commit()
        self.assertIsNone(DocumentService.find_reusable(self.kb1.id, h))
        # 旧文档哈希为空：不参与去重。
        legacy = self.make_doc(self.kb1, content, status=Document.STATUS_DONE,
                               content_sha256="")
        self.assertIsNone(DocumentService.find_reusable(self.kb1.id, h))
        self.assertEqual(legacy.content_sha256, "")

    def test_find_reusable_is_kb_isolated(self) -> None:
        content = b"kb isolation"
        h = sha256_bytes(content)
        self.make_doc(self.kb2, content, status=Document.STATUS_DONE)
        self.assertIsNone(DocumentService.find_reusable(self.kb1.id, h))

    def test_dedup_or_save_reuses_without_saving_file(self) -> None:
        content = b"reuse me"
        canonical = self.make_doc(self.kb1, content, status=Document.STATUS_DONE)
        before_files = set(self.uploads.iterdir())
        doc, created = DocumentService.dedup_or_save(
            make_storage(content, "dup.txt"), self.kb1.id, self.admin.id)
        self.assertFalse(created)
        self.assertEqual(doc.id, canonical.id)
        self.assertEqual(Document.query.count(), 1)
        self.assertEqual(set(self.uploads.iterdir()), before_files)

    def test_dedup_or_save_creates_new_document_with_hash(self) -> None:
        content = b"brand new content"
        doc, created = DocumentService.dedup_or_save(
            make_storage(content, "new.txt"), self.kb1.id, self.admin.id)
        self.assertTrue(created)
        self.assertEqual(doc.content_sha256, sha256_bytes(content))
        self.assertEqual(doc.status, Document.STATUS_PENDING)
        self.assertTrue(doc.file_path.startswith("uploads/"))


class T19WebUploadTests(T19Base):
    def test_web_upload_reuses_done_document(self) -> None:
        content = b"web canonical"
        canonical = self.make_doc(self.kb1, content, status=Document.STATUS_DONE)
        doc_count = Document.query.count()
        response = self.upload_web(content, self.kb1)
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()["data"]
        self.assertTrue(data["deduplicated"])
        self.assertEqual(data["id"], canonical.id)
        self.assertEqual(data["content_sha256"], sha256_bytes(content))
        self.assertEqual(Document.query.count(), doc_count)
        self.assertEqual(IndexTask.query.count(), 0)

    def test_web_upload_reuses_active_document_no_duplicate_task(self) -> None:
        content = b"web in-flight"
        in_flight = self.make_doc(self.kb1, content, status=Document.STATUS_PENDING)
        response = self.upload_web(content, self.kb1)
        data = response.get_json()["data"]
        self.assertTrue(data["deduplicated"])
        self.assertEqual(data["id"], in_flight.id)
        self.assertEqual(Document.query.count(), 1)
        self.assertEqual(IndexTask.query.count(), 0)

    def test_web_upload_creates_new_when_failed_or_absent(self) -> None:
        content = b"web retry"
        self.make_doc(self.kb1, content, status=Document.STATUS_FAILED)
        response = self.upload_web(content, self.kb1)
        data = response.get_json()["data"]
        self.assertFalse(data["deduplicated"])
        self.assertEqual(data["status"], Document.STATUS_PENDING)
        self.assertEqual(IndexTask.query.count(), 1)
        self.assertEqual(Document.query.count(), 2)  # failed 保留 + 新建

    def test_web_upload_kb_isolation_and_legacy_preserved(self) -> None:
        content = b"web kb isolation"
        other = self.make_doc(self.kb2, content, status=Document.STATUS_DONE)
        legacy = self.make_doc(self.kb1, content, status=Document.STATUS_DONE,
                               content_sha256="")
        response = self.upload_web(content, self.kb1)
        data = response.get_json()["data"]
        # kb2 的相同内容不复用；kb1 旧文档哈希为空也不复用 → 新建文档。
        self.assertFalse(data["deduplicated"])
        self.assertNotEqual(data["id"], other.id)
        self.assertNotEqual(data["id"], legacy.id)
        # 旧文档与其它知识库的文档都原样保留。
        self.assertEqual(db.session.get(Document, legacy.id).content_sha256, "")
        self.assertEqual(db.session.get(Document, other.id).status,
                         Document.STATUS_DONE)


class T19IntegrationTests(T19Base):
    def test_integration_reuses_canonical_done_document(self) -> None:
        content = "集成相同内容".encode("utf-8")
        canonical = self.make_doc(self.kb1, content, status=Document.STATUS_DONE,
                                  file_name="canonical.txt")
        principal = self.integration_principal()
        result = self.import_integration(principal, self.kb1, content,
                                         source_message_id="msg-a")
        self.assertTrue(result["deduplicated"])
        self.assertEqual(result["idempotency_source"], "content_sha256")
        self.assertEqual(result["doc_id"], canonical.id)

    def test_integration_reuses_active_document_on_second_import(self) -> None:
        content = "集成在途内容".encode("utf-8")
        principal = self.integration_principal()
        first = self.import_integration(principal, self.kb1, content,
                                        source_message_id="msg-a")
        self.assertFalse(first["deduplicated"])
        doc_count = Document.query.count()
        second = self.import_integration(principal, self.kb1, content,
                                         source_message_id="msg-b")
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["idempotency_source"], "content_sha256")
        self.assertEqual(second["doc_id"], first["doc_id"])
        self.assertEqual(Document.query.count(), doc_count)

    def test_integration_idempotency_key_wins_over_content_dedup(self) -> None:
        content_a = "第一版内容".encode("utf-8")
        content_b = "第二版内容".encode("utf-8")
        principal = self.integration_principal()
        first = self.import_integration(principal, self.kb1, content_a,
                                        source_message_id="stable")
        self.assertFalse(first["deduplicated"])
        second = self.import_integration(principal, self.kb1, content_b,
                                         source_message_id="stable")
        # 同一幂等键、不同内容：幂等键优先，保留首次导入，提示内容不同。
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["doc_id"], first["doc_id"])
        self.assertEqual(second["idempotency_source"], "idempotency_key")
        self.assertTrue(any("different_content" in w for w in second["warnings"]))

    def test_integration_out_of_scope_kb_never_reused(self) -> None:
        content = "越界内容".encode("utf-8")
        # 相同内容只存在于未授权知识库 kb2，且 principal 只授权 kb1。
        self.make_doc(self.kb2, content, status=Document.STATUS_DONE)
        principal = self.integration_principal([self.kb1.id])
        result = self.import_integration(principal, self.kb1, content)
        self.assertFalse(result["deduplicated"])
        self.assertEqual(db.session.get(Document, result["doc_id"]).kb_id,
                         self.kb1.id)


class T19ConcurrencyTests(unittest.TestCase):
    """文件级 SQLite + 进程锁验证并发去重：同一内容只创建一个文档。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.uploads = self.root / "uploads"
        self.uploads.mkdir()
        db_path = self.root / "dedup.sqlite"

        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI=f"sqlite:///{db_path}",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
        )
        db.init_app(self.app)
        with self.app.app_context():
            db.create_all()
            self.kb = KnowledgeBase(name="并发知识库", description="")
            self.admin = User(username="t19_concurrent",
                              password=AuthService.md5("x"), nickname="T19",
                              role="admin", status=1)
            db.session.add_all([self.kb, self.admin])
            db.session.commit()
            self.kb_id = self.kb.id
            self.admin_id = self.admin.id
        self.base_patch = patch("services.document_service.BASE_DIR", str(self.root))
        self.base_patch.start()
        self.addCleanup(self.base_patch.stop)
        self.upload_patch = patch.object(Config, "UPLOAD_DIR", str(self.uploads))
        self.upload_patch.start()
        self.addCleanup(self.upload_patch.stop)
        # 释放 SQLite 文件句柄，否则 Windows 上临时目录清理会因文件占用失败。
        self.addCleanup(self._teardown_db)

    def _teardown_db(self) -> None:
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def test_concurrent_duplicates_create_single_document(self) -> None:
        content = b"concurrent duplicate content"
        results: list[tuple[int, bool]] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def upload() -> None:
            try:
                with self.app.app_context():
                    storage = make_storage(content, "c.txt")
                    barrier.wait()
                    doc, created = DocumentService.dedup_or_save(
                        storage, self.kb_id, self.admin_id)
                    results.append((int(doc.id), bool(created)))
            except BaseException as exc:  # noqa: BLE001 记录线程内异常便于断言
                errors.append(exc)

        threads = [threading.Thread(target=upload) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        ids = [doc_id for doc_id, _created in results]
        created_flags = [created for _doc_id, created in results]
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(sorted(created_flags), [False, True])

        with self.app.app_context():
            self.assertEqual(Document.query.count(), 1)
            self.assertEqual(len(list(self.uploads.iterdir())), 1)


class T19SqlContractTests(unittest.TestCase):
    def test_migration_and_init_sql_contain_content_hash_contract(self) -> None:
        up = (SERVER_DIR / "sql" / "migrations"
              / "20261206_t19_content_dedup_up.sql").read_text(encoding="utf-8")
        down = (SERVER_DIR / "sql" / "migrations"
                / "20261206_t19_content_dedup_down.sql").read_text(encoding="utf-8")
        init = (SERVER_DIR / "sql" / "init.sql").read_text(encoding="utf-8")
        for token in ("content_sha256", "idx_document_kb_hash"):
            self.assertIn(token, up)
            self.assertIn(token, init)
        self.assertIn("ADD COLUMN content_sha256", up)
        self.assertIn("DROP COLUMN content_sha256", down)
        self.assertIn("DROP KEY idx_document_kb_hash", down)
        self.assertEqual(Document.__tablename__, "t_document")
        self.assertIn("content_sha256", [c.name for c in Document.__table__.columns])


if __name__ == "__main__":
    unittest.main(verbosity=2)
