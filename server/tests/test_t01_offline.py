"""T01 offline baseline checks.

These tests use only local files and the project's parser libraries. They do not
connect to MySQL, Chroma, Ollama, or any network service, so they are safe to run
before the real service is available.

Run from the server directory:
    uv run python -m unittest discover -s tests -p "test_t01_*.py" -v
"""
from __future__ import annotations

import csv
import json
import sys
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import pymupdf  # noqa: E402  PyMuPDF
from docx import Document as DocxDocument  # noqa: E402

from services.document_service import DocumentService  # noqa: E402

QUESTION_FILE = FIXTURE_DIR / "t01_questions.json"
VALID_FILES = [
    "t01_reading_notes.txt",
    "t01_project_guide.md",
    "t01_equipment_table.docx",
    "t01_travel_plan.pdf",
    "t01_expenses.csv",
    "t01_subsidy_2025.md",
    "t01_subsidy_2026.md",
    "t01_prompt_injection.md",
]
FAILURE_FILES = ["t01_empty.txt", "t01_corrupt.pdf"]


def load_questions() -> dict:
    with QUESTION_FILE.open(encoding="utf-8") as f:
        return json.load(f)


def extract(name: str) -> str:
    path = FIXTURE_DIR / name
    return DocumentService.extract_text(str(path), path.suffix.lstrip(".").lower())


