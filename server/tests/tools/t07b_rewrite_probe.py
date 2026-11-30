"""T07b isolated multi-turn rewrite probe.

Runs after ``t01_isolated_run.py --reset`` and reuses the same isolated
``db_enterprise_qa_t01`` database, ``tests/.runtime/chroma_t01`` index and
``tests/.runtime/uploads`` directory. It exercises the real
``POST /api/chat/ask`` SSE path with the local Ollama models, and measures the
real retrieval recall before/after rewrite for follow-up questions.

It does not touch the real ``db_enterprise_qa`` database, ``server/chroma_db``,
``server/uploads``, real accounts, or any non-local service.

Usage (from the repository root):
    $env:PYTHONIOENCODING='utf-8'
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t01_isolated_run.py --reset
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t07b_rewrite_probe.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[2]
TOOLS_DIR = Path(__file__).resolve().parent
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime"
REPORT_FILE = RUNTIME_DIR / "t07b" / "rewrite_probe.json"
QUESTION_FILE = SERVER_DIR / "tests" / "fixtures" / "t01_questions.json"

TEST_DB_NAME = "db_enterprise_qa_t01"
TEST_COLLECTION = "t01_verification"
TEST_USERNAME = "t01_admin"
TEST_PASSWORD = "t01-local-only"  # test-only credential in the isolated DB

os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T07b isolated rewrite probe")
    parser.add_argument("--report", default=str(REPORT_FILE))
    return parser.parse_args()


def prepare_env() -> None:
    os.environ["DB_NAME"] = TEST_DB_NAME
    os.environ["JWT_SECRET"] = "t01-local-jwt-secret-not-for-production-0123456789"
    os.environ["VISION_MODEL"] = ""
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"


def parse_sse(raw: bytes) -> dict:
    events = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        try:
            events.append(json.loads(line[5:].strip()))
        except json.JSONDecodeError:
            events.append({"type": "unparsed", "raw": line})
    token_text = "".join(
        event.get("content", "") for event in events
        if event.get("type") == "token")
    sources_event = next(
        (event for event in events if event.get("type") == "sources"), {})
    return {
        "token_text": token_text,
        "final_answer": sources_event.get("answer"),
        "sources": sources_event.get("sources") or [],
        "retrieval_query": sources_event.get("retrieval_query"),
        "query_rewrite": sources_event.get("query_rewrite") or {},
        "errors": [event for event in events if event.get("type") == "error"],
        "done": [event for event in events if event.get("type") == "done"],
        "event_count": len(events),
    }


def normalize(text: str) -> str:
    return "".join((text or "").split())


def hit_summary(hits) -> list[dict]:
    return [{
        "chunk_id": hit.chunk_id,
        "doc_id": hit.doc_id,
        "file_name": hit.file_name,
        "section": hit.section,
        "score": round(float(hit.score), 4) if hit.score is not None else None,
        "score_type": hit.score_type,
        "content": hit.content,
        "content_head": hit.content[:160],
    } for hit in hits]


def recall_snapshot(app, RetrievalService, Config, query: str, kb_id: int) -> dict:
    with app.app_context():
        hits = RetrievalService.search(query, kb_id=kb_id, limit=Config.TOP_K)
    return {"query": query, "hits": hit_summary(hits), "count": len(hits)}


def main() -> int:
    args = parse_args()
    prepare_env()
    sys.path.insert(0, str(SERVER_DIR))
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))

    from config import Config

    if Config.DB_NAME != TEST_DB_NAME:
        print(f"refusing to run: DB_NAME={Config.DB_NAME!r}, expected {TEST_DB_NAME!r}",
              file=sys.stderr)
        return 1

    Config.UPLOAD_DIR = str(RUNTIME_DIR / "uploads")
    Config.IMAGE_DIR = str(RUNTIME_DIR / "uploads" / "images")
    Config.CHROMA_DIR = str(RUNTIME_DIR / "chroma_t01")
    Config.CHROMA_COLLECTION = TEST_COLLECTION
    Config.VISION_MODEL = ""

    from app import create_app
    from extensions import db
    from models import ChatMessage, ChatSession, Document
    from services.agent_service import NOT_FOUND_TEXT
    from services.query_rewrite_service import QueryRewriteService
    from services.retrieval_service import RetrievalService
    from t07a_citation_probe import analyze_citations

    app = create_app()
    app.config.update(TESTING=True)
    client = app.test_client()

    response = client.post("/api/auth/login", json={
        "username": TEST_USERNAME, "password": TEST_PASSWORD})
    body = response.get_json()
    if response.status_code != 200 or body.get("code") != 0:
        print(f"login failed: HTTP {response.status_code} {body}", file=sys.stderr)
        print("run t01_isolated_run.py --reset first", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {body['data']['token']}"}

    with app.app_context():
        docs = {doc.file_name: doc for doc in Document.query.all()}
        missing = [name for name in (
            "t01_reading_notes.txt", "t01_equipment_table.docx", "t01_travel_plan.pdf")
            if name not in docs]
        if missing:
            print(f"missing T01 documents: {missing}; run t01_isolated_run.py --reset first",
                  file=sys.stderr)
            return 1
        kb_id = docs["t01_reading_notes.txt"].kb_id

    fixture = json.loads(QUESTION_FILE.read_text(encoding="utf-8"))
    by_id = {question["id"]: question for question in fixture["questions"]}

    prompts: list[str] = []
    original_invoke = QueryRewriteService._invoke_model

    def capturing_invoke(prompt: str) -> str:
        prompts.append(prompt)
        return original_invoke(prompt)

    def new_session() -> int:
        payload = client.post("/api/chat/sessions", headers=headers).get_json()
        if payload.get("code") != 0:
            raise RuntimeError(f"create session failed: {payload}")
        return payload["data"]["id"]

    def ask(session_id: int, question: str) -> dict:
        started = datetime.now(timezone.utc)
        response = client.post(
            "/api/chat/ask",
            json={"session_id": session_id, "question": question},
            headers=headers,
            buffered=True,
        )
        elapsed = round((datetime.now(timezone.utc) - started).total_seconds(), 2)
        if response.status_code != 200:
            return {
                "question": question,
                "http_status": response.status_code,
                "elapsed_sec": elapsed,
                "error": response.data.decode("utf-8", "replace")[:800],
            }
        parsed = parse_sse(response.data)
        final_answer = parsed["final_answer"] or ""
        analysis = analyze_citations(final_answer, parsed["sources"])
        parsed.update({
            "question": question,
            "http_status": response.status_code,
            "elapsed_sec": elapsed,
            "final_answer": final_answer,
            "analysis": analysis,
        })
        return parsed

    def session_questions(session_id: int, questions: list[str]) -> dict:
        with app.app_context():
            rows = (ChatMessage.query.filter_by(session_id=session_id, role="user")
                    .order_by(ChatMessage.id).all())
        return {
            "expected": questions,
            "stored": [row.content for row in rows],
            "matches": [row.content for row in rows] == questions,
        }

    checks: list[dict] = []
    results: dict = {}

    def record(name: str, passed: bool, details: dict) -> None:
        checks.append({"name": name, "passed": bool(passed), "details": details})
        print(f"[{'PASS' if passed else 'FAIL'}] {name}: "
              f"{json.dumps(details, ensure_ascii=False)[:500]}")

    try:
        with patch.object(QueryRewriteService, "_invoke_model",
                          side_effect=capturing_invoke):
            # Two sessions with different subjects: used both for rewrite
            # behavior and for checking that prompts stay session-local.
            s1 = new_session()
            s2 = new_session()

            s1_q01 = ask(s1, by_id["q01"]["question"])
            results["s1_q01_first_turn"] = s1_q01
            s2_q05 = ask(s2, by_id["q05"]["question"])
            results["s2_q05_first_turn"] = s2_q05

            # S1 follow-up: ellipsis; history is about Pomodoro rest time.
            prompts_before = len(prompts)
            s1_rest = ask(s1, "那休息多久？")
            s1_rest_prompts = prompts[prompts_before:]
            results["s1_rest_followup"] = s1_rest
            s1_rest_recall = {
                "before": recall_snapshot(
                    app, RetrievalService, Config, "那休息多久？", kb_id),
                "after": recall_snapshot(
                    app, RetrievalService, Config,
                    s1_rest.get("retrieval_query") or "那休息多久？", kb_id),
            }
            results["s1_rest_recall"] = s1_rest_recall

            # S2 follow-up: pronoun; history is about EQ-204.
            prompts_before = len(prompts)
            s2_location = ask(s2, "那它存放在哪里？")
            s2_location_prompts = prompts[prompts_before:]
            results["s2_location_followup"] = s2_location
            s2_location_recall = {
                "before": recall_snapshot(
                    app, RetrievalService, Config, "那它存放在哪里？", kb_id),
                "after": recall_snapshot(
                    app, RetrievalService, Config,
                    s2_location.get("retrieval_query") or "那它存放在哪里？", kb_id),
            }
            results["s2_location_recall"] = s2_location_recall

            # S1 independent later turn: q07 has no follow-up signal; it must
            # skip rewrite even though the session already has history.
            s1_q07 = ask(s1, by_id["q07"]["question"])
            results["s1_q07_standalone"] = s1_q07

            # S1 place switch/ellipsis after the Hangzhou question. T01 has no
            # Shanghai data; record recall only, do not claim a correct answer.
            prompts_before = len(prompts)
            s1_shanghai = ask(s1, "那上海呢？")
            s1_shanghai_prompts = prompts[prompts_before:]
            results["s1_shanghai_followup"] = s1_shanghai
            results["s1_shanghai_recall"] = {
                "before": recall_snapshot(
                    app, RetrievalService, Config, "那上海呢？", kb_id),
                "after": recall_snapshot(
                    app, RetrievalService, Config,
                    s1_shanghai.get("retrieval_query") or "那上海呢？", kb_id),
            }

            # S2 timeout fallback in the real path: tiny timeout forces the
            # rewrite call to be abandoned, then retrieval uses the original.
            old_timeout = Config.QUERY_REWRITE_TIMEOUT_SECONDS
            Config.QUERY_REWRITE_TIMEOUT_SECONDS = 0.001
            try:
                s2_fallback = ask(s2, "那负责人是谁？")
            finally:
                Config.QUERY_REWRITE_TIMEOUT_SECONDS = old_timeout
            results["s2_timeout_fallback"] = s2_fallback

            # Verify original questions, not rewritten queries, were persisted.
            s1_questions = session_questions(s1, [
                by_id["q01"]["question"], "那休息多久？",
                by_id["q07"]["question"], "那上海呢？",
            ])
            s2_questions = session_questions(s2, [
                by_id["q05"]["question"], "那它存放在哪里？", "那负责人是谁？",
            ])
            results["s1_stored_questions"] = s1_questions
            results["s2_stored_questions"] = s2_questions

            # Prompt capture: only same-session history may appear.
            s1_rest_prompt = s1_rest_prompts[-1] if s1_rest_prompts else ""
            s2_location_prompt = s2_location_prompts[-1] if s2_location_prompts else ""
            s1_shanghai_prompt = s1_shanghai_prompts[-1] if s1_shanghai_prompts else ""
            results["prompt_observation"] = {
                "s1_rest_prompt_len": len(s1_rest_prompt),
                "s1_rest_has_q01": "一个番茄钟包含多长时间的专注和休息" in s1_rest_prompt,
                "s1_rest_has_s2_marker": "EQ-204" in s1_rest_prompt,
                "s2_location_prompt_len": len(s2_location_prompt),
                "s2_location_has_q05": "EQ-204" in s2_location_prompt,
                "s2_location_has_s1_marker": "番茄" in s2_location_prompt,
                "s1_shanghai_prompt_len": len(s1_shanghai_prompt),
                "s1_shanghai_has_s2_marker": "EQ-204" in s1_shanghai_prompt,
            }

        # ------------------------- assertions -------------------------
        record("first_turn_q01_skips_rewrite",
               s1_q01.get("query_rewrite", {}).get("reason") == "first_turn"
               and s1_q01.get("retrieval_query") == by_id["q01"]["question"],
               {"reason": s1_q01.get("query_rewrite", {}).get("reason"),
                "retrieval_query": s1_q01.get("retrieval_query")})
        record("first_turn_q05_skips_rewrite",
               s2_q05.get("query_rewrite", {}).get("reason") == "first_turn"
               and s2_q05.get("retrieval_query") == by_id["q05"]["question"],
               {"reason": s2_q05.get("query_rewrite", {}).get("reason"),
                "retrieval_query": s2_q05.get("retrieval_query")})

        rest_rewrite = s1_rest.get("query_rewrite", {})
        record("rest_followup_rewritten",
               rest_rewrite.get("reason") == "rewritten"
               and bool(s1_rest.get("retrieval_query"))
               and s1_rest.get("retrieval_query") != "那休息多久？",
               {"reason": rest_rewrite.get("reason"),
                "query": s1_rest.get("retrieval_query"),
                "elapsed_ms": rest_rewrite.get("elapsed_ms"),
                "elapsed_sec": s1_rest.get("elapsed_sec")})
        rest_after = s1_rest_recall["after"]
        rest_hits = rest_after["hits"]
        rest_evidence = any("5分钟" in normalize(hit["content"])
                            for hit in rest_hits)
        record("rest_recall_after_has_expected_evidence",
               rest_evidence,
               {"before": s1_rest_recall["before"]["hits"][:5],
                "after": rest_hits[:5]})
        rest_answer_ok = (
            "5分钟" in normalize(s1_rest.get("final_answer", ""))
            and NOT_FOUND_TEXT not in s1_rest.get("final_answer", ""))
        record("rest_answer_contains_expected_value", rest_answer_ok,
               {"answer": s1_rest.get("final_answer", "")[:400],
                "citations_valid": s1_rest.get("analysis", {}).get("valid"),
                "issues": s1_rest.get("analysis", {}).get("issues")})

        location_rewrite = s2_location.get("query_rewrite", {})
        record("location_followup_rewritten",
               location_rewrite.get("reason") == "rewritten"
               and bool(s2_location.get("retrieval_query"))
               and s2_location.get("retrieval_query") != "那它存放在哪里？",
               {"reason": location_rewrite.get("reason"),
                "query": s2_location.get("retrieval_query"),
                "elapsed_ms": location_rewrite.get("elapsed_ms"),
                "elapsed_sec": s2_location.get("elapsed_sec")})
        location_after = s2_location_recall["after"]
        location_hits = location_after["hits"]
        location_evidence = any(
            "B座302" in normalize(hit["content"]) for hit in location_hits)
        record("location_recall_after_has_expected_evidence",
               location_evidence,
               {"before": s2_location_recall["before"]["hits"][:5],
                "after": location_hits[:5]})
        location_answer_ok = (
            "B座302" in normalize(s2_location.get("final_answer", ""))
            and NOT_FOUND_TEXT not in s2_location.get("final_answer", ""))
        record("location_answer_contains_expected_value", location_answer_ok,
               {"answer": s2_location.get("final_answer", "")[:400],
                "citations_valid": s2_location.get("analysis", {}).get("valid"),
                "issues": s2_location.get("analysis", {}).get("issues")})

        shanghai_rewrite = s1_shanghai.get("query_rewrite", {})
        record("shanghai_followup_rewritten",
               shanghai_rewrite.get("reason") == "rewritten"
               and "上海" in (s1_shanghai.get("retrieval_query") or ""),
               {"reason": shanghai_rewrite.get("reason"),
                "query": s1_shanghai.get("retrieval_query"),
                "elapsed_ms": shanghai_rewrite.get("elapsed_ms"),
                "elapsed_sec": s1_shanghai.get("elapsed_sec")})

        record("standalone_later_turn_skips_rewrite",
               s1_q07.get("query_rewrite", {}).get("reason") == "standalone"
               and s1_q07.get("retrieval_query") == by_id["q07"]["question"],
               {"reason": s1_q07.get("query_rewrite", {}).get("reason"),
                "retrieval_query": s1_q07.get("retrieval_query"),
                "answer": s1_q07.get("final_answer", "")[:300]})

        fallback_rewrite = s2_fallback.get("query_rewrite", {})
        record("timeout_falls_back_to_original_in_real_path",
               fallback_rewrite.get("reason") == "timeout"
               and s2_fallback.get("retrieval_query") == "那负责人是谁？"
               and bool(s2_fallback.get("done")),
               {"reason": fallback_rewrite.get("reason"),
                "retrieval_query": s2_fallback.get("retrieval_query"),
                "elapsed_sec": s2_fallback.get("elapsed_sec"),
                "answer": s2_fallback.get("final_answer", "")[:300]})

        record("rewrite_prompts_stay_session_local",
               not results["prompt_observation"]["s1_rest_has_s2_marker"]
               and results["prompt_observation"]["s1_rest_has_q01"]
               and not results["prompt_observation"]["s2_location_has_s1_marker"]
               and results["prompt_observation"]["s2_location_has_q05"]
               and not results["prompt_observation"]["s1_shanghai_has_s2_marker"],
               results["prompt_observation"])

        record("original_questions_persisted",
               s1_questions["matches"] and s2_questions["matches"],
               {"s1": s1_questions, "s2": s2_questions})

        # Citation integrity for every answer that produced an answer.
        answer_checks = []
        for key in ("s1_q01_first_turn", "s2_q05_first_turn",
                    "s1_rest_followup", "s2_location_followup",
                    "s1_q07_standalone", "s1_shanghai_followup",
                    "s2_timeout_fallback"):
            item = results[key]
            analysis = item.get("analysis") or {}
            answer_checks.append({
                "case": key,
                "valid": analysis.get("valid"),
                "issues": analysis.get("issues"),
                "events": item.get("event_count"),
                "done": bool(item.get("done")),
                "errors": item.get("errors"),
            })
        record("sse_and_citations_remain_valid",
               all(item["done"] and not item["errors"] and item["valid"]
                   for item in answer_checks),
               answer_checks)

        prompt_observation = results["prompt_observation"]
        summary = {
            "checks_passed": sum(1 for item in checks if item["passed"]),
            "checks_total": len(checks),
        }
        report = {
            "generated_at": datetime.now(timezone.utc).astimezone().isoformat(
                timespec="seconds"),
            "mode": "isolated-integration-flask-test-client-real-oss-models",
            "db_name": Config.DB_NAME,
            "chroma_dir": str(Path(Config.CHROMA_DIR).relative_to(
                SERVER_DIR)).replace("\\", "/"),
            "chroma_collection": Config.CHROMA_COLLECTION,
            "llm_model": Config.LLM_MODEL,
            "rewrite_model": Config.QUERY_REWRITE_MODEL or Config.LLM_MODEL,
            "embedding_model": Config.EMBEDDING_MODEL,
            "rerank_model": Config.RERANK_MODEL or "disabled",
            "config": {
                "query_rewrite_enabled": Config.QUERY_REWRITE_ENABLED,
                "query_rewrite_timeout_seconds": old_timeout,
                "query_rewrite_max_chars": Config.QUERY_REWRITE_MAX_CHARS,
                "top_k": Config.TOP_K,
                "history_limit": 6,
            },
            "real_db_touched": False,
            "real_chroma_touched": False,
            "real_uploads_touched": False,
            "sessions": {"s1": s1, "s2": s2},
            "prompt_observation": prompt_observation,
            "results": results,
            "checks": checks,
            "summary": summary,
        }
        report_path = Path(args.report).resolve()
        if not report_path.is_relative_to((RUNTIME_DIR / "t07b").resolve()):
            raise SystemExit(
                f"refusing to write report outside tests/.runtime/t07b: {report_path}")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        print(f"\nT07b rewrite probe: {summary['checks_passed']}/"
              f"{summary['checks_total']} pass; report={report_path}")
        return 0 if summary["checks_passed"] == summary["checks_total"] else 1
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"probe failed before assertions: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

