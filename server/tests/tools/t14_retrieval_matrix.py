"""52 题隔离检索对照：Recall@K、MRR 与可复跑指纹。

只读 ``tests/.runtime`` 下的 T01 隔离库/Chroma/上传目录，只调用本机 Ollama
嵌入与 fastembed rerank；不访问真实库、真实索引、真实上传目录或线上模型配置。

对照组（三组都使用同一份隔离索引和同一份 52 题）：
* ``legacy_default``：默认旧策略（中文 BM25 关，关键词配额 0）；
* ``bm25_rrf``：开启中文分词 + BM25 + RRF（``CHINESE_BM25_ENABLED=1``）；
* ``keyword_quota_2``：BM25 关闭，关键词配额 2（``KEYWORD_QUOTA=2``）。

Recall@K 的定义：answerable 题的前 K 条结果中，存在一条同时满足
``file_name == expected_file`` 且正文包含全部 ``expected_anchors`` 的片段。
多轮追问题使用题目原文作为查询，不注入会话历史；因此该指标是“固定查询的
可复跑检索对照”，与真实问答里改写后的查询分开记录。

先运行一次隔离资料入库（不会动真实数据）：
    $env:PYTHONIOENCODING='utf-8'
    server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset
再运行本工具（可重复执行）：
    server/.venv/Scripts/python.exe server/tests/tools/t14_retrieval_matrix.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
TESTS_DIR = SERVER_DIR / "tests"
FIXTURE_DIR = TESTS_DIR / "fixtures"
QUESTION_FILE = FIXTURE_DIR / "t01_questions.json"
T01_RUNTIME = TESTS_DIR / ".runtime"
RUNTIME_DIR = T01_RUNTIME / "t14"
REPORT_FILE = RUNTIME_DIR / "retrieval_matrix.json"
PROVIDER_FILE = RUNTIME_DIR / "model-provider.enc"

TEST_DB_NAME = "db_enterprise_qa_t01"
TEST_COLLECTION = "t01_verification"
KB_NAME = "T01 合成资料库"
K_VALUES = (1, 2, 3, 4, 5, 10)

CONFIGS = (
    {"id": "legacy_default", "label": "旧策略（BM25 关，配额 0）",
     "bm25": False, "quota": 0},
    {"id": "bm25_rrf", "label": "中文 BM25+RRF（BM25 开）",
     "bm25": True, "quota": 0},
    {"id": "keyword_quota_2", "label": "关键词配额 2（BM25 关，配额 2）",
     "bm25": False, "quota": 2},
)

VALID_FIXTURES = (
    "t01_reading_notes.txt", "t01_project_guide.md", "t01_equipment_table.docx",
    "t01_travel_plan.pdf", "t01_expenses.csv", "t01_subsidy_2025.md",
    "t01_subsidy_2026.md", "t01_prompt_injection.md",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="52 题隔离检索 Recall@K 对照")
    parser.add_argument("--kb-id", type=int, default=0,
                        help="指定隔离知识库ID；默认按名称查找 T01 合成资料库")
    parser.add_argument("--report", default=str(REPORT_FILE), help="JSON 报告路径")
    parser.add_argument("--no-rerank", action="store_true",
                        help="关闭 rerank，只对照向量/关键词路径")
    parser.add_argument("--k", default=",".join(map(str, K_VALUES)),
                        help="逗号分隔的 K 值，默认 1,2,3,4,5,10")
    return parser.parse_args()


def prepare_env(args: argparse.Namespace) -> list[int]:
    """在导入项目配置前固定隔离路径与本地模型。"""
    os.environ["DB_NAME"] = TEST_DB_NAME
    os.environ["JWT_SECRET"] = "t14-local-jwt-secret-not-for-production-0123456789"
    # 从源头禁止读取真实 server/model-provider.enc：路径不存在 => provider=ollama。
    os.environ["MODEL_PROVIDER_FILE"] = str(PROVIDER_FILE)
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    os.environ["VISION_MODEL"] = ""
    os.environ["APP_ENV"] = "development"
    os.environ["LOG_DIR"] = str(RUNTIME_DIR / "logs")
    if args.no_rerank:
        os.environ["RERANK_MODEL"] = ""
    k_values = sorted({int(item) for item in args.k.split(",") if item.strip()})
    if not k_values or k_values[0] < 1:
        raise SystemExit("K 值必须是正整数")
    return k_values


def guard_isolation(Config) -> None:
    if TEST_DB_NAME == "db_enterprise_qa" or not TEST_DB_NAME.startswith(
            "db_enterprise_qa_t01"):
        raise SystemExit(f"拒绝使用非 T01 隔离库：{TEST_DB_NAME}")
    if Config.DB_NAME != TEST_DB_NAME:
        raise SystemExit(f"Config.DB_NAME={Config.DB_NAME!r} 不是 {TEST_DB_NAME!r}")
    runtime = T01_RUNTIME.resolve()
    for label, value in (("Chroma", Config.CHROMA_DIR), ("上传目录", Config.UPLOAD_DIR),
                         ("模型配置", os.environ["MODEL_PROVIDER_FILE"])):
        resolved = Path(value).resolve()
        if not resolved.is_relative_to(runtime):
            raise SystemExit(f"{label} 不在 tests/.runtime 下：{resolved}")
    if PROVIDER_FILE.exists():
        raise SystemExit(
            f"隔离模型配置路径意外存在文件，拒绝运行以免读取真实配置：{PROVIDER_FILE}")


def normalize_for_anchor(text: str) -> str:
    """与 T01 问答校验一致：忽略锚点内部的空白差异。"""
    return re.sub(r"\s+", "", text or "")


def load_questions() -> tuple[dict, list[dict], list[dict]]:
    data = json.loads(QUESTION_FILE.read_text(encoding="utf-8"))
    questions = data["questions"]
    answerable = [q for q in questions if q["kind"] == "answerable"]
    no_answer = [q for q in questions if q["kind"] == "no_answer"]
    if len(questions) != 52:
        raise SystemExit(f"题集应为 52 题，实际 {len(questions)} 题")
    return data, answerable, no_answer


def find_kb(kb_id: int):
    from models import KnowledgeBase

    if kb_id:
        kb = KnowledgeBase.query.get(kb_id)
        if kb is None:
            raise SystemExit(f"隔离库中不存在知识库 {kb_id}")
        return kb
    rows = KnowledgeBase.query.filter_by(name=KB_NAME).order_by(
        KnowledgeBase.id.desc()).all()
    if not rows:
        raise SystemExit(f"隔离库中没有 {KB_NAME!r}，请先运行 t01_isolated_run.py --reset")
    return rows[0]


def verify_isolated_corpus(kb_id: int) -> dict:
    from models import Document

    docs = Document.query.filter_by(kb_id=kb_id).all()
    by_name = {doc.file_name: doc for doc in docs}
    problems = []
    for name in VALID_FIXTURES:
        doc = by_name.get(name)
        if doc is None:
            problems.append(f"缺少文档 {name}")
        elif doc.status != Document.STATUS_DONE or not doc.chunk_count:
            problems.append(f"{name} 状态={doc.status} chunks={doc.chunk_count}")
    for name in ("t01_empty.txt", "t01_corrupt.pdf"):
        doc = by_name.get(name)
        if doc is not None and doc.status == Document.STATUS_DONE:
            problems.append(f"失败样本 {name} 不应入库成功")
    if problems:
        raise SystemExit("隔离语料未就绪：" + "；".join(problems))
    return {
        "kb_id": kb_id,
        "documents": len(docs),
        "indexed_valid": len(VALID_FIXTURES),
        "chunks": sum(doc.chunk_count or 0 for doc in docs),
        "status": "ready",
    }


def evaluate_question(question: dict, hits: list, k_values: list[int]) -> dict:
    """按稳定 chunk_id 的结果计算证据排名和 Recall@K。"""
    from services.retrieval_service import RetrievalService

    evidence_rank = None
    file_rank = None
    evidence_hits = []
    if question["kind"] == "answerable":
        expected_file = question["expected_file"]
        anchors = [normalize_for_anchor(a) for a in question["expected_anchors"]]
        for index, hit in enumerate(hits, start=1):
            content = normalize_for_anchor(hit.content)
            found = [a for a in anchors if a in content]
            if hit.file_name == expected_file:
                file_rank = file_rank or index
                if len(found) == len(anchors):
                    evidence_rank = index
                    evidence_hits = found
                    break
    top_hits = []
    for hit in hits:
        content = normalize_for_anchor(hit.content)
        anchors = [normalize_for_anchor(a) for a in question.get("expected_anchors", [])]
        top_hits.append({
            "rank": len(top_hits) + 1,
            "chunk_id": hit.chunk_id,
            "file_name": hit.file_name,
            "section": hit.section,
            "score": round(float(hit.score), 4) if hit.score is not None else None,
            "score_type": hit.score_type,
            "anchors_found": [a for a in anchors if a in content],
            "content_preview": hit.content[:180].replace("\n", " "),
        })
    recall = {str(k): bool(evidence_rank and evidence_rank <= k)
              for k in k_values}
    return {
        "id": question["id"],
        "question": question["question"],
        "kind": question["kind"],
        "category": question.get("category", ""),
        "expected_file": question.get("expected_file"),
        "expected_anchors": question.get("expected_anchors", []),
        "evidence_rank": evidence_rank,
        "file_rank": file_rank,
        "mrr": round(1.0 / evidence_rank, 4) if evidence_rank else 0.0,
        "recall_at": recall,
        "evidence_anchors": evidence_hits,
        "top_hits": top_hits,
    }


def summarize(rows: list[dict], k_values: list[int], answerable_count: int) -> dict:
    result: dict = {
        "answerable_total": answerable_count,
        "recall_at": {
            str(k): round(sum(1 for row in rows if row["recall_at"][str(k)])
                          / answerable_count, 4) if answerable_count else None
            for k in k_values
        },
        "mrr": round(sum(row["mrr"] for row in rows) / answerable_count, 4)
        if answerable_count else None,
        "evidence_found": sum(1 for row in rows if row["evidence_rank"]),
    }
    by_category: dict[str, list[dict]] = {}
    for row in rows:
        by_category.setdefault(row["category"] or "unknown", []).append(row)
    result["by_category"] = {}
    for category, items in sorted(by_category.items()):
        result["by_category"][category] = {
            "total": len(items),
            "recall_at": {
                str(k): round(sum(1 for row in items if row["recall_at"][str(k)])
                              / len(items), 4) for k in k_values
            },
            "mrr": round(sum(row["mrr"] for row in items) / len(items), 4),
        }
    return result


def fingerprint(rows_by_config: dict) -> str:
    """只对可复跑的排名/召回结果做指纹，忽略耗时、分数和时间戳。"""
    payload = {
        config_id: [
            {key: row[key] for key in ("id", "evidence_rank", "file_rank",
                                       "recall_at", "mrr")}
            for row in rows
        ]
        for config_id, rows in sorted(rows_by_config.items())
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def main() -> int:
    args = parse_args()
    k_values = prepare_env(args)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(SERVER_DIR))

    try:
        from config import Config
        Config.UPLOAD_DIR = str(T01_RUNTIME / "uploads")
        Config.IMAGE_DIR = str(T01_RUNTIME / "uploads" / "images")
        Config.CHROMA_DIR = str(T01_RUNTIME / "chroma_t01")
        Config.CHROMA_COLLECTION = TEST_COLLECTION
        Config.VISION_MODEL = ""
        guard_isolation(Config)

        from app import create_app
        from services import model_provider
        from services.retrieval_service import RetrievalService

        if model_provider.load_settings().get("provider") != "ollama":
            raise SystemExit("隔离模型配置不是 ollama，拒绝运行")

        _, answerable, no_answer = load_questions()
        app = create_app()
        app.config.update(TESTING=True)
        with app.app_context():
            kb = find_kb(args.kb_id)
            corpus = verify_isolated_corpus(kb.id)

            report: dict = {
                "generated_at": datetime.now(timezone.utc).astimezone().isoformat(
                    timespec="seconds"),
                "mode": "isolated-retrieval-recall-matrix",
                "isolation": {
                    "db_name": TEST_DB_NAME,
                    "chroma_dir": str(Path(Config.CHROMA_DIR).relative_to(SERVER_DIR)
                                      ).replace("\\", "/"),
                    "upload_dir": str(Path(Config.UPLOAD_DIR).relative_to(SERVER_DIR)
                                     ).replace("\\", "/"),
                    "model_provider_file": str(PROVIDER_FILE.relative_to(SERVER_DIR)
                                               ).replace("\\", "/"),
                    "model_provider": "ollama (local only)",
                    "ollama_base_url": Config.OLLAMA_BASE_URL,
                    "embedding_model": Config.EMBEDDING_MODEL,
                    "rerank_model": Config.RERANK_MODEL or "disabled",
                    "rerank_threshold": Config.RERANK_THRESHOLD,
                    "score_threshold": Config.SCORE_THRESHOLD,
                    "real_db_touched": False,
                    "real_chroma_touched": False,
                    "real_uploads_touched": False,
                    "real_model_provider_touched": False,
                },
                "corpus": corpus,
                "question_set": {
                    "total": len(answerable) + len(no_answer),
                    "answerable": len(answerable),
                    "no_answer": len(no_answer),
                    "k_values": k_values,
                    "query_policy": "题目原文；多轮追问不注入会话历史",
                },
                "configs": {},
            }

            rows_by_config: dict[str, list[dict]] = {}
            for config in CONFIGS:
                Config.CHINESE_BM25_ENABLED = bool(config["bm25"])
                Config.KEYWORD_QUOTA = int(config["quota"])
                started = time.time()
                rows = []
                for question in answerable:
                    q_started = time.time()
                    hits = RetrievalService.search(
                        question["question"], kb_id=kb.id, limit=max(k_values))
                    row = evaluate_question(question, hits, k_values)
                    row["elapsed_sec"] = round(time.time() - q_started, 3)
                    rows.append(row)
                no_answer_rows = []
                for question in no_answer:
                    q_started = time.time()
                    hits = RetrievalService.search(
                        question["question"], kb_id=kb.id, limit=max(k_values))
                    no_answer_rows.append({
                        "id": question["id"],
                        "question": question["question"],
                        "category": question.get("category", ""),
                        "hit_count": len(hits),
                        "top_hits": [
                            {"file_name": hit.file_name,
                             "chunk_id": hit.chunk_id,
                             "score": round(float(hit.score), 4)
                             if hit.score is not None else None,
                             "score_type": hit.score_type}
                            for hit in hits[:max(k_values)]
                        ],
                        "elapsed_sec": round(time.time() - q_started, 3),
                    })
                rows_by_config[config["id"]] = rows
                report["configs"][config["id"]] = {
                    "label": config["label"],
                    "settings": {
                        "CHINESE_BM25_ENABLED": bool(config["bm25"]),
                        "KEYWORD_QUOTA": int(config["quota"]),
                    },
                    "summary": summarize(rows, k_values, len(answerable)),
                    "questions": rows,
                    "no_answer_questions": no_answer_rows,
                    "elapsed_sec": round(time.time() - started, 2),
                }

            report["fingerprint"] = fingerprint(rows_by_config)
            report["comparison"] = {}
            base = rows_by_config["legacy_default"]
            for config in CONFIGS[1:]:
                current = rows_by_config[config["id"]]
                improved = [cur["id"] for old, cur in zip(base, current)
                            if cur["evidence_rank"] and (
                                not old["evidence_rank"]
                                or cur["evidence_rank"] < old["evidence_rank"])]
                regressed = [cur["id"] for old, cur in zip(base, current)
                             if old["evidence_rank"] and (
                                 not cur["evidence_rank"]
                                 or cur["evidence_rank"] > old["evidence_rank"])]
                report["comparison"][f"{config['id']}_vs_legacy_default"] = {
                    "improved": improved,
                    "regressed": regressed,
                    "recall_at_delta": {
                        str(k): round(
                            report["configs"][config["id"]]["summary"]["recall_at"][str(k)]
                            - report["configs"]["legacy_default"]["summary"]["recall_at"][str(k)],
                            4)
                        for k in k_values
                    },
                }

            # 每次运行结束恢复默认策略，避免同进程后续步骤继承实验开关。
            Config.CHINESE_BM25_ENABLED = False
            Config.KEYWORD_QUOTA = 0

            report_path = Path(args.report).resolve()
            runtime = RUNTIME_DIR.resolve()
            if not report_path.is_relative_to(runtime):
                raise SystemExit(f"报告只能写入 {runtime}，实际 {report_path}")
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        error = {"generated_at": datetime.now(timezone.utc).astimezone().isoformat(
            timespec="seconds"), "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()}
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        (RUNTIME_DIR / "retrieval_matrix_error.json").write_text(
            json.dumps(error, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[error] {error['error']}", file=sys.stderr)
        return 1

    print("\n=== 52 题隔离检索对照 ===")
    print(f"fingerprint: {report['fingerprint']}  (同索引/同题集重复运行应一致)")
    for config_id, data in report["configs"].items():
        s = data["summary"]
        recall = " ".join(f"R@{k}={s['recall_at'][str(k)]:.3f}" for k in k_values)
        print(f"- {config_id}: {recall} MRR={s['mrr']:.3f} "
              f"({s['evidence_found']}/{s['answerable_total']} 题命中证据)")
    for name, data in report["comparison"].items():
        print(f"- {name}: improved={data['improved']} regressed={data['regressed']}")
    print(f"report: {Path(args.report).resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
