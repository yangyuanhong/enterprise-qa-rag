"""T07a isolated citation probe.

Runs after ``t01_isolated_run.py --reset`` and reuses the same isolated
``db_enterprise_qa_t01`` database, ``tests/.runtime/chroma_t01`` index and
``tests/.runtime/uploads`` directory. It asks the fixed T01 questions through
the real ``POST /api/chat/ask`` SSE route, so the real MySQL version snapshot,
Chroma retrieval, Ollama models and the real agent path are exercised.

It checks citation invariants, not whether a citation "proves" the answer:
* every answer link maps to a source with in_context=true and cited=true;
* every cited source appears in the answer with the same citation index;
* forged/out-of-context markers never appear in the persisted answer;
* the sources event carries the final answer and history refresh returns it;
* no-answer questions do not display review references as answer citations.

It does not touch the real ``db_enterprise_qa`` database, ``server/chroma_db``,
``server/uploads`` or real accounts, and does not reset any database.

Usage (from the repository root):
    $env:PYTHONIOENCODING='utf-8'
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t01_isolated_run.py --reset
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t07a_citation_probe.py
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime"
REPORT_FILE = RUNTIME_DIR / "t07a" / "citation_probe.json"
QUESTION_FILE = SERVER_DIR / "tests" / "fixtures" / "t01_questions.json"

TEST_DB_NAME = "db_enterprise_qa_t01"
TEST_COLLECTION = "t01_verification"
TEST_USERNAME = "t01_admin"
TEST_PASSWORD = "t01-local-only"  # test-only credential in the isolated DB

CITE_LINK_RE = re.compile(r"\[(\d+)\]\(#cite-([^)\s]+)\)")
RAW_MARKER = "[[cite:"

os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T07a isolated citation probe")
    parser.add_argument("--questions", default="q01,q05,q11",
                        help="comma-separated question ids")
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
        "errors": [event for event in events if event.get("type") == "error"],
        "done": [event for event in events if event.get("type") == "done"],
        "event_count": len(events),
    }


def analyze_citations(answer: str, sources: list[dict]) -> dict:
    """Validate answer links against the backend-provided source flags."""
    issues: list[str] = []
    links = [(int(number), chunk_id)
             for number, chunk_id in CITE_LINK_RE.findall(answer or "")]
    by_chunk = {source.get("chunk_id"): source for source in sources
                if source.get("chunk_id")}
    cited_sources = [source for source in sources
                     if source.get("cited") is True]

    if RAW_MARKER in (answer or ""):
        issues.append("raw_citation_marker_in_answer")

    for number, chunk_id in links:
        source = by_chunk.get(chunk_id)
        if source is None:
            issues.append(f"link_to_unknown_chunk:{chunk_id}")
            continue
        if source.get("in_context") is not True:
            issues.append(f"link_to_out_of_context_chunk:{chunk_id}")
        if source.get("cited") is not True:
            issues.append(f"link_to_uncited_chunk:{chunk_id}")
        if source.get("citation_index") != number:
            issues.append(
                f"citation_index_mismatch:{chunk_id}:"
                f"{source.get('citation_index')}!={number}")

    linked_ids = [chunk_id for _number, chunk_id in links]
    for source in cited_sources:
        if source.get("chunk_id") not in linked_ids:
            issues.append(f"cited_source_missing_from_answer:{source.get('chunk_id')}")

    # First appearances must be numbered 1..N in order; repeats reuse the number.
    first_order = list(dict.fromkeys(linked_ids))
    for expected, chunk_id in enumerate(first_order, start=1):
        source = by_chunk.get(chunk_id) or {}
        if source.get("citation_index") != expected:
            issues.append(
                f"citation_order_mismatch:{chunk_id}:"
                f"{source.get('citation_index')}!={expected}")

    for source in sources:
        if source.get("citation_index") is not None and source.get("cited") is not True:
            issues.append(f"index_without_cited:{source.get('chunk_id')}")

    return {
        "link_count": len(links),
        "linked_chunk_ids": linked_ids,
        "cited_count": len(cited_sources),
        "cited_chunk_ids": [source.get("chunk_id") for source in cited_sources],
        "issues": issues,
        "valid": not issues,
    }


def main() -> int:
    args = parse_args()
    prepare_env()
    sys.path.insert(0, str(SERVER_DIR))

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
    from services.agent_service import NOT_FOUND_TEXT, SYSTEM_PROMPT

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

    data = json.loads(QUESTION_FILE.read_text(encoding="utf-8"))
    wanted = [item.strip() for item in args.questions.split(",") if item.strip()]
    by_id = {question["id"]: question for question in data["questions"]}
    missing = [qid for qid in wanted if qid not in by_id]
    if missing:
        print(f"unknown question ids: {missing}", file=sys.stderr)
        return 1
    questions = [by_id[qid] for qid in wanted]

    session_response = client.post("/api/chat/sessions", headers=headers)
    session_body = session_response.get_json()
    if session_body.get("code") != 0:
        print(f"create session failed: {session_body}", file=sys.stderr)
        return 1
    session_id = session_body["data"]["id"]

    checks: list[dict] = []
    results: list[dict] = []

    def record(name: str, passed: bool, details: dict) -> None:
        checks.append({"name": name, "passed": bool(passed), "details": details})
        print(f"[{'PASS' if passed else 'FAIL'}] {name}: "
              f"{json.dumps(details, ensure_ascii=False)[:400]}")

    for question in questions:
        qid = question["id"]
        started = datetime.now(timezone.utc)
        response = client.post(
            "/api/chat/ask",
            json={"session_id": session_id, "question": question["question"]},
            headers=headers,
            buffered=True,
        )
        elapsed = round((datetime.now(timezone.utc) - started).total_seconds(), 2)
        if response.status_code != 200:
            record(f"{qid}_http", False, {
                "http_status": response.status_code,
                "body": response.data.decode("utf-8", "replace")[:500],
            })
            results.append({"id": qid, "http_status": response.status_code,
                            "elapsed_sec": elapsed})
            continue

        parsed = parse_sse(response.data)
        final_answer = parsed["final_answer"]
        if final_answer is None:
            final_answer = ""
        analysis = analyze_citations(final_answer, parsed["sources"])
        answerable = question["kind"] == "answerable"
        not_found = NOT_FOUND_TEXT in final_answer

        record(f"{qid}_sse_and_citation_integrity",
               bool(parsed["done"]) and not parsed["errors"] and analysis["valid"],
               {
                   "elapsed_sec": elapsed,
                   "event_count": parsed["event_count"],
                   "errors": parsed["errors"],
                   "final_answer_head": final_answer[:300],
                   "sources": len(parsed["sources"]),
                   "cited": analysis["cited_count"],
                   "links": analysis["link_count"],
                   "issues": analysis["issues"],
               })

        if answerable:
            record(f"{qid}_model_outputs_valid_citation",
                   analysis["cited_count"] > 0 and not not_found,
                   {
                       "cited_chunk_ids": analysis["cited_chunk_ids"],
                       "not_found": not_found,
                       "final_answer_head": final_answer[:300],
                   })
        else:
            # A no-answer question may still retrieve near-matches, but they
            # must remain review references and never become answer citations.
            record(f"{qid}_no_answer_recognized", not_found,
                   {"not_found": not_found,
                    "final_answer_head": final_answer[:300]})
            record(f"{qid}_no_answer_has_no_valid_citation",
                   analysis["cited_count"] == 0 and analysis["link_count"] == 0,
                   {
                       "not_found": not_found,
                       "cited_chunk_ids": analysis["cited_chunk_ids"],
                       "sources": len(parsed["sources"]),
                   })
            if not_found:
                record(f"{qid}_not_found_sources_cleared",
                       parsed["sources"] == [] and analysis["link_count"] == 0,
                       {"sources": len(parsed["sources"]),
                        "links": analysis["link_count"]})

        # Refresh history through the public API: same final answer and flags.
        history_response = client.get(
            f"/api/chat/sessions/{session_id}/messages", headers=headers)
        history_body = history_response.get_json()
        assistant = [
            message for message in (history_body.get("data") or [])
            if message.get("role") == "assistant"
        ][-1] if history_body.get("code") == 0 else {}
        history_answer = assistant.get("content")
        history_sources = assistant.get("sources") or []
        record(f"{qid}_history_roundtrip",
               history_body.get("code") == 0
               and history_answer == final_answer
               and history_sources == parsed["sources"],
               {
                   "http_status": history_response.status_code,
                   "content_matches": history_answer == final_answer,
                   "sources_match": history_sources == parsed["sources"],
                   "history_answer_head": (history_answer or "")[:200],
               })

        results.append({
            "id": qid,
            "question": question["question"],
            "kind": question["kind"],
            "elapsed_sec": elapsed,
            "answer": final_answer,
            "sources": parsed["sources"],
            "analysis": analysis,
            "token_text_matches_answer": parsed["token_text"] == final_answer,
            "history_roundtrip": history_answer == final_answer,
        })

    passed = sum(1 for item in checks if item["passed"])
    report = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "mode": "isolated-integration-flask-test-client-real-oss-models",
        "db_name": Config.DB_NAME,
        "chroma_dir": str(Path(Config.CHROMA_DIR).relative_to(SERVER_DIR)).replace("\\", "/"),
        "chroma_collection": Config.CHROMA_COLLECTION,
        "llm_model": Config.LLM_MODEL,
        "embedding_model": Config.EMBEDDING_MODEL,
        "rerank_model": Config.RERANK_MODEL or "disabled",
        "system_prompt_has_citation_rule": "[[cite:" in SYSTEM_PROMPT,
        "real_db_touched": False,
        "real_chroma_touched": False,
        "real_uploads_touched": False,
        "session_id": session_id,
        "checks": checks,
        "results": results,
        "summary": {"passed": passed, "total": len(checks)},
    }
    report_path = Path(args.report).resolve()
    if not report_path.is_relative_to((RUNTIME_DIR / "t07a").resolve()):
        raise SystemExit(
            f"refusing to write report outside tests/.runtime/t07a: {report_path}")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\nT07a citation probe: {passed}/{len(checks)} pass; report={report_path}")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
