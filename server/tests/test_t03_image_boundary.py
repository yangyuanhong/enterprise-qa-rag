"""T03 offline checks: document/image file boundaries and feedback.

The tests build only synthetic files in a temporary directory. They do not read
or delete real uploads, do not call a vision model, and never open a network
location. Network references are plain strings such as ``example.invalid`` and
are rejected before any filesystem or socket operation.

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t03_image_boundary -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf
from PIL import Image

SERVER_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
FIXTURE_DIR = TEST_DIR / "fixtures"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from config import BASE_DIR, Config  # noqa: E402
from models import Document  # noqa: E402
from services.document_service import DocumentService  # noqa: E402
from services.index_version_service import IndexVersionService  # noqa: E402
from services.image_service import (  # noqa: E402
    IMAGE_CORRUPT_MESSAGE,
    IMAGE_EMPTY_MESSAGE,
    IMAGE_MISSING_MESSAGE,
    IMAGE_NETWORK_MESSAGE,
    IMAGE_OUTSIDE_MESSAGE,
    IMAGE_SOURCE_MESSAGE,
    IMAGE_TYPE_MESSAGE,
    ImageService,
    ImageValidationError,
)


class T03SyntheticImageCase(unittest.TestCase):
    """Base case with an isolated document export directory and spare files."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.upload_dir = self.root / "uploads"
        self.image_dir = self.upload_dir / "images" / "1"
        self.image_dir.mkdir(parents=True)
        self.outside_dir = self.root / "outside"
        self.outside_dir.mkdir()

        self.valid_image = self._make_image(self.image_dir / "valid.png")
        self.outside_image = self._make_image(self.outside_dir / "outside.png")
        self.small_image = self._make_image(self.image_dir / "small.png", size=(10, 10))
        self.source_file = self.upload_dir / "source.pdf"
        self.source_file.write_bytes(b"%PDF-1.4 synthetic source")

        # Keep size-dependent assertions stable even if the local .env changes it.
        size_patch = patch.object(Config, "IMAGE_MIN_SIZE", 100)
        size_patch.start()
        self.addCleanup(size_patch.stop)
        # Emulate production layout where the document export dir is inside BASE_DIR,
        # so the rewritten Markdown uses a relative path.
        base_patch = patch("services.image_service.BASE_DIR", str(self.root))
        base_patch.start()
        self.addCleanup(base_patch.stop)

    @staticmethod
    def _make_image(path: Path, size: tuple[int, int] = (200, 200)) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, "white").save(path, format="PNG")
        return path

    def _replace(self, markdown: str, **kwargs):
        return ImageService.replace_images(markdown, str(self.image_dir), **kwargs)


