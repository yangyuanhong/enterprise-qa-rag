"""T20 离线契约检查：图片 OCR 原文的持久化、有界回读与失败分类。

使用内存 SQLite 与临时目录，不连接 MySQL/Chroma/Ollama，也不读取真实上传目录或凭据。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t20_ocr_response -v
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from flask import Flask

import sys

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.integration import integration_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import Document, KnowledgeBase, User  # noqa: E402
from services import ocr_service  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.integration_auth import IntegrationAuthService  # noqa: E402


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class ClassifyTests(unittest.TestCase):
    def test_empty_markers(self) -> None:
        self.assertEqual(ocr_service.classify_ocr_error("图片中未识别到可入库文字"),
                         "empty")

    def test_invalid_image_markers(self) -> None:
        self.assertEqual(ocr_service.classify_ocr_error("图片损坏或无法解析"),
                         "invalid_image")
        self.assertEqual(ocr_service.classify_ocr_error("图片内容必须为 PNG 或 JPEG"),
                         "invalid_image")
        self.assertEqual(ocr_service.classify_ocr_error("图片分辨率过大，请缩小图片后重新上传"),
                         "invalid_image")

    def test_infrastructure_markers(self) -> None:
        self.assertEqual(
            ocr_service.classify_ocr_error("未安装本地 OCR，请按 Windows 安装手册安装 PaddleOCR 后重试"),
            "infrastructure")
        self.assertEqual(ocr_service.classify_ocr_error("本地 OCR 初始化失败，请检查 PaddleOCR 模型和运行环境"),
                         "infrastructure")
        self.assertEqual(ocr_service.classify_ocr_error("本地 OCR 识别失败，请检查模型和文件后重试"),
                         "infrastructure")

    def test_unknown_is_other(self) -> None:
        self.assertEqual(ocr_service.classify_ocr_error("文件大小超过限制"), "other")
        self.assertEqual(ocr_service.classify_ocr_error(""), "other")

    def test_ocr_error_carries_code(self) -> None:
        exc = ocr_service.OcrError("图片中未识别到可入库文字", ocr_service.OCR_STATUS_EMPTY)
        self.assertEqual(exc.code, "empty")
        self.assertEqual(ocr_service.classify_ocr_error(str(exc)), "empty")


class T20AppBase(unittest.TestCase):
    TOKEN = "t20-token-0123456789abcdef"

    def setUp(self) -> None:
        runtime_root = SERVER_DIR / "tests" / ".runtime"
        runtime_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=runtime_root)
        self.tmp_path = Path(self.tmp.name)
        self._old_config = {
            name: getattr(Config, name) for name in (
                "UPLOAD_DIR", "IMAGE_DIR", "INTEGRATION_ENABLED",
                "INTEGRATION_CREDENTIALS_FILE", "INTEGRATION_INBOX_DIR",
                "INTEGRATION_UPLOAD_DIR", "JWT_SECRET", "DB_NAME",
                "OCR_TEXT_MAX_CHARS",
            )
        }
        Config.UPLOAD_DIR = str(self.tmp_path / "uploads")
        Config.IMAGE_DIR = str(self.tmp_path / "uploads" / "images")
        Config.INTEGRATION_ENABLED = True
        Config.INTEGRATION_CREDENTIALS_FILE = str(self.tmp_path / "credentials.json")
        Config.INTEGRATION_INBOX_DIR = str(self.tmp_path / "inbox")
        Config.INTEGRATION_UPLOAD_DIR = str(self.tmp_path / "uploads" / "integration")
        Config.JWT_SECRET = "t20-offline-jwt-secret-0123456789abcdef"
        Config.DB_NAME = "db_enterprise_qa_t20_test"
        Config.OCR_TEXT_MAX_CHARS = 500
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
        self.kb1 = KnowledgeBase(name="授权库", description="")
        self.kb2 = KnowledgeBase(name="未授权库", description="")
        db.session.add_all([self.user, self.kb1, self.kb2])
        db.session.commit()
        self._write_credentials([self.kb1.id])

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

    def _write_credentials(self, kb_ids: list[int]) -> None:
        Path(Config.INTEGRATION_CREDENTIALS_FILE).write_text(json.dumps({
            "clients": [{
                "name": "test-client",
                "token_sha256": sha256_text(self.TOKEN),
                "username": self.user.username,
                "kb_ids": kb_ids,
                "permissions": ["kb:read", "document:read", "document:write"],
            }],
        }), encoding="utf-8")
        self._reset_auth_cache()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.TOKEN}"}

    def _image_doc(self, *, kb_id: int, status: int, ocr_text: str | None = None,
                   error_msg: str = "") -> Document:
        doc = Document(kb_id=kb_id, file_name="scan.png",
                       file_path="tests/.runtime/t20/scan.png", file_type="png",
                       file_size=10, chunk_count=1, status=status,
                       uploaded_by=self.user.id, ocr_text=ocr_text,
                       error_msg=error_msg)
        db.session.add(doc)
        db.session.commit()
        return doc

    def _ocr(self, doc_id: int):
        return self.client.get(f"/api/integration/documents/{doc_id}/ocr",
                               headers=self._headers())


class DocumentOcrTests(T20AppBase):
    def test_available_returns_stored_original_text(self) -> None:
        doc = self._image_doc(kb_id=self.kb1.id, status=Document.STATUS_DONE,
                              ocr_text="第一行\n第二行")
        response = self._ocr(doc.id)
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()["data"]
        self.assertEqual(data["ocr_status"], "available")
        self.assertEqual(data["text"], "第一行\n第二行")
        self.assertFalse(data["truncated"])

    def test_pending_document_is_pending(self) -> None:
        doc = self._image_doc(kb_id=self.kb1.id, status=Document.STATUS_PROCESSING)
        self.assertEqual(self._ocr(doc.id).get_json()["data"]["ocr_status"],
                         "pending")

    def test_failed_empty_is_empty(self) -> None:
        doc = self._image_doc(kb_id=self.kb1.id, status=Document.STATUS_FAILED,
                              error_msg="图片中未识别到可入库文字")
        data = self._ocr(doc.id).get_json()["data"]
        self.assertEqual(data["ocr_status"], "empty")
        self.assertEqual(data["text"], "")

    def test_failed_invalid_image(self) -> None:
        doc = self._image_doc(kb_id=self.kb1.id, status=Document.STATUS_FAILED,
                              error_msg="图片损坏或无法解析")
        self.assertEqual(self._ocr(doc.id).get_json()["data"]["ocr_status"],
                         "invalid_image")

    def test_failed_infrastructure(self) -> None:
        doc = self._image_doc(kb_id=self.kb1.id, status=Document.STATUS_FAILED,
                              error_msg="本地 OCR 初始化失败，请检查 PaddleOCR 模型和运行环境")
        self.assertEqual(self._ocr(doc.id).get_json()["data"]["ocr_status"],
                         "infrastructure")

    def test_failed_unknown_error_normalizes_to_failed(self) -> None:
        doc = self._image_doc(kb_id=self.kb1.id, status=Document.STATUS_FAILED,
                              error_msg="文件大小超过限制")
        self.assertEqual(self._ocr(doc.id).get_json()["data"]["ocr_status"],
                         "failed")

    def test_legacy_done_without_ocr_text_is_unavailable(self) -> None:
        doc = self._image_doc(kb_id=self.kb1.id, status=Document.STATUS_DONE,
                              ocr_text=None)
        data = self._ocr(doc.id).get_json()["data"]
        self.assertEqual(data["ocr_status"], "unavailable")

    def test_non_image_is_not_image(self) -> None:
        doc = Document(kb_id=self.kb1.id, file_name="report.pdf",
                       file_path="tests/.runtime/t20/report.pdf", file_type="pdf",
                       file_size=10, chunk_count=1, status=Document.STATUS_DONE,
                       uploaded_by=self.user.id)
        db.session.add(doc)
        db.session.commit()
        self.assertEqual(self._ocr(doc.id).get_json()["data"]["ocr_status"],
                         "not_image")

    def test_out_of_scope_document_is_403(self) -> None:
        doc = self._image_doc(kb_id=self.kb2.id, status=Document.STATUS_DONE,
                              ocr_text="不该被读到")
        response = self._ocr(doc.id)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["data"]["error_code"], "scope_denied")

    def test_missing_document_is_404(self) -> None:
        response = self._ocr(999999)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["data"]["error_code"], "not_found")

    def test_missing_token_is_401(self) -> None:
        doc = self._image_doc(kb_id=self.kb1.id, status=Document.STATUS_DONE,
                              ocr_text="x")
        response = self.client.get(f"/api/integration/documents/{doc.id}/ocr")
        self.assertEqual(response.status_code, 401)

    def test_bounded_retrieval_is_truncated(self) -> None:
        long_text = "字" * 1200
        doc = self._image_doc(kb_id=self.kb1.id, status=Document.STATUS_DONE,
                              ocr_text=long_text)
        data = self._ocr(doc.id).get_json()["data"]
        self.assertEqual(data["ocr_status"], "available")
        self.assertEqual(len(data["text"]), Config.OCR_TEXT_MAX_CHARS)
        self.assertTrue(data["truncated"])


if __name__ == "__main__":
    unittest.main()
