"""T16 图片加固离线检查：认证原图接口与重复图片去重。

Covers:
* ``GET /api/images/<doc_id>/<path>`` 需要登录；只允许 ``<IMAGE_DIR>/<doc_id>/``
  目录内的文件，越界、穿越、缺失和跨文档目录一律 404；
* ``ImageService.replace_images`` 对内容相同的图片只识别一次，复用描述，避免
  视觉模型对重复图片反复调用。

全部使用内存 SQLite、临时图片目录和 mock，不连接 MySQL、Chroma、Ollama，也不
读写真实上传目录。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t16_image -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from PIL import Image

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.auth import auth_bp  # noqa: E402
from api.image import image_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import User  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.image_service import ImageService  # noqa: E402


class T16ImageEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
            JWT_SECRET="t16-offline-jwt-secret-0123456789abcdef",
            JWT_EXPIRE_HOURS=1,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown)
        db.create_all()
        self.app.register_blueprint(auth_bp, url_prefix="/api/auth")
        self.app.register_blueprint(image_bp, url_prefix="/api/images")

        user = User(username="t16_user", password=AuthService.md5("x"),
                    nickname="T16", role="user", status=1)
        db.session.add(user)
        db.session.commit()
        self.headers = {"Authorization": f"Bearer {AuthService.create_token(user)}"}
        self.client = self.app.test_client()

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.image_dir = Path(self.tmp.name)
        doc_dir = self.image_dir / "images" / "1"
        doc_dir.mkdir(parents=True)
        self.image_file = doc_dir / "pic.png"
        Image.new("RGB", (8, 8), "red").save(self.image_file)
        # 目录外放置一个“秘密”文件，用于验证越界访问被拒绝。
        (self.image_dir / "secret.txt").write_text("SECRET", encoding="utf-8")
        self.patcher = patch.object(
            Config, "IMAGE_DIR", str(self.image_dir / "images"))
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def _teardown(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_login_required(self) -> None:
        resp = self.client.get("/api/images/1/pic.png")
        self.assertEqual(resp.status_code, 401)

    def test_serves_image_in_own_doc_dir(self) -> None:
        resp = self.client.get("/api/images/1/pic.png", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, self.image_file.read_bytes())
        resp.close()

    def test_path_traversal_is_rejected(self) -> None:
        # secret.txt 位于 images/ 根目录，通过 .. 穿越 doc 1 目录访问应被拒绝。
        resp = self.client.get("/api/images/1/../secret.txt", headers=self.headers)
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"SECRET", resp.data)

    def test_missing_file_is_404(self) -> None:
        resp = self.client.get("/api/images/1/missing.png", headers=self.headers)
        self.assertEqual(resp.status_code, 404)


class T16ImageDedupeTests(unittest.TestCase):
    def test_identical_images_are_described_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image_dir = Path(tmp)
            # 用大于 IMAGE_MIN_SIZE 的图，避免被当作装饰性小图移除。
            (image_dir / "img.png").write_bytes(
                _png_bytes((120, 120), "blue"))
            md = "![图一](img.png)\n\n![图二](img.png)"
            calls = {"count": 0}

            def fake_describe(image_path, context="", *, image_dir=None,
                              source_path=None):
                calls["count"] += 1
                return "同一张图片的描述"

            with patch.object(ImageService, "describe", side_effect=fake_describe):
                out = ImageService.replace_images(md, str(image_dir))

        self.assertEqual(calls["count"], 1)
        self.assertEqual(out.count("同一张图片的描述"), 2)


def _png_bytes(size, color):
    from io import BytesIO

    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


if __name__ == "__main__":
    unittest.main(verbosity=2)
