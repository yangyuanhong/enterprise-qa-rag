"""Generate the synthetic T01 verification fixtures.

All content is fictional and contains no personal, customer, or company data.
The generated files are committed as small binary/text fixtures so tests do not
depend on this generator at run time. Run this script only when the fixture
content or layout needs to change.

Usage (from the repository root):
    server/.venv/Scripts/python.exe server/tests/tools/make_fixtures.py
    # or: cd server && uv run python tests/tools/make_fixtures.py
"""
from __future__ import annotations

import csv
from pathlib import Path

from docx import Document
from docx.shared import Pt
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures"
WINDOWS_SIMHEI = Path(r"C:\Windows\Fonts\simhei.ttf")

READING_NOTES = """番茄工作法读书笔记

一、基本节奏
一个番茄钟包含 25 分钟专注和 5 分钟休息。
每完成 4 个番茄钟，安排一次 15 分钟的长休息。

二、每日计划
每天早晨先写下当天最重要的三件事。
作者建议每天最多完成 8 个番茄钟，避免把日程排满。

三、常见误区
不要在休息时间处理工作消息。
如果被打断，当前番茄钟作废，重新开始。
"""

PROJECT_GUIDE = """# 星河项目发布规范

## 分支约定
- 功能分支：feature/<需求编号>
- 发布分支：release/YYYYMMDD
- 紧急修复：hotfix/<问题编号>

## 发布检查表

| 检查项 | 要求 | 负责人 |
| --- | --- | --- |
| 单元测试 | 全部通过 | 开发 |
| 接口超时重试 | 2 次 | 后端 |
| 回滚脚本 | 发布前演练 | 运维 |

## 版本号
正式版本使用 `v主版本.次版本.修订号`，例如 v1.4.0。
"""

EQUIPMENT_ROWS = [
    ("设备编号", "设备名称", "负责人", "存放位置"),
    ("EQ-204", "光谱仪", "李明", "B 座 302"),
    ("EQ-315", "离心机", "王芳", "B 座 305"),
    ("EQ-407", "恒温箱", "赵强", "C 座 101"),
]

TRAVEL_LINES = [
    "杭州周末旅行计划",
    "",
    "出行日期：2026 年 4 月 12 日至 4 月 14 日",
    "出发地：上海",
    "交通：高铁往返，单程约 1 小时",
    "",
    "预算明细",
    "往返高铁：600 元",
    "住宿两晚：1200 元",
    "餐饮与门票：1400 元",
    "预算总额：3200 元",
    "",
    "行程安排",
    "第一天：西湖骑行，晚上看音乐喷泉",
    "第二天：灵隐寺和龙井村",
    "第三天：河坊街，下午返程",
]

EXPENSE_ROWS = [
    ("日期", "类别", "金额", "备注"),
    ("2026-03-03", "住宿", "350.00", "杭州西湖边酒店"),
    ("2026-03-05", "交通", "128.50", "高铁上海到杭州"),
    ("2026-03-05", "餐饮", "45.50", "午餐"),
    ("2026-03-08", "餐饮", "68.00", "团队午餐"),
    ("2026-03-10", "门票", "80.00", "灵隐寺"),
]


def write_text(name: str, content: str) -> None:
    (FIXTURE_DIR / name).write_text(content, encoding="utf-8", newline="\n")


def make_docx(name: str) -> None:
    doc = Document()
    doc.core_properties.title = "T01 合成设备清单"
    doc.core_properties.author = "T01 fixture generator"
    doc.add_heading("实验室设备借用清单", level=1)
    para = doc.add_paragraph(
        "以下设备仅限在 B 座 302 实验室使用，借用人需在当日 18:00 前归还。"
    )
    para.style.font.size = Pt(11)
    table = doc.add_table(rows=len(EQUIPMENT_ROWS), cols=4)
    table.style = "Table Grid"
    for r, row in enumerate(EQUIPMENT_ROWS):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    doc.add_paragraph("设备故障请联系负责人，并在登记表中记录故障现象。")
    doc.save(FIXTURE_DIR / name)


def make_pdf(name: str) -> None:
    if not WINDOWS_SIMHEI.exists():
        raise SystemExit(f"CJK font not found: {WINDOWS_SIMHEI}")
    pdfmetrics.registerFont(TTFont("SimHei", str(WINDOWS_SIMHEI)))
    path = FIXTURE_DIR / name
    pdf = canvas.Canvas(str(path), pagesize=(595, 842))
    pdf.setTitle("T01 synthetic travel plan")
    pdf.setAuthor("T01 fixture generator")
    pdf.setFont("SimHei", 12)
    y = 790
    for line in TRAVEL_LINES:
        if line:
            pdf.drawString(60, y, line)
        y -= 24
    pdf.showPage()
    pdf.save()


def make_csv(name: str) -> None:
    with (FIXTURE_DIR / name).open("w", encoding="utf-8", newline="") as f:
        csv.writer(f, lineterminator="\n").writerows(EXPENSE_ROWS)


def main() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)

    write_text("t01_reading_notes.txt", READING_NOTES)
    write_text("t01_project_guide.md", PROJECT_GUIDE)
    make_docx("t01_equipment_table.docx")
    make_pdf("t01_travel_plan.pdf")
    make_csv("t01_expenses.csv")

    # Failure fixtures: zero-byte text and a file that claims to be PDF but is not.
    (FIXTURE_DIR / "t01_empty.txt").write_bytes(b"")
    (FIXTURE_DIR / "t01_corrupt.pdf").write_bytes(
        b"%PDF-1.4\nT01 deliberately corrupted fixture, not a real PDF\n"
    )

    for path in sorted(FIXTURE_DIR.iterdir()):
        print(f"{path.name}\t{path.stat().st_size} bytes")


if __name__ == "__main__":
    main()
