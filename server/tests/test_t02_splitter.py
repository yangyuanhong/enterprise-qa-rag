"""T02 offline checks: configurable splitting, heading paths, prompt and UI copy.

These tests use only local files and installed parser libraries. They do not
connect to MySQL, Chroma, Ollama, or any network service.

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t02_splitter -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
FIXTURE_DIR = TEST_DIR / "fixtures"
CLIENT_DIR = SERVER_DIR.parent / "client"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from config import Config  # noqa: E402
from services.agent_service import NOT_FOUND_TEXT, SYSTEM_PROMPT  # noqa: E402
from services.document_service import DocumentService  # noqa: E402
from utils.text_splitter import (  # noqa: E402
    SplitConfig,
    split_markdown,
    table_to_docs,
)

META = {"kb_id": 1, "doc_id": 1, "file_name": "test.md"}


def extract(name: str) -> str:
    path = FIXTURE_DIR / name
    return DocumentService.extract_text(str(path), path.suffix.lstrip(".").lower())


def split_fixture(name: str, split_config: SplitConfig | None = None):
    path = FIXTURE_DIR / name
    return split_markdown(
        extract(name),
        path.stem,
        {"kb_id": 1, "doc_id": 1, "file_name": name},
        split_config,
    )


def body_of(doc) -> str:
    """去掉 chunk 第一行的标题路径，只保留实际正文。"""
    return doc.page_content.split("\n", 1)[1]


class T02ConfigValidationTests(unittest.TestCase):
    def test_defaults_keep_t01_values(self) -> None:
        config = SplitConfig()
        self.assertEqual(
            (config.chunk_size, config.chunk_overlap, config.table_chunk_size,
             config.table_chunk_overlap, config.small_table_rows),
            (500, 50, 500, 0, 5),
        )

    def test_invalid_text_length_and_overlap_are_rejected(self) -> None:
        cases = [
            ({"chunk_size": 0}, "CHUNK_SIZE"),
            ({"chunk_size": -1}, "CHUNK_SIZE"),
            ({"chunk_overlap": -1}, "CHUNK_OVERLAP"),
            ({"chunk_size": 100, "chunk_overlap": 100}, "CHUNK_OVERLAP"),
            ({"chunk_size": "500"}, "CHUNK_SIZE"),
        ]
        for kwargs, field in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, field):
                    SplitConfig(**kwargs)

    def test_invalid_table_length_and_overlap_are_rejected(self) -> None:
        cases = [
            ({"table_chunk_size": 0}, "TABLE_CHUNK_SIZE"),
            ({"table_chunk_overlap": -1}, "TABLE_CHUNK_OVERLAP"),
            ({"table_chunk_size": 100, "table_chunk_overlap": 100}, "TABLE_CHUNK_OVERLAP"),
            ({"small_table_rows": -1}, "TABLE_SMALL_ROWS"),
        ]
        for kwargs, field in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, field):
                    SplitConfig(**kwargs)

    def test_from_config_reads_every_split_field(self) -> None:
        config = SimpleNamespace(
            CHUNK_SIZE=300,
            CHUNK_OVERLAP=20,
            TABLE_CHUNK_SIZE=200,
            TABLE_CHUNK_OVERLAP=10,
            TABLE_SMALL_ROWS=3,
        )
        split_config = SplitConfig.from_config(config)
        self.assertEqual(
            (split_config.chunk_size, split_config.chunk_overlap,
             split_config.table_chunk_size, split_config.table_chunk_overlap,
             split_config.small_table_rows),
            (300, 20, 200, 10, 3),
        )

    def test_direct_table_call_validates_parameters(self) -> None:
        header = ["项目", "金额"]
        rows = [["交通", "128.50"]]
        with self.assertRaisesRegex(ValueError, "TABLE_CHUNK_OVERLAP"):
            table_to_docs(header, rows, "费用", META,
                          max_chars=10, overlap_chars=10)


class T02DefaultBehaviorRegressionTests(unittest.TestCase):
    """Defaults must reproduce the T01 chunk counts and heading paths."""

    def test_default_chunk_counts_match_t01_baseline(self) -> None:
        expected = {
            "t01_reading_notes.txt": 4,
            "t01_project_guide.md": 3,
            "t01_equipment_table.docx": 3,
            "t01_travel_plan.pdf": 2,
            "t01_expenses.csv": 1,
        }
        for name, count in expected.items():
            with self.subTest(file=name):
                self.assertEqual(len(split_fixture(name, SplitConfig())), count)

    def test_chinese_docx_table_stays_in_one_chunk_with_heading_path(self) -> None:
        docs = split_fixture("t01_equipment_table.docx", SplitConfig())
        table_docs = [d for d in docs if d.metadata["type"] == "table"]
        self.assertEqual(len(table_docs), 1)
        table = table_docs[0]
        self.assertEqual(
            table.metadata["section"],
            "t01_equipment_table > 实验室设备借用清单",
        )
        for anchor in ("EQ-204", "光谱仪", "李明", "B 座 302"):
            self.assertIn(anchor, table.page_content)

    def test_nested_heading_path_is_kept_and_duplicate_title_removed(self) -> None:
        text = (
            "# 个人笔记\n\n## 学习\n\n### 番茄工作法\n\n"
            "专注二十五分钟，然后休息五分钟。\n"
        )
        docs = split_markdown(text, "个人笔记", META, SplitConfig())
        self.assertTrue(docs)
        expected = "个人笔记 > 学习 > 番茄工作法"
        for doc in docs:
            with self.subTest(doc=doc.page_content[:30]):
                self.assertEqual(doc.metadata["section"], expected)
                self.assertTrue(doc.page_content.startswith(expected + "\n"))

    def test_table_heading_path_is_kept(self) -> None:
        text = (
            "# 个人笔记\n\n## 旅行\n\n"
            "| 项目 | 金额 |\n| --- | --- |\n| 交通 | 3200 元 |\n"
        )
        docs = split_markdown(text, "个人笔记", META, SplitConfig())
        table_docs = [d for d in docs if d.metadata["type"] == "table"]
        self.assertEqual(len(table_docs), 1)
        self.assertEqual(table_docs[0].metadata["section"], "个人笔记 > 旅行")
        self.assertIn("项目: 交通；金额: 3200 元", table_docs[0].page_content)


class T02ConfigurableSplittingTests(unittest.TestCase):
    def test_body_chunk_size_changes_chunk_count_and_boundaries(self) -> None:
        paragraph = "番茄工作法要求专注二十五分钟，然后休息五分钟。" * 3
        text = "# 学习笔记\n\n" + "\n\n".join([paragraph] * 4)
        large = split_markdown(text, "学习笔记", META,
                               SplitConfig(chunk_size=400, chunk_overlap=0))
        small = split_markdown(text, "学习笔记", META,
                               SplitConfig(chunk_size=100, chunk_overlap=0))
        self.assertGreater(len(small), len(large))
        for doc in small:
            self.assertLessEqual(len(body_of(doc)), 100)
        for doc in large:
            self.assertLessEqual(len(body_of(doc)), 400)

    def test_body_overlap_repeats_text_between_adjacent_chunks(self) -> None:
        # 没有标点和空格的连续文本，递归切分器会按固定长度切开，重叠边界可精确断言。
        continuous = "甲乙丙丁戊己庚辛壬癸" * 100
        text = "# 重叠测试\n\n" + continuous
        size, overlap = 120, 30
        zero = split_markdown(text, "重叠测试", META,
                              SplitConfig(chunk_size=size, chunk_overlap=0))
        with_overlap = split_markdown(text, "重叠测试", META,
                                      SplitConfig(chunk_size=size, chunk_overlap=overlap))
        self.assertGreater(len(with_overlap), len(zero))
        pieces = [body_of(d) for d in with_overlap]
        for previous, current in zip(pieces, pieces[1:]):
            self.assertEqual(previous[-overlap:], current[:overlap])

    def test_table_size_and_small_table_rows_change_chunk_count(self) -> None:
        header = ["日期", "事项", "金额"]
        rows = [[f"2026-04-{i:02d}", f"项目{i}说明", f"{i * 10}元"] for i in range(1, 13)]
        context = "旅行 > 费用"
        packed = table_to_docs(header, rows, context, META,
                               small_table_rows=2, max_chars=90, overlap_chars=0)
        whole = table_to_docs(header, rows, context, META,
                              small_table_rows=20, max_chars=90, overlap_chars=0)
        self.assertGreater(len(packed), 1)
        self.assertEqual(len(whole), 1)
        for doc in packed:
            self.assertTrue(doc.page_content.startswith(context + "\n"))
            self.assertIn("row_start", doc.metadata)
            self.assertIn("row_end", doc.metadata)

    def test_table_overlap_leaves_room_for_new_row(self) -> None:
        docs = table_to_docs(
            ["值"], [["a" * 4], ["b" * 8], ["c" * 20]], "资料", META,
            small_table_rows=0, max_chars=13, overlap_chars=9,
        )
        self.assertEqual([body_of(doc) for doc in docs], [
            "值: " + "a" * 4, "值: " + "b" * 8, "值: " + "c" * 20,
        ])

    def test_table_overlap_repeats_rows_between_adjacent_chunks(self) -> None:
        header = ["日期", "事项", "金额"]
        rows = [[f"2026-04-{i:02d}", f"项目{i}说明", f"{i * 10}元"] for i in range(1, 13)]
        context = "旅行 > 费用"
        zero = table_to_docs(header, rows, context, META,
                             small_table_rows=2, max_chars=90, overlap_chars=0)
        overlap = table_to_docs(header, rows, context, META,
                                small_table_rows=2, max_chars=90, overlap_chars=40)
        self.assertGreaterEqual(len(overlap), len(zero))
        overlaps = 0
        for previous, current in zip(overlap, overlap[1:]):
            if current.metadata["row_start"] <= previous.metadata["row_end"]:
                overlaps += 1
        self.assertGreater(overlaps, 0, "adjacent table chunks should share a row")
        self.assertIn("row_start", overlap[0].metadata)

    def test_default_split_path_reads_config_and_changes_output(self) -> None:
        """DocumentService 调用 split_markdown 时不传参数，必须读取 Config 中的新配置。"""
        paragraph = "番茄工作法要求专注二十五分钟，然后休息五分钟。" * 3
        text = "# 学习笔记\n\n" + "\n\n".join([paragraph] * 4)
        with patch.object(Config, "CHUNK_SIZE", 400), patch.object(Config, "CHUNK_OVERLAP", 0):
            large = split_markdown(text, "学习笔记", META)
        with patch.object(Config, "CHUNK_SIZE", 100), patch.object(Config, "CHUNK_OVERLAP", 0):
            small = split_markdown(text, "学习笔记", META)
        self.assertGreater(len(small), len(large))
        for doc in small:
            self.assertLessEqual(len(body_of(doc)), 100)

        # 真实 TXT fixture 也走同一条默认路径，配置变小后片段数应增加。
        with patch.object(Config, "CHUNK_SIZE", 50), patch.object(Config, "CHUNK_OVERLAP", 5):
            fixture_docs = split_fixture("t01_reading_notes.txt")
        self.assertGreater(len(fixture_docs), 4)

        # 真实 DOCX 表格：把 3 行数据表从“小表整表一块”改为按 60 字打包。
        with patch.object(Config, "TABLE_SMALL_ROWS", 0), \
                patch.object(Config, "TABLE_CHUNK_SIZE", 60), \
                patch.object(Config, "TABLE_CHUNK_OVERLAP", 0):
            docx_docs = split_fixture("t01_equipment_table.docx")
        self.assertGreater(
            len([d for d in docx_docs if d.metadata["type"] == "table"]), 1)

        header = "| 日期 | 事项 | 金额 |\n| --- | --- | --- |"
        rows = "\n".join(
            f"| 2026-04-{i:02d} | 项目{i}说明 | {i * 10}元 |" for i in range(1, 13)
        )
        table_text = f"# 表格笔记\n\n## 清单\n\n{header}\n{rows}\n"
        with patch.object(Config, "TABLE_CHUNK_SIZE", 10000), \
                patch.object(Config, "TABLE_SMALL_ROWS", 5):
            whole = split_markdown(table_text, "表格笔记", META)
        with patch.object(Config, "TABLE_CHUNK_SIZE", 80), \
                patch.object(Config, "TABLE_SMALL_ROWS", 2):
            packed = split_markdown(table_text, "表格笔记", META)
        self.assertEqual(len([d for d in whole if d.metadata["type"] == "table"]), 1)
        self.assertGreater(
            len([d for d in packed if d.metadata["type"] == "table"]), 1)

    def test_split_markdown_passes_table_config_through(self) -> None:
        header = "| 日期 | 事项 | 金额 |\n| --- | --- | --- |"
        rows = "\n".join(
            f"| 2026-04-{i:02d} | 项目{i}说明 | {i * 10}元 |" for i in range(1, 13)
        )
        text = f"# 表格笔记\n\n## 清单\n\n{header}\n{rows}\n"
        loose = split_markdown(text, "表格笔记", META,
                               SplitConfig(table_chunk_size=10000))
        tight = split_markdown(text, "表格笔记", META,
                               SplitConfig(table_chunk_size=80, small_table_rows=2))
        loose_tables = [d for d in loose if d.metadata["type"] == "table"]
        tight_tables = [d for d in tight if d.metadata["type"] == "table"]
        self.assertEqual(len(loose_tables), 1)
        self.assertGreater(len(tight_tables), 1)
        for doc in tight_tables:
            self.assertEqual(doc.metadata["section"], "表格笔记 > 清单")


class T02PromptAndCopyTests(unittest.TestCase):
    def test_prompt_covers_personal_life_study_work_and_refusal(self) -> None:
        self.assertIn("个人知识库", SYSTEM_PROMPT)
        for word in ("学习", "工作", "生活"):
            self.assertIn(word, SYSTEM_PROMPT)
        self.assertIn(NOT_FOUND_TEXT, SYSTEM_PROMPT)
        self.assertIn("无关资料", SYSTEM_PROMPT)
        self.assertIn("不得用自身知识补充", SYSTEM_PROMPT)
        for removed in ("示例科技有限公司", "企业知识库", "公司制度", "内部规范"):
            self.assertNotIn(removed, SYSTEM_PROMPT)

    def test_frontend_copy_no_longer_limits_to_company_rules(self) -> None:
        chat = (CLIENT_DIR / "src" / "views" / "chat" / "Chat.vue").read_text(encoding="utf-8")
        login = (CLIENT_DIR / "src" / "views" / "Login.vue").read_text(encoding="utf-8")
        index = (CLIENT_DIR / "index.html").read_text(encoding="utf-8")
        router = (CLIENT_DIR / "src" / "router" / "index.ts").read_text(encoding="utf-8")
        self.assertIn("个人知识库助手", chat)
        self.assertIn("读书笔记", chat)
        self.assertNotIn("公司制度", chat)
        self.assertNotIn("企业知识库", chat)
        self.assertNotIn("试用期", chat)
        self.assertIn("个人知识库问答系统", login)
        self.assertIn("个人知识库问答系统", index)
        self.assertIn("个人知识库问答系统", router)


if __name__ == "__main__":
    unittest.main(verbosity=2)