class T03ImageBoundaryTests(T03SyntheticImageCase):
    def test_valid_image_inside_document_dir_is_described_and_kept(self) -> None:
        progress: list[tuple[int, int]] = []
        markdown = f"前言\n![]({self.valid_image})\n后文"
        with patch.object(ImageService, "describe", return_value="合成图表描述") as describe:
            result = self._replace(markdown, on_progress=lambda i, n: progress.append((i, n)))

        self.assertIn("![合成图表描述](", result)
        self.assertNotIn(str(self.valid_image), result)
        self.assertTrue(self.valid_image.is_file())
        self.assertEqual(progress, [(1, 1)])
        describe.assert_called_once()
        self.assertEqual(describe.call_args.args[0], os.path.realpath(self.valid_image))

    def test_relative_filename_and_markdown_title_stay_compatible(self) -> None:
        with patch.object(ImageService, "describe", return_value="兼容描述") as describe:
            result = ImageService.replace_images(
                f'![图](<{self.valid_image.name}> "合成标题")',
                str(self.image_dir),
            )
        self.assertIn("![兼容描述](", result)
        describe.assert_called_once()

    def test_outside_absolute_image_is_not_read_or_deleted(self) -> None:
        markdown = f"![]({self.outside_image})"
        with patch.object(ImageService, "describe") as describe, \
                patch("services.image_service.Image.open") as image_open, \
                patch("services.image_service.os.remove") as remove:
            with self.assertLogs("services.image_service", level="WARNING") as logs:
                result = self._replace(markdown, source_path=str(self.source_file))

        self.assertEqual(result, "")
        describe.assert_not_called()
        image_open.assert_not_called()
        remove.assert_not_called()
        self.assertTrue(self.outside_image.is_file())
        self.assertIn(IMAGE_OUTSIDE_MESSAGE, "\n".join(logs.output))

    def test_parent_traversal_reference_is_rejected(self) -> None:
        # image_dir/../../../outside/outside.png resolves outside the document directory.
        traversed = "../../../outside/outside.png"
        with patch.object(ImageService, "describe") as describe, \
                patch("services.image_service.os.remove") as remove:
            with self.assertLogs("services.image_service", level="WARNING") as logs:
                result = self._replace(f"![]({traversed})")

        self.assertEqual(result, "")
        describe.assert_not_called()
        remove.assert_not_called()
        self.assertTrue(self.outside_image.is_file())
        self.assertIn(IMAGE_OUTSIDE_MESSAGE, "\n".join(logs.output))

    def test_network_references_are_rejected_before_filesystem_access(self) -> None:
        targets = (
            "https://example.invalid/a.png",
            "//example.invalid/share/a.png",
            "file:///C:/Windows/a.png",
            "\\\\?\\C:\\Windows\\a.png",
        )
        with patch("services.image_service.os.path.realpath") as realpath, \
                patch("services.image_service.Image.open") as image_open, \
                patch("services.image_service.os.remove") as remove:
            for target in targets:
                with self.subTest(target=target):
                    with self.assertLogs("services.image_service", level="WARNING") as logs:
                        result = self._replace(f"![]({target})")
                    self.assertEqual(result, "")
                    self.assertIn(IMAGE_NETWORK_MESSAGE, "\n".join(logs.output))
        realpath.assert_not_called()
        image_open.assert_not_called()
        remove.assert_not_called()

    def test_mocked_symlink_escape_is_rejected(self) -> None:
        # The host does not allow creating symlinks without extra privileges, so
        # simulate a link whose realpath resolves outside the document directory.
        link = self.image_dir / "link.png"
        link.write_bytes(self.valid_image.read_bytes())
        real_realpath = os.path.realpath

        def fake_realpath(path):
            if os.path.normcase(os.path.abspath(path)) == os.path.normcase(str(link)):
                return str(self.outside_image)
            return real_realpath(path)

        with patch("services.image_service.os.path.realpath", side_effect=fake_realpath), \
                patch.object(ImageService, "describe") as describe, \
                patch("services.image_service.os.remove") as remove:
            with self.assertLogs("services.image_service", level="WARNING") as logs:
                result = self._replace(f"![]({link})")

        self.assertEqual(result, "")
        describe.assert_not_called()
        remove.assert_not_called()
        self.assertTrue(link.is_file())
        self.assertIn(IMAGE_OUTSIDE_MESSAGE, "\n".join(logs.output))

    def test_uploaded_source_is_never_treated_as_an_image(self) -> None:
        # Even if the source path is inside the export directory, source_path wins.
        source_in_dir = self._make_image(self.image_dir / "uploaded-source.png")
        with patch.object(ImageService, "describe") as describe, \
                patch("services.image_service.os.remove") as remove:
            with self.assertLogs("services.image_service", level="WARNING") as logs:
                result = self._replace(f"![]({source_in_dir})", source_path=str(source_in_dir))

        self.assertEqual(result, "")
        describe.assert_not_called()
        remove.assert_not_called()
        self.assertTrue(source_in_dir.is_file())
        self.assertIn(IMAGE_SOURCE_MESSAGE, "\n".join(logs.output))

    def test_small_decorative_image_is_removed_only_inside_dir(self) -> None:
        with patch.object(ImageService, "describe") as describe:
            result = self._replace(f"![]({self.small_image})")
        self.assertEqual(result, "")
        self.assertFalse(self.small_image.exists())
        describe.assert_not_called()
        self.assertTrue(self.outside_image.is_file())

    def test_small_outside_image_is_not_removed(self) -> None:
        outside_small = self._make_image(self.outside_dir / "small-outside.png", size=(10, 10))
        with patch.object(ImageService, "describe") as describe, \
                patch("services.image_service.os.remove") as remove:
            with self.assertLogs("services.image_service", level="WARNING"):
                result = self._replace(f"![]({outside_small})")
        self.assertEqual(result, "")
        self.assertTrue(outside_small.is_file())
        describe.assert_not_called()
        remove.assert_not_called()

    def test_invalid_image_does_not_block_a_later_valid_image(self) -> None:
        markdown = f"![]({self.outside_image})\n正文\n![]({self.valid_image})"
        with patch.object(ImageService, "describe", return_value="有效描述"):
            with self.assertLogs("services.image_service", level="WARNING"):
                result = self._replace(markdown)
        self.assertIn("![有效描述](", result)
        self.assertNotIn(str(self.outside_image), result)
        self.assertTrue(self.outside_image.is_file())


