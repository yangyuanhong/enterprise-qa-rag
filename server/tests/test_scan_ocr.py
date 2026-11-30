import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf
from PIL import Image

from services.document_service import DocumentService


class ScanOcrTests(unittest.TestCase):
    def test_contract_page_keeps_native_body_and_reads_image_region(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "contract.pdf"
            image = Path(directory) / "clause.png"
            Image.new("RGB", (400, 240), "white").save(image)
            with pymupdf.open() as pdf:
                page = pdf.new_page()
                page.insert_text((60, 150), "Native contract clause")
                page.insert_image(pymupdf.Rect(60, 220, 460, 460), filename=str(image))
                pdf.save(pdf_path)

            def recognize(path):
                with Image.open(path) as crop:
                    self.assertEqual(crop.size, (800, 480))
                return "Scanned attachment 4827"

            with patch("services.ocr_service.recognize_image", side_effect=recognize) as ocr:
                markdown = DocumentService.extract_text(str(pdf_path), "pdf")
            ocr.assert_called_once()
            self.assertIn("Native contract clause", markdown)
            self.assertIn("Scanned attachment 4827", markdown)

    def test_standalone_image_is_searchable(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "scan.png"
            Image.new("RGB", (100, 100), "white").save(image)
            self.assertTrue(DocumentService.allowed_file(image.name))
            with patch("services.ocr_service.recognize_image", return_value="OCR token"):
                self.assertIn("OCR token", DocumentService.extract_text(str(image), "png"))

    def test_mixed_pdf_keeps_page_order(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "mixed.pdf"
            image = Path(directory) / "page.png"
            Image.new("RGB", (100, 100), "white").save(image)
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((50, 75), "Native page text")
                scanned = pdf.new_page()
                scanned.insert_image(scanned.rect, filename=str(image), keep_proportion=False)
                pdf.save(pdf_path)
            with patch("services.ocr_service.recognize_image", return_value="OCR page text") as ocr:
                markdown = DocumentService.extract_text(str(pdf_path), "pdf")
            ocr.assert_called_once()
            self.assertIn("第 2 页", markdown)
            self.assertLess(markdown.index("Native page text"), markdown.index("OCR page text"))