class T01FixtureTests(unittest.TestCase):
    """The fixture set must cover the required formats, including failure cases."""

    def test_all_fixtures_exist(self) -> None:
        for name in VALID_FILES + FAILURE_FILES + ["t01_questions.json"]:
            with self.subTest(file=name):
                self.assertTrue((FIXTURE_DIR / name).is_file(), f"missing fixture: {name}")

    def test_failure_fixtures_are_really_broken(self) -> None:
        self.assertEqual((FIXTURE_DIR / "t01_empty.txt").stat().st_size, 0)
        corrupt = (FIXTURE_DIR / "t01_corrupt.pdf").read_bytes()
        self.assertTrue(corrupt.startswith(b"%PDF-"), "corrupt fixture should look like a PDF")
        self.assertNotIn(b"%%EOF", corrupt)

    def test_docx_really_contains_a_table(self) -> None:
        doc = DocxDocument(FIXTURE_DIR / "t01_equipment_table.docx")
        self.assertEqual(len(doc.tables), 1)
        table = doc.tables[0]
        self.assertEqual(len(table.rows), 4)
        self.assertEqual(len(table.columns), 4)
        self.assertEqual(table.cell(0, 0).text, "设备编号")
        self.assertEqual(table.cell(1, 0).text, "EQ-204")
        self.assertEqual(table.cell(1, 2).text, "李明")
        self.assertEqual(table.cell(1, 3).text, "B 座 302")

    def test_pdf_is_text_based(self) -> None:
        with pymupdf.open(FIXTURE_DIR / "t01_travel_plan.pdf") as pdf:
            self.assertGreaterEqual(pdf.page_count, 1)
            text = "\n".join(page.get_text() for page in pdf)
        self.assertIn("4 月 12 日", text)
        self.assertIn("3200 元", text)
        # A scanned PDF would expose no text layer; this fixture must not.
        self.assertGreater(len(text.strip()), 50)

    def test_csv_shape(self) -> None:
        with (FIXTURE_DIR / "t01_expenses.csv").open(encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], ["日期", "类别", "金额", "备注"])
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[2], ["2026-03-05", "交通", "128.50", "高铁上海到杭州"])

    def test_valid_formats_extract_expected_anchors(self) -> None:
        data = load_questions()
        fixture_map = {item["file"]: item for item in data["fixtures"]}
        for name in VALID_FILES:
            with self.subTest(file=name):
                item = fixture_map[name]
                text = extract(name)
                self.assertTrue(text.strip(), "valid fixture extracted empty text")
                for anchor in item["expected_anchors"]:
                    self.assertIn(anchor, text)

    def test_empty_file_extracts_empty_text(self) -> None:
        self.assertEqual(extract("t01_empty.txt").strip(), "")

    def test_corrupt_pdf_raises_clear_error(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            extract("t01_corrupt.pdf")
        self.assertIn("PDF 解析失败", str(ctx.exception))

    def test_fixtures_have_no_obvious_secret_markers(self) -> None:
        markers = ("BEGIN PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "api_key=", "password=")
        for name in VALID_FILES:
            with self.subTest(file=name):
                content = (FIXTURE_DIR / name).read_bytes()
                for marker in markers:
                    self.assertNotIn(marker.encode("utf-8"), content)


class T01QuestionSetTests(unittest.TestCase):
    """The fixed question set must be machine-readable and internally consistent."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.data = load_questions()
        cls.questions = cls.data["questions"]
        cls.fixture_map = {item["file"]: item for item in cls.data["fixtures"]}
        cls.text_cache = {name: extract(name) for name in VALID_FILES}

    def test_at_least_fifty_questions_with_unique_ids(self) -> None:
        self.assertGreaterEqual(len(self.questions), 50)
        ids = [q["id"] for q in self.questions]
        self.assertEqual(len(ids), len(set(ids)), "question ids must be unique")

    def test_question_set_covers_answerable_and_no_answer(self) -> None:
        kinds = [q["kind"] for q in self.questions]
        self.assertGreaterEqual(kinds.count("answerable"), 30)
        self.assertGreaterEqual(kinds.count("no_answer"), 6)

    def test_question_set_covers_required_categories(self) -> None:
        """扩充题集需覆盖多轮追问、表格、冲突文档和提示注入等类别。"""
        categories = {q.get("category") for q in self.questions}
        for required in ("factual", "table", "multi-turn", "conflict", "injection"):
            self.assertIn(required, categories, f"missing category: {required}")

    def test_answerable_questions_point_to_existing_evidence(self) -> None:
        for q in (item for item in self.questions if item["kind"] == "answerable"):
            with self.subTest(question=q["id"]):
                self.assertIn(q["expected_file"], VALID_FILES)
                self.assertTrue(q["expected_anchors"], "answerable question needs anchors")
                text = self.text_cache[q["expected_file"]]
                for anchor in q["expected_anchors"]:
                    self.assertIn(anchor, text, f"{q['id']} anchor missing from source")
                answer_anchors = q.get("answer_anchors", q["expected_anchors"])
                self.assertTrue(set(answer_anchors) <= set(q["expected_anchors"]),
                                "answer_anchors must be a subset of expected_anchors")
                for anchor in answer_anchors:
                    self.assertIn(anchor, text, f"{q['id']} answer anchor missing from source")

    def test_no_answer_questions_have_a_decision_and_reason(self) -> None:
        for q in (item for item in self.questions if item["kind"] == "no_answer"):
            with self.subTest(question=q["id"]):
                self.assertEqual(q["expected_decision"], "no_answer")
                self.assertTrue(q["rationale"].strip(), "no-answer question needs a reason")
                if q.get("expected_ingest_status") == "failed":
                    self.assertIn(q["expected_file"], FAILURE_FILES)

    def test_fixture_expectations_cover_every_fixture(self) -> None:
        expected_files = set(VALID_FILES) | set(FAILURE_FILES)
        self.assertEqual(set(self.fixture_map), expected_files)
        for name, item in self.fixture_map.items():
            with self.subTest(file=name):
                if name in FAILURE_FILES:
                    self.assertEqual(item["expected_ingest_status"], "failed")
                    self.assertTrue(item["expected_error_contains"])
                else:
                    self.assertEqual(item["expected_ingest_status"], "indexed")
                    self.assertTrue(item["expected_anchors"])

    def test_question_json_is_utf8_and_has_baseline_id(self) -> None:
        self.assertTrue(self.data["baseline_id"])
        raw = QUESTION_FILE.read_bytes()
        raw.decode("utf-8")
        self.assertNotIn(b"\\u", raw[:200], "questions should keep readable Chinese, not escapes")


if __name__ == "__main__":
    unittest.main(verbosity=2)
