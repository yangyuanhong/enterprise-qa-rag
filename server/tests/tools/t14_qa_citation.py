"""52 题隔离问答与引用准确率实测（仅本机 Ollama）。

每题使用独立会话；5 道多轮追问题先在同一会话发一条上下文问题，再发目标
问题，避免把所有题塞进一个会话导致历史串题。所有资料来自
``tests/fixtures``，数据库/Chroma/上传目录固定在 ``tests/.runtime``；模型配置
固定到不存在的隔离路径，provider 只能是本地 ollama，绝不读取真实
``server/model-provider.enc`` 或把资料发往外部 API。

用法（先跑 t01_isolated_run.py --reset 建好隔离索引）：
    $env:PYTHONIOENCODING='utf-8'
    server/.venv/Scripts/python.exe server/tests/tools/t14_qa_citation.py --ids q01,q43
    server/.venv/Scripts/python.exe server/tests/tools/t14_qa_citation.py

引用准确率的定义（报告 summary 里同时给分子/分母）：
* micro precision = 所有 cited=True 来源中，来自预期文件且片段本身包含全部
  expected_anchors 的比例；
* evidence recall = 44 道 answerable 题中，至少有一条引用来源是正确证据的比例；
* no_answer_with_citations = 8 道无答案题中仍挂引用的题数，应为 0。
如果本机 Ollama 不可用或模型未安装，脚本会明确写出错误，不伪造通过。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
TESTS_DIR = SERVER_DIR / "tests"
TOOLS_DIR = TESTS_DIR / "tools"
FIXTURE_DIR = TESTS_DIR / "fixtures"
QUESTION_FILE = FIXTURE_DIR / "t01_questions.json"
T01_RUNTIME = TESTS_DIR / ".runtime"
RUNTIME_DIR = T01_RUNTIME / "t14"
REPORT_FILE = RUNTIME_DIR / "qa_citation.json"
PROGRESS_FILE = RUNTIME_DIR / "qa_citation_progress.jsonl"
PROVIDER_FILE = RUNTIME_DIR / "model-provider.enc"

TEST_DB_NAME = "db_enterprise_qa_t01"
TEST_COLLECTION = "t01_verification"
KB_NAME = "T01 合成资料库"

# 多轮追问题：先在同一会话发上下文题，再发目标题；上下文题不参与评分。
CONTEXT_QUESTIONS = {
    "q43": "q02",
    "q44": "q03",
    "q45": "q15",
    "q46": "q24",
    "q47": "q27",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="52 题隔离问答与引用准确率")
    parser.add_argument("--ids", default="", help="逗号分隔题号，默认全部 52 题")
    parser.add_argument("--report", default=str(REPORT_FILE), help="JSON 报告路径")
    parser.add_argument("--progress", default=str(PROGRESS_FILE),
                        help="逐题 JSONL 进度文件")
    return parser.parse_args()


def prepare_env() -> None:
    os.environ["DB_NAME"] = TEST_DB_NAME
    os.environ["JWT_SECRET"] = "t14-local-jwt-secret-not-for-production-0123456789"
    os.environ["MODEL_PROVIDER_FILE"] = str(PROVIDER_FILE)
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    os.environ["VISION_MODEL"] = ""
    os.environ["APP_ENV"] = "development"
    os.environ["LOG_DIR"] = str(RUNTIME_DIR / "logs")


def guard_isolation(Config) -> None:
    if Config.DB_NAME != TEST_DB_NAME:
        raise SystemExit(f"Config.DB_NAME={Config.DB_NAME!r} 不是 {TEST_DB_NAME!r}")
    runtime = T01_RUNTIME.resolve()
    for label, value in (("Chroma", Config.CHROMA_DIR), ("上传目录", Config.UPLOAD_DIR),
                         ("模型配置", os.environ["MODEL_PROVIDER_FILE"])):
        resolved = Path(value).resolve()
        if not resolved.is_relative_to(runtime):
            raise SystemExit(f"{label} 不在 tests/.runtime 下：{resolved}")
    if PROVIDER_FILE.exists():
        raise SystemExit(f"隔离模型配置路径意外存在文件，拒绝运行：{PROVIDER_FILE}")


def ask(client, headers, session_id: int, question: str) -> dict:
    started = time.time()
    response = client.post(
        "/api/chat/ask",
        json={"session_id": session_id, "question": question},
        headers=headers,
        buffered=True,
    )
    elapsed = round(time.time() - started, 2)
    if response.status_code != 200:
        return {
            "http_status": response.status_code,
            "raw_error": response.data.decode("utf-8", "replace")[:1000],
            "elapsed_sec": elapsed,
            "answer": "",
            "sources": [],
            "errors": [],
            "event_count": 0,
        }
    import t01_isolated_run as t01

    parsed = t01.parse_sse(response.data)
    parsed["http_status"] = 200
    parsed["elapsed_sec"] = elapsed
    return parsed


def main() -> int:
    args = parse_args()
    prepare_env()
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(SERVER_DIR))
    sys.path.insert(0, str(TOOLS_DIR))

    try:
        import t01_isolated_run as t01
        from config import Config

        Config.UPLOAD_DIR = str(T01_RUNTIME / "uploads")
        Config.IMAGE_DIR = str(T01_RUNTIME / "uploads" / "images")
        Config.CHROMA_DIR = str(T01_RUNTIME / "chroma_t01")
        Config.CHROMA_COLLECTION = TEST_COLLECTION
        Config.VISION_MODEL = ""
        guard_isolation(Config)

        from app import create_app
        from models import Document, KnowledgeBase
        from services import model_provider
        from services.agent_service import NOT_FOUND_TEXT

        settings = model_provider.load_settings()
        if settings.get("provider") != "ollama":
            raise SystemExit(f"隔离模型配置 provider={settings.get('provider')!r}，"
                             "拒绝把资料发送到线上 API")

        data = json.loads(QUESTION_FILE.read_text(encoding="utf-8"))
        questions = data["questions"]
        if len(questions) != 52:
            raise SystemExit(f"题集应为 52 题，实际 {len(questions)} 题")
        if args.ids:
            wanted = {item.strip() for item in args.ids.split(",") if item.strip()}
            unknown = wanted - {q["id"] for q in questions}
            if unknown:
                raise SystemExit(f"未知题号：{sorted(unknown)}")
            questions = [q for q in questions if q["id"] in wanted]

        app = create_app()
        app.config.update(TESTING=True)
        with app.app_context():
            kb = (KnowledgeBase.query.filter_by(name=KB_NAME)
                  .order_by(KnowledgeBase.id.desc()).first())
            if kb is None:
                raise SystemExit(f"隔离库中没有 {KB_NAME!r}，请先运行 t01_isolated_run.py --reset")
            docs = Document.query.filter_by(kb_id=kb.id).all()
            ready = [doc for doc in docs if doc.status == Document.STATUS_DONE]
            if not ready:
                raise SystemExit("隔离库中没有已向量化文档，请先运行 t01_isolated_run.py --reset")

            client = app.test_client()
            headers, profile = t01.login(client)
            print(f"[web] login ok: user={profile['username']} role={profile['role']}")

            report: dict = {
                "generated_at": datetime.now(timezone.utc).astimezone().isoformat(
                    timespec="seconds"),
                "mode": "isolated-per-question-qa-citation",
                "isolation": {
                    "db_name": TEST_DB_NAME,
                    "kb_id": kb.id,
                    "chroma_dir": str(Path(Config.CHROMA_DIR).relative_to(SERVER_DIR)
                                      ).replace("\\", "/"),
                    "upload_dir": str(Path(Config.UPLOAD_DIR).relative_to(SERVER_DIR)
                                     ).replace("\\", "/"),
                    "model_provider_file": str(PROVIDER_FILE.relative_to(SERVER_DIR)
                                               ).replace("\\", "/"),
                    "model_provider": "ollama (local only)",
                    "ollama_base_url": Config.OLLAMA_BASE_URL,
                    "llm_model": Config.LLM_MODEL,
                    "embedding_model": Config.EMBEDDING_MODEL,
                    "rerank_model": Config.RERANK_MODEL or "disabled",
                    "docs_ready": len(ready),
                    "real_db_touched": False,
                    "real_chroma_touched": False,
                    "real_uploads_touched": False,
                    "real_model_provider_touched": False,
                },
                "question_set": {
                    "requested": len(questions),
                    "context_questions": {
                        qid: qtext for qid, qtext in CONTEXT_QUESTIONS.items()
                        if any(q["id"] == qid for q in questions)
                    },
                    "session_policy": "每题独立会话；多轮追问题在同会话先发上下文题",
                    "not_found_text": NOT_FOUND_TEXT,
                },
                "questions": [],
                "errors": [],
            }

            progress_path = Path(args.progress).resolve()
            if not progress_path.is_relative_to(RUNTIME_DIR.resolve()):
                raise SystemExit(f"进度文件只能写入 {RUNTIME_DIR}，实际 {progress_path}")
            progress_path.parent.mkdir(parents=True, exist_ok=True)
            progress_path.write_text("", encoding="utf-8")

            for index, question in enumerate(questions, start=1):
                item: dict = {
                    "id": question["id"],
                    "question": question["question"],
                    "kind": question["kind"],
                    "category": question.get("category", ""),
                    "expected_file": question.get("expected_file"),
                    "expected_anchors": question.get("expected_anchors", []),
                    "context_question_id": CONTEXT_QUESTIONS.get(question["id"]),
                    "context_question": None,
                    "context_answer": None,
                    "context_verdict": None,
                }
                try:
                    session_body = client.post(
                        "/api/chat/sessions", headers=headers).get_json()
                    if session_body.get("code") != 0:
                        raise RuntimeError(f"创建会话失败：{session_body}")
                    session_id = session_body["data"]["id"]
                    item["session_id"] = session_id

                    context_id = CONTEXT_QUESTIONS.get(question["id"])
                    if context_id:
                        context_q = next(q for q in data["questions"]
                                         if q["id"] == context_id)
                        context_result = ask(
                            client, headers, session_id, context_q["question"])
                        item["context_question"] = context_q["question"]
                        item["context_answer"] = context_result["answer"][:1200]
                        item["context_verdict"] = t01.evaluate_question(
                            context_q, context_result, NOT_FOUND_TEXT)["verdict"]
                        if context_result.get("http_status") != 200:
                            raise RuntimeError(
                                f"上下文题 HTTP {context_result.get('http_status')}："
                                f"{context_result.get('raw_error', '')[:300]}")

                    result = ask(client, headers, session_id, question["question"])
                    if result.get("http_status") != 200:
                        item.update({
                            "verdict": "error",
                            "http_status": result.get("http_status"),
                            "raw_error": result.get("raw_error", ""),
                            "elapsed_sec": result.get("elapsed_sec"),
                        })
                    else:
                        evaluation = t01.evaluate_question(
                            question, result, NOT_FOUND_TEXT)
                        item.update({
                            "answer": result["answer"],
                            "sources": result["sources"],
                            "source_files": [s.get("file_name") for s in result["sources"]],
                            "sse_errors": result["errors"],
                            "event_count": result["event_count"],
                            "elapsed_sec": result["elapsed_sec"],
                            **evaluation,
                        })
                except Exception as exc:  # noqa: BLE001 记录实际失败，继续下一题
                    item.update({
                        "verdict": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                        "traceback": traceback.format_exc(),
                    })
                    report["errors"].append({"id": question["id"],
                                             "error": item["error"]})
                report["questions"].append(item)
                with progress_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(item, ensure_ascii=False) + "\n")
                print(f"[qa {index}/{len(questions)}] {item['id']}: "
                      f"{item.get('verdict')} ({item.get('elapsed_sec', '-')}s) "
                      f"cited={item.get('cited_source_files', [])}")

            answerable = [q for q in report["questions"]
                          if q.get("kind") == "answerable"]
            no_answer = [q for q in report["questions"]
                         if q.get("kind") == "no_answer"]
            cited_total = sum(q.get("citation_count") or 0 for q in report["questions"])
            cited_correct = sum(q.get("citation_evidence_count") or 0
                                for q in report["questions"])
            report["summary"] = {
                "total": len(report["questions"]),
                "pass": sum(1 for q in report["questions"] if q.get("verdict") == "pass"),
                "partial": sum(1 for q in report["questions"]
                               if q.get("verdict") == "partial"),
                "fail": sum(1 for q in report["questions"] if q.get("verdict") == "fail"),
                "error": sum(1 for q in report["questions"] if q.get("verdict") == "error"),
                "answerable_total": len(answerable),
                "no_answer_total": len(no_answer),
                "citation_total_links": cited_total,
                "citation_total_correct": cited_correct,
                "citation_micro_precision": (round(cited_correct / cited_total, 4)
                                             if cited_total else None),
                "citation_answerable_with_expected_citation": sum(
                    1 for q in answerable if (q.get("citation_recall") or 0) == 1.0),
                "citation_micro_evidence_recall": (round(
                    sum(1 for q in answerable
                        if (q.get("citation_recall") or 0) == 1.0)
                    / len(answerable), 4) if answerable else None),
                "no_answer_with_citations": sum(
                    1 for q in no_answer if (q.get("citation_count") or 0) > 0),
                "context_question_used": sum(
                    1 for q in report["questions"] if q.get("context_question")),
            }
            report_path = Path(args.report).resolve()
            if not report_path.is_relative_to(RUNTIME_DIR.resolve()):
                raise SystemExit(f"报告只能写入 {RUNTIME_DIR}，实际 {report_path}")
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
        (RUNTIME_DIR / "qa_citation_error.json").write_text(
            json.dumps(error, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[error] {error['error']}", file=sys.stderr)
        return 1

    s = report["summary"]
    print("\n=== 52 题隔离问答/引用 ===")
    print(f"qa: total={s['total']} pass={s['pass']} partial={s['partial']} "
          f"fail={s['fail']} error={s['error']}")
    print(f"citation: links={s['citation_total_links']} correct={s['citation_total_correct']} "
          f"micro_precision={s['citation_micro_precision']} "
          f"evidence_recall={s['citation_micro_evidence_recall']} "
          f"no_answer_with_citations={s['no_answer_with_citations']}")
    print(f"report: {Path(args.report).resolve()}")
    return 0 if s["error"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
