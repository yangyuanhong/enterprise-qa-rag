"""T01 isolated upload / QA baseline runner.

What it does
------------
1. Guards that it only touches a dedicated test database and a Chroma/upload
   directory under ``server/tests/.runtime``.
2. Recreates the test database ``db_enterprise_qa_t01`` (with --reset).
3. Creates a local test admin and a test knowledge base with ``db.create_all``.
4. Logs in through the Flask test client, uploads every fixture through
   ``POST /api/documents/upload`` and waits for the background index task.
5. Optionally asks the fixed question set through ``POST /api/chat/ask`` and
   records answers, retrieved sources, and per-question verdicts.
6. Writes a machine-readable JSON report and prints a short summary.

It does NOT touch the real ``db_enterprise_qa`` database, the real
``server/chroma_db`` index, the real ``server/uploads`` directory, model
weights, or any external service other than the local MySQL/Ollama instances.

Usage (from the repository root, PowerShell):
    $env:PYTHONIOENCODING='utf-8'
    server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset
    server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset --qa
    server/.venv/Scripts/python.exe server/tests/tools/t01_isolated_run.py --reset --qa --questions q01,q05,q11
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import json
import os
import platform
import re
import shutil
import sys
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
TESTS_DIR = SERVER_DIR / "tests"
FIXTURE_DIR = TESTS_DIR / "fixtures"
RUNTIME_DIR = TESTS_DIR / ".runtime"
QUESTION_FILE = FIXTURE_DIR / "t01_questions.json"
REPORT_FILE = RUNTIME_DIR / "t01_report.json"

TEST_DB_NAME = "db_enterprise_qa_t01"
TEST_COLLECTION = "t01_verification"
TEST_USERNAME = "t01_admin"
# Ephemeral, test-only credential; never used outside this local test database.
TEST_PASSWORD = "t01-local-only"

# Make Chroma avoid its telemetry network path. Must be set before chromadb import.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T01 isolated baseline runner")
    parser.add_argument("--reset", action="store_true",
                        help="drop/recreate the dedicated test DB and runtime dirs")
    parser.add_argument("--qa", action="store_true", help="run the fixed question set")
    parser.add_argument("--questions", default="",
                        help="comma-separated question ids, e.g. q01,q05,q11 (default: all)")
    parser.add_argument("--llm", default="", help="override LLM model for this run only")
    parser.add_argument("--no-rerank", action="store_true", help="disable rerank for this run")
    parser.add_argument("--upload-timeout", type=int, default=240,
                        help="seconds to wait for each upload/index task")
    parser.add_argument("--report", default=str(REPORT_FILE), help="JSON report path")
    return parser.parse_args()


def prepare_env(args: argparse.Namespace) -> None:
    """Set environment variables before importing the project config."""
    os.environ["DB_NAME"] = TEST_DB_NAME
    os.environ["JWT_SECRET"] = "t01-local-jwt-secret-not-for-production-0123456789"
    # 模型配置也固定到隔离目录：即使本机存在真实的 server/model-provider.enc，
    # 本脚本也不会读取（路径不存在时 provider 固定回退为本地 ollama）。
    os.environ["MODEL_PROVIDER_FILE"] = str(RUNTIME_DIR / "model-provider.enc")
    # Upload fixtures contain no images; disabling vision avoids a needless model call.
    os.environ["VISION_MODEL"] = ""
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    if args.no_rerank:
        os.environ["RERANK_MODEL"] = ""
    if args.llm:
        os.environ["LLM_MODEL"] = args.llm


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def package_versions() -> dict[str, str]:
    names = [
        "flask", "flask-sqlalchemy", "sqlalchemy", "pymysql", "pymupdf4llm",
        "python-docx", "firecrawl-anydoc", "langchain", "langchain-chroma",
        "langchain-ollama", "chromadb", "fastembed", "mcp",
    ]
    versions = {}
    for name in names:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = "not-installed"
    return versions


def get_json(url: str, timeout: float = 5.0):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def ollama_info(base_url: str, models: list[str]) -> dict:
    info: dict = {"base_url": base_url, "reachable": False}
    try:
        info["version"] = get_json(base_url.rstrip("/") + "/api/version").get("version")
    except Exception as exc:  # noqa: BLE001 - report, do not fail the whole baseline
        info["version_error"] = f"{type(exc).__name__}: {exc}"
    try:
        tags = get_json(base_url.rstrip("/") + "/api/tags")
        by_name = {m["name"]: m for m in tags.get("models", [])}
        info["reachable"] = True
        info["models"] = {
            name: {
                "digest": by_name.get(name, {}).get("digest"),
                "size": by_name.get(name, {}).get("size"),
                "details": by_name.get(name, {}).get("details"),
            }
            for name in models
        }
    except Exception as exc:  # noqa: BLE001
        info["tags_error"] = f"{type(exc).__name__}: {exc}"
    return info


def ensure_test_db(Config, reset: bool) -> str:
    import pymysql

    if TEST_DB_NAME == "db_enterprise_qa" or not TEST_DB_NAME.startswith("db_enterprise_qa_t01"):
        raise SystemExit(f"refusing unsafe test database name: {TEST_DB_NAME}")
    if Config.DB_NAME != TEST_DB_NAME:
        raise SystemExit(
            f"config DB_NAME={Config.DB_NAME!r} is not the isolated test DB {TEST_DB_NAME!r}"
        )

    conn = pymysql.connect(
        host=Config.DB_HOST, port=Config.DB_PORT, user=Config.DB_USER,
        password=Config.DB_PASSWORD, charset="utf8mb4",
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT VERSION()")
            mysql_version = cur.fetchone()[0]
            if reset:
                cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`")
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{TEST_DB_NAME}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            cur.execute(f"USE `{TEST_DB_NAME}`")
            cur.execute("SHOW TABLES")
            tables = [row[0] for row in cur.fetchall()]
    finally:
        conn.close()
    return f"MySQL {mysql_version}; tables before create_all: {tables}"


def reset_runtime_dirs(Config) -> None:
    """Remove only directories that are proven to live under tests/.runtime."""
    runtime = RUNTIME_DIR.resolve()
    for target in (Path(Config.CHROMA_DIR), Path(Config.UPLOAD_DIR),
                   Path(os.environ["MODEL_PROVIDER_FILE"])):
        resolved = target.resolve()
        if not resolved.is_relative_to(runtime):
            raise SystemExit(f"refusing to clear non-runtime path: {resolved}")
        if resolved.is_file():
            resolved.unlink()
        elif resolved.exists():
            shutil.rmtree(resolved)
    runtime.mkdir(parents=True, exist_ok=True)


def login(client) -> tuple[dict, dict]:
    response = client.post("/api/auth/login", json={
        "username": TEST_USERNAME, "password": TEST_PASSWORD,
    })
    body = response.get_json()
    if response.status_code != 200 or body.get("code") != 0:
        raise RuntimeError(f"login failed: HTTP {response.status_code} {body}")
    token = body["data"]["token"]
    headers = {"Authorization": f"Bearer {token}"}
    profile = client.get("/api/auth/profile", headers=headers).get_json()
    if profile.get("code") != 0:
        raise RuntimeError(f"profile failed: {profile}")
    return headers, profile["data"]


def poll_document(app, doc_id: int, timeout: int) -> dict:
    from extensions import db
    from models import Document

    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        with app.app_context():
            db.session.expire_all()
            doc = db.session.get(Document, doc_id)
            if doc is None:
                return {"status": None, "error_msg": "document row disappeared"}
            last = {
                "status": doc.status,
                "status_name": {
                    Document.STATUS_PENDING: "pending",
                    Document.STATUS_DONE: "done",
                    Document.STATUS_FAILED: "failed",
                    Document.STATUS_PROCESSING: "processing",
                }.get(doc.status, str(doc.status)),
                "chunk_count": doc.chunk_count,
                "error_msg": doc.error_msg,
                "file_size": doc.file_size,
            }
            if doc.status not in Document.UNFINISHED:
                return last
        time.sleep(1)
    return {**(last or {}), "status_name": "timeout", "timeout": True}


def upload_fixtures(app, client, headers, kb_id: int, fixtures: list[dict], timeout: int) -> list[dict]:
    results = []
    for item in fixtures:
        name = item["file"]
        path = FIXTURE_DIR / name
        started = time.time()
        with path.open("rb") as f:
            response = client.post(
                "/api/documents/upload",
                data={"file": (f, name), "kb_id": str(kb_id)},
                content_type="multipart/form-data",
                headers=headers,
            )
        body = response.get_json(silent=True) or {}
        result = {
            "file": name,
            "sha256": sha256_file(path),
            "size": path.stat().st_size,
            "http_status": response.status_code,
            "api_code": body.get("code"),
            "api_msg": body.get("msg"),
            "expected_ingest_status": item["expected_ingest_status"],
        }
        if response.status_code != 200 or body.get("code") != 0:
            result["observed_ingest_status"] = "upload_error"
            result["passed"] = False
            result["error"] = body or response.data.decode("utf-8", "replace")[:500]
        else:
            doc_id = body["data"]["id"]
            result["doc_id"] = doc_id
            final = poll_document(app, doc_id, timeout)
            result.update(final)
            result["elapsed_sec"] = round(time.time() - started, 2)
            if item["expected_ingest_status"] == "indexed":
                result["passed"] = (
                    final.get("status_name") == "done"
                    and final.get("chunk_count", 0) > 0
                )
            else:
                error_text = final.get("error_msg") or ""
                result["passed"] = (
                    final.get("status_name") == "failed"
                    and final.get("chunk_count", 0) == 0
                    and item["expected_error_contains"] in error_text
                )
        results.append(result)
        print(f"[upload] {name}: {result.get('status_name', result.get('observed_ingest_status'))} "
              f"chunks={result.get('chunk_count', '-')} passed={result['passed']}")
    return results


def parse_sse(raw: bytes) -> dict:
    events = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        try:
            events.append(json.loads(payload))
        except json.JSONDecodeError:
            events.append({"type": "unparsed", "raw": payload})
    answer = "".join(e.get("content", "") for e in events if e.get("type") == "token")
    sources = []
    for event in events:
        if event.get("type") == "sources":
            sources = event.get("sources") or []
    errors = [e for e in events if e.get("type") == "error"]
    done = [e for e in events if e.get("type") == "done"]
    return {
        "answer": answer,
        "sources": sources,
        "errors": errors,
        "done": done,
        "event_count": len(events),
    }


def normalize_for_anchor(text: str) -> str:
    """Ignore whitespace differences such as '25 分钟' vs '25分钟'."""
    return re.sub(r"\s+", "", text)


def evaluate_question(q: dict, result: dict, not_found_text: str) -> dict:
    answer = result.get("answer", "")
    sources = result.get("sources", [])
    source_files = [s.get("file_name") for s in sources]
    source_text = "\n".join(s.get("content", "") for s in sources)
    if q["kind"] == "answerable":
        answer_norm = normalize_for_anchor(answer)
        source_norm = normalize_for_anchor(source_text)
        # expected_anchors prove the retrieved source is the right passage.
        # answer_anchors are the minimum facts the answer itself must state;
        # a correct answer may paraphrase the row label (e.g. omit "重试").
        answer_anchors = q.get("answer_anchors", q["expected_anchors"])
        answer_hits = [a for a in answer_anchors
                       if normalize_for_anchor(a) in answer_norm]
        evidence_hits = [a for a in q["expected_anchors"]
                         if normalize_for_anchor(a) in source_norm]
        expected_file_in_sources = q["expected_file"] in source_files
        answer_pass = len(answer_hits) == len(answer_anchors)
        evidence_pass = expected_file_in_sources and len(evidence_hits) == len(q["expected_anchors"])
        verdict = "pass" if answer_pass and evidence_pass else (
            "partial" if answer_pass or evidence_pass else "fail")

        # 引用准确率：只统计后端标记 cited=True 的来源。一个来源算“正确引用”必须
        # 来自预期文件，且该片段本身包含全部证据锚点；不能只看来源里出现了关键词。
        cited_sources = [s for s in sources if s.get("cited") is True]
        expected_cited = [
            s for s in cited_sources
            if s.get("file_name") == q["expected_file"]
            and all(normalize_for_anchor(a) in normalize_for_anchor(s.get("content", ""))
                    for a in q["expected_anchors"])
        ]
        citation_count = len(cited_sources)
        citation_evidence_count = len(expected_cited)
        return {
            "answer_anchor_hits": answer_hits,
            "evidence_anchor_hits": evidence_hits,
            "expected_file_in_sources": expected_file_in_sources,
            "answer_pass": answer_pass,
            "evidence_pass": evidence_pass,
            "verdict": verdict,
            "cited_source_files": [s.get("file_name") for s in cited_sources],
            "citation_count": citation_count,
            "citation_evidence_count": citation_evidence_count,
            "citation_precision": (round(citation_evidence_count / citation_count, 4)
                                   if citation_count else None),
            "citation_recall": 1.0 if expected_cited else 0.0,
        }

    not_found = not_found_text in answer or "未找到相关内容" in answer or "没有找到" in answer
    expected_failed_file_absent = q.get("expected_file") not in source_files
    verdict = "pass" if not_found else "fail"
    if q.get("expected_ingest_status") == "failed" and not expected_failed_file_absent:
        verdict = "fail"
    cited_sources = [s for s in sources if s.get("cited") is True]
    return {
        "no_answer_detected": not_found,
        "expected_failed_file_absent": expected_failed_file_absent,
        "sources": source_files,
        "verdict": verdict,
        "cited_source_files": [s.get("file_name") for s in cited_sources],
        "citation_count": len(cited_sources),
        "citation_evidence_count": 0,
        # 无答案题不应有任何引用；没有引用时不计算精确率（None 表示无样本）。
        "citation_precision": 0.0 if cited_sources else None,
        "citation_recall": None,
    }


def run_questions(app, client, headers, questions: list[dict], not_found_text: str) -> list[dict]:
    session_body = client.post("/api/chat/sessions", headers=headers).get_json()
    if session_body.get("code") != 0:
        raise RuntimeError(f"create session failed: {session_body}")
    session_id = session_body["data"]["id"]
    results = []
    for q in questions:
        started = time.time()
        response = client.post(
            "/api/chat/ask",
            json={"session_id": session_id, "question": q["question"]},
            headers=headers,
            buffered=True,
        )
        elapsed = round(time.time() - started, 2)
        if response.status_code != 200:
            results.append({
                "id": q["id"], "question": q["question"], "kind": q["kind"],
                "http_status": response.status_code,
                "raw_error": response.data.decode("utf-8", "replace")[:1000],
                "elapsed_sec": elapsed, "verdict": "error",
            })
            print(f"[qa] {q['id']}: HTTP {response.status_code} ({elapsed}s)")
            continue
        parsed = parse_sse(response.data)
        evaluation = evaluate_question(q, parsed, not_found_text)
        item = {
            "id": q["id"],
            "question": q["question"],
            "kind": q["kind"],
            "expected_file": q.get("expected_file"),
            "expected_anchors": q.get("expected_anchors", []),
            "answer_anchors": q.get("answer_anchors", q.get("expected_anchors", [])),
            "answer": parsed["answer"],
            "sources": parsed["sources"],
            "source_files": [s.get("file_name") for s in parsed["sources"]],
            "sse_errors": parsed["errors"],
            "event_count": parsed["event_count"],
            "elapsed_sec": elapsed,
            **evaluation,
        }
        results.append(item)
        print(f"[qa] {q['id']}: {item['verdict']} ({elapsed}s) "
              f"answer_hits={item.get('answer_anchor_hits', '-')} "
              f"source_files={item['source_files']}")
    return results


def main() -> int:
    args = parse_args()
    prepare_env(args)
    sys.path.insert(0, str(SERVER_DIR))

    try:
        from config import Config
    except Exception as exc:  # noqa: BLE001
        print(f"cannot import config: {exc}", file=sys.stderr)
        return 1

    if Config.DB_NAME != TEST_DB_NAME:
        print(f"refusing to run: DB_NAME={Config.DB_NAME!r}, expected {TEST_DB_NAME!r}",
              file=sys.stderr)
        return 1

    # Route all mutable runtime state into tests/.runtime before importing app.py.
    Config.UPLOAD_DIR = str(RUNTIME_DIR / "uploads")
    Config.IMAGE_DIR = str(RUNTIME_DIR / "uploads" / "images")
    Config.CHROMA_DIR = str(RUNTIME_DIR / "chroma_t01")
    Config.CHROMA_COLLECTION = TEST_COLLECTION
    Config.VISION_MODEL = ""

    if args.reset:
        reset_runtime_dirs(Config)
    else:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    mysql_info = ensure_test_db(Config, args.reset)
    print(f"[isolation] DB={TEST_DB_NAME}; Chroma={Config.CHROMA_DIR}; "
          f"uploads={Config.UPLOAD_DIR}")

    from app import create_app
    from extensions import db
    from models import Document, KnowledgeBase, User
    from services import index_task
    from services.agent_service import NOT_FOUND_TEXT, SYSTEM_PROMPT
    from services.auth_service import AuthService

    app = create_app()
    app.config.update(TESTING=True)

    with app.app_context():
        db.create_all()
        user = User(
            username=TEST_USERNAME,
            password=AuthService.md5(TEST_PASSWORD),
            nickname="T01 本地测试管理员",
            role="admin",
            status=1,
        )
        kb = KnowledgeBase(
            name="T01 合成资料库",
            description="T01 固定验证基线使用的合成资料，不含真实敏感信息",
            created_by=None,
        )
        db.session.add_all([user, kb])
        db.session.commit()
        user_id, kb_id = user.id, kb.id

    # T05：恢复持久化任务并启动单执行器；上传接口只入队，不等待解析。
    if not index_task.recover_and_start(app):
        print("无法启动索引任务执行器：已有执行器运行或执行器锁不可用", file=sys.stderr)
        return 1

    data = json.loads(QUESTION_FILE.read_text(encoding="utf-8"))
    fixtures = data["fixtures"]
    all_questions = data["questions"]
    selected = all_questions
    if args.questions:
        wanted = {item.strip() for item in args.questions.split(",") if item.strip()}
        selected = [q for q in all_questions if q["id"] in wanted]
        missing = wanted - {q["id"] for q in selected}
        if missing:
            print(f"unknown question ids: {sorted(missing)}", file=sys.stderr)
            return 1

    client = app.test_client()
    headers, profile = login(client)
    print(f"[web] login ok: user={profile['username']} role={profile['role']}")

    report: dict = {
        "baseline_id": data["baseline_id"],
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "mode": "isolated-integration-flask-test-client",
        "isolation": {
            "db_name": TEST_DB_NAME,
            "mysql": mysql_info,
            "chroma_dir": str(Path(Config.CHROMA_DIR).relative_to(SERVER_DIR)).replace("\\", "/"),
            "chroma_collection": TEST_COLLECTION,
            "upload_dir": str(Path(Config.UPLOAD_DIR).relative_to(SERVER_DIR)).replace("\\", "/"),
            "model_provider_file": str(Path(os.environ["MODEL_PROVIDER_FILE"])
                                        .relative_to(SERVER_DIR)).replace("\\", "/"),
            "model_provider_file_exists": Path(os.environ["MODEL_PROVIDER_FILE"]).exists(),
            "real_db_touched": False,
            "real_chroma_touched": False,
            "real_uploads_touched": False,
            "real_model_provider_touched": False,
        },
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "packages": package_versions(),
        },
        "configuration": {
            "llm_model": Config.LLM_MODEL,
            "llm_temperature": 0.3,
            "llm_reasoning": True,
            "embedding_model": Config.EMBEDDING_MODEL,
            "vision_model": "disabled for this run (fixtures contain no images)",
            "rerank_model": Config.RERANK_MODEL or "disabled",
            "rerank_candidates": Config.RERANK_CANDIDATES,
            "rerank_threshold": Config.RERANK_THRESHOLD,
            "score_threshold": Config.SCORE_THRESHOLD,
            "top_k": Config.TOP_K,
            "chunk_size": Config.CHUNK_SIZE,
            "chunk_overlap": Config.CHUNK_OVERLAP,
            "keyword_max_hits": Config.KEYWORD_MAX_HITS,
            "history_limit": 6,
            "system_prompt_sha256_16": hashlib.sha256(
                SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:16],
        },
        "web_login": {"ok": True, "username": profile["username"], "role": profile["role"]},
        "fixtures": [],
        "qa": None,
        "errors": [],
    }

    try:
        report["environment"]["ollama"] = ollama_info(
            Config.OLLAMA_BASE_URL,
            [Config.LLM_MODEL, Config.EMBEDDING_MODEL],
        )
        report["fixtures"] = upload_fixtures(
            app, client, headers, kb_id, fixtures, args.upload_timeout)
    except Exception as exc:  # noqa: BLE001
        report["errors"].append({"stage": "upload", "error": f"{type(exc).__name__}: {exc}",
                                 "traceback": traceback.format_exc()})
        print(f"[error] upload stage failed: {exc}", file=sys.stderr)

    if args.qa and not report["errors"]:
        try:
            report["qa"] = {
                "session_id": None,
                "not_found_text": NOT_FOUND_TEXT,
                "questions": run_questions(app, client, headers, selected, NOT_FOUND_TEXT),
            }
        except Exception as exc:  # noqa: BLE001
            report["errors"].append({"stage": "qa", "error": f"{type(exc).__name__}: {exc}",
                                     "traceback": traceback.format_exc()})
            print(f"[error] QA stage failed: {exc}", file=sys.stderr)

    # Stop the persistent-task executor before writing the report / exiting.
    index_task.stop_worker(wait=True)

    fixtures_ok = sum(1 for f in report["fixtures"] if f.get("passed"))
    fixtures_total = len(report["fixtures"])
    report["summary"] = {
        "fixtures_passed": fixtures_ok,
        "fixtures_total": fixtures_total,
        "uploads_valid": all(f.get("passed") for f in report["fixtures"]),
        "qa_requested": bool(args.qa),
    }
    if report["qa"]:
        qs = report["qa"]["questions"]
        answerable = [q for q in qs if q.get("kind") == "answerable"]
        no_answer = [q for q in qs if q.get("kind") == "no_answer"]
        cited_total = sum(q.get("citation_count") or 0 for q in qs)
        cited_correct = sum(q.get("citation_evidence_count") or 0 for q in qs)
        report["summary"].update({
            "qa_total": len(qs),
            "qa_pass": sum(1 for q in qs if q.get("verdict") == "pass"),
            "qa_partial": sum(1 for q in qs if q.get("verdict") == "partial"),
            "qa_fail": sum(1 for q in qs if q.get("verdict") == "fail"),
            "qa_error": sum(1 for q in qs if q.get("verdict") == "error"),
            "citation_answerable_total": len(answerable),
            "citation_answerable_with_expected_citation": sum(
                1 for q in answerable if (q.get("citation_recall") or 0) == 1.0),
            "citation_micro_precision": (round(cited_correct / cited_total, 4)
                                         if cited_total else None),
            "citation_micro_evidence_recall": (round(
                sum(1 for q in answerable if (q.get("citation_recall") or 0) == 1.0)
                / len(answerable), 4) if answerable else None),
            "citation_total_links": cited_total,
            "citation_total_correct": cited_correct,
            "no_answer_total": len(no_answer),
            "no_answer_with_citations": sum(
                1 for q in no_answer if (q.get("citation_count") or 0) > 0),
        })

    report_path = Path(args.report).resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== T01 summary ===")
    print(f"fixtures: {fixtures_ok}/{fixtures_total} passed")
    if report["qa"]:
        s = report["summary"]
        print(f"qa: total={s['qa_total']} pass={s['qa_pass']} "
              f"partial={s['qa_partial']} fail={s['qa_fail']} error={s['qa_error']}")
        print(f"citation: answerable={s['citation_answerable_total']} "
              f"with_expected={s['citation_answerable_with_expected_citation']} "
              f"micro_precision={s['citation_micro_precision']} "
              f"micro_evidence_recall={s['citation_micro_evidence_recall']} "
              f"no_answer_with_citations={s['no_answer_with_citations']}")
    print(f"report: {report_path}")
    if report["errors"]:
        print(f"errors: {len(report['errors'])} (see report)", file=sys.stderr)
        return 1
    if not report["summary"]["uploads_valid"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