class T03ImageFeedbackTests(T03SyntheticImageCase):
    def _validate(self, name: str) -> None:
        ImageService.validate_image(str(self.image_dir / name), str(self.image_dir))

    def test_type_empty_missing_and_corrupt_feedback_is_unified(self) -> None:
        (self.image_dir / "note.txt").write_text("not an image", encoding="utf-8")
        (self.image_dir / "empty.png").write_bytes(b"")
        (self.image_dir / "corrupt.png").write_bytes(b"not a png")

        cases = (
            ("note.txt", IMAGE_TYPE_MESSAGE),
            ("empty.png", IMAGE_EMPTY_MESSAGE),
            ("missing.png", IMAGE_MISSING_MESSAGE),
            ("corrupt.png", IMAGE_CORRUPT_MESSAGE),
        )
        for name, message in cases:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ImageValidationError, message):
                    self._validate(name)

    def test_oversize_image_is_rejected_before_decoding(self) -> None:
        big = self.image_dir / "big.png"
        big.write_bytes(b"x" * 128)
        with patch.object(Config, "MAX_CONTENT_LENGTH", 64), \
                patch("services.image_service.Image.open") as image_open:
            with self.assertRaisesRegex(ImageValidationError, "图片大小超过限制"):
                ImageService.validate_image(str(big), str(self.image_dir))
        image_open.assert_not_called()

    def test_invalid_images_are_skipped_without_raising(self) -> None:
        (self.image_dir / "corrupt.png").write_bytes(b"not a png")
        markdown = f"![]({self.image_dir / 'corrupt.png'})"
        with self.assertLogs("services.image_service", level="WARNING") as logs:
            result = self._replace(markdown)
        self.assertEqual(result, "")
        self.assertIn(IMAGE_CORRUPT_MESSAGE, "\n".join(logs.output))

    def test_describe_without_doc_dir_rejects_outside_configured_root(self) -> None:
        with patch.object(Config, "IMAGE_DIR", str(self.upload_dir / "images")):
            with self.assertRaisesRegex(ImageValidationError, IMAGE_OUTSIDE_MESSAGE):
                ImageService.describe(str(self.outside_image))

    def test_document_index_feedback_for_type_missing_empty_and_size(self) -> None:
        empty = self.root / "empty.txt"
        empty.write_bytes(b"")
        oversized = self.root / "oversized.txt"
        oversized.write_bytes(b"x" * 128)

        with self.assertRaisesRegex(ValueError, "文件类型不支持"):
            DocumentService._validate_file_for_index(str(empty), "exe")
        with self.assertRaisesRegex(ValueError, DocumentService.MISSING_FILE_MESSAGE):
            DocumentService._validate_file_for_index(str(self.root / "missing.txt"), "txt")
        with self.assertRaisesRegex(ValueError, DocumentService.EMPTY_FILE_MESSAGE):
            DocumentService._validate_file_for_index(str(empty), "txt")
        with patch.object(Config, "MAX_CONTENT_LENGTH", 64):
            with self.assertRaisesRegex(ValueError, "文件大小超过限制"):
                DocumentService._validate_file_for_index(str(oversized), "txt")

    def test_corrupt_pdf_keeps_clear_t01_compatible_message(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            DocumentService.extract_text(str(FIXTURE_DIR / "t01_corrupt.pdf"), "pdf")
        message = str(ctx.exception)
        self.assertIn(DocumentService.CORRUPT_FILE_MESSAGE, message)
        self.assertIn("PDF 解析失败", message)

    def test_unsupported_extension_message_lists_actual_whitelist(self) -> None:
        self.assertFalse(DocumentService.allowed_file("sample.exe"))
        message = DocumentService.unsupported_type_message()
        self.assertIn("文件类型不支持", message)
        for extension in Config.ALLOWED_EXTENSIONS:
            self.assertIn(extension, message)


class T03ParserCompatibilityTests(T03SyntheticImageCase):
    def test_real_pdf_parser_exported_image_is_processed_and_source_kept(self) -> None:
        pdf = self.root / "synthetic-with-image.pdf"
        document = pymupdf.open()
        page = document.new_page()
        page.insert_image(pymupdf.Rect(50, 50, 370, 250), filename=str(self.valid_image))
        document.save(str(pdf))
        document.close()
        source_bytes = pdf.read_bytes()
        before = {path.resolve() for path in self.image_dir.iterdir()}

        markdown = DocumentService.extract_text(str(pdf), "pdf", str(self.image_dir))
        exported = [path for path in self.image_dir.iterdir()
                    if path.resolve() not in before]
        self.assertIn("![", markdown)
        self.assertTrue(exported, "parser should export the inserted image")

        with patch.object(ImageService, "describe", return_value="真实解析器路径描述"):
            rewritten = ImageService.replace_images(
                markdown, str(self.image_dir), source_path=str(pdf))

        self.assertIn("真实解析器路径描述", rewritten)
        self.assertTrue(pdf.is_file())
        self.assertEqual(pdf.read_bytes(), source_bytes)
        for path in exported:
            self.assertTrue(path.is_file())
            self.assertTrue(path.resolve().is_relative_to(self.image_dir.resolve()))


class T03DocumentIntegrationTests(unittest.TestCase):
    def test_indexing_passes_current_doc_dir_and_source_to_image_service(self) -> None:
        doc = SimpleNamespace(
            id=7,
            kb_id=1,
            file_path="uploads/synthetic.pdf",
            file_type="pdf",
            file_name="synthetic.pdf",
            status=Document.STATUS_PENDING,
            progress="排队中",
            error_msg="",
            chunk_count=0,
            file_size=0,
            active_version_id=None,
            index_generation=0,
        )
        expected_abs = os.path.normpath(os.path.join(BASE_DIR, doc.file_path))
        expected_image_dir = os.path.join(Config.IMAGE_DIR, str(doc.id))
        fake_version = SimpleNamespace(
            id=101, version_no=1, ver_key="7:v1",
            expected_chunk_count=1, chunk_count=1,
            status="writing",
        )
        fake_chunk = SimpleNamespace(page_content="正文", metadata={})

        # T04b 后索引流程包含版本生命周期；这里只验证图片目录/源文件传参，
        # 因此把版本写入、Chroma 校验和切换替换为替身。
        with patch.object(DocumentService, "_validate_file_for_index"), \
                patch.object(DocumentService, "_set_progress"), \
                patch.object(DocumentService, "extract_text", return_value="![]()") as extract, \
                patch.object(ImageService, "enabled", return_value=True), \
                patch.object(ImageService, "replace_images", return_value="正文") as replace, \
                patch("services.document_service.split_markdown", return_value=[fake_chunk]), \
                patch.object(IndexVersionService, "begin_version", return_value=fake_version), \
                patch.object(DocumentService, "_prepare_version_chunks",
                             return_value=["7:v1:c0"]), \
                patch("services.document_service.VectorStore.add_chunks", return_value=1), \
                patch("services.document_service.VectorStore.inspect_version",
                      return_value={"ids": ["7:v1:c0"], "metadatas": [], "count": 1}), \
                patch.object(DocumentService, "_validate_written_version"), \
                patch.object(IndexVersionService, "mark_ready"), \
                patch.object(IndexVersionService, "activate_version"), \
                patch("services.document_service.shutil.rmtree"), \
                patch("services.document_service.os.path.getsize", return_value=123), \
                patch("services.document_service.db.session.commit"), \
                patch("services.document_service.db.session.rollback"):
            result = DocumentService.index_document(doc)

        self.assertIs(result, doc)
        self.assertEqual(doc.status, Document.STATUS_DONE)
        self.assertEqual(doc.progress, "")
        extract.assert_called_once_with(expected_abs, "pdf", expected_image_dir)
        replace.assert_called_once()
        self.assertEqual(replace.call_args.args[0], "![]()")
        self.assertEqual(replace.call_args.args[1], expected_image_dir)
        self.assertEqual(replace.call_args.kwargs["source_path"], expected_abs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
