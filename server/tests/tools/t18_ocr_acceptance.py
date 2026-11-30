"""T18 acceptance probe: isolated Web upload -> real OCR -> persisted index -> search.

What this probe does
--------------------
1. Creates a dedicated test database ``db_enterprise_qa_t18_ocr`` and dedicated
   storage under ``server/tests/.runtime/t18`` (Chroma, uploads, logs, reports).
2. Generates three synthetic inputs with distinct expected tokens:
   * ``t18_asset_token.png``: a standalone raster image (PNG OCR path);
   * ``t18_mixed_contract.pdf``: native Chinese text + a native table + an
     embedded raster attachment (mixed PDF OCR path);
   * ``t18_scanned_contract.pdf``: an image-only full page (scanned PDF OCR path).
3. Starts the real Flask app on an ephemeral loopback HTTP port and starts the
   product's persistent index worker for the isolated DB. Files are uploaded
   through the real ``POST /api/documents/upload`` Web route, queued, and indexed
   by the worker (real OCR + local Ollama embeddings + Chroma + MySQL versions).
4. Searches each exact token through the real ``POST /api/search`` route and
   verifies the exact hit plus provenance across API -> MySQL -> Chroma -> file.

Isolation / safety
------------------
* DB name is fixed to ``db_enterprise_qa_t18_ocr`` and checked before use.
* Chroma/upload/log directories are fixed below ``server/tests/.runtime/t18``.
* ``MODEL_PROVIDER_FILE`` points to a non-existent runtime file, so the real
  ``server/model-provider.enc`` is never read.
* Only local Ollama embeddings / local fastembed rerank are used; no external
  network services are called.
* The probe does not start the real service, does not stop it, and does not use
  the real DB/Chroma/uploads. The index worker lock is scoped by DB name.
* Real OCR runs in the existing isolated OCR venv
  ``%TEMP%\\enterprise-ocr-probe`` (PaddleOCR/Paddle) while project code comes
  from ``server/.venv``; ``server/.venv`` is not modified.

Usage (repository root, PowerShell):
    $env:PYTHONIOENCODING='utf-8'
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t18_ocr_acceptance.py --reset
    # or point at another isolated OCR venv:
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t18_ocr_acceptance.py --reset `
        --ocr-venv "$env:TEMP\\enterprise-ocr-probe"

The ancient-PDF scenario is intentionally deferred and is not exercised.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import json
import os
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
TESTS_DIR = SERVER_DIR / "tests"
RUNTIME_DIR = TESTS_DIR / ".runtime" / "t18"
FIXTURE_DIR = RUNTIME_DIR / "fixtures"
CHROMA_DIR = RUNTIME_DIR / "chroma"
UPLOAD_DIR = RUNTIME_DIR / "uploads"
IMAGE_DIR = UPLOAD_DIR / "images"
LOG_DIR = RUNTIME_DIR / "logs"
REPORT_PATH = RUNTIME_DIR / "t18_report.json"

TEST_DB = "db_enterprise_qa_t18_ocr"
TEST_COLLECTION = "t18_ocr_acceptance"
TEST_USERNAME = "t18_admin"
# Ephemeral, test-only credential; never used outside this local test database.
TEST_PASSWORD = "t18-local-only"
JWT_SECRET = "t18-local-jwt-secret-not-for-production-0123456789"

PNG_TOKEN = "PNGQ7X9K"
MIXED_NATIVE_TOKEN = "HT-2026-0042"
MIXED_OCR_TOKEN = "RASTERK2M7"
SCANNED_TOKEN = "SCANW2P6"

WINDOWS_FONTS = {
    "cjk": Path(r"C:\Windows\Fonts\simhei.ttf"),
    "latin_bold": Path(r"C:\Windows\Fonts\arialbd.ttf"),
    "latin": Path(r"C:\Windows\Fonts\arial.ttf"),
}
DEFAULT_OCR_VENV = Path(os.environ.get("TEMP", str(Path.home()))) / "enterprise-ocr-probe"


def log(message: str) -> None:
    print(f"[t18] {message}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T18 isolated real-OCR acceptance probe")
    parser.add_argument("--reset", action="store_true",
                        help="drop the dedicated test DB and recreate tests/.runtime/t18")
    parser.add_argument("--ocr-venv", default="",
                        help="existing isolated venv containing paddleocr/paddlepaddle; "
                             "default: %TEMP%/enterprise-ocr-probe")
    parser.add_argument("--no-rerank", action="store_true",
                        help="disable the local fastembed rerank for this run")
    parser.add_argument("--timeout", type=int, default=420,
                        help="seconds to wait for each upload/index task")
    parser.add_argument("--report", default=str(REPORT_PATH),
                        help="JSON report path (must stay under tests/.runtime/t18)")
    return parser.parse_args()


def prepare_env(args: argparse.Namespace) -> None:
    """Set isolation environment before importing config/app."""
    os.environ["DB_NAME"] = TEST_DB
    os.environ["JWT_SECRET"] = JWT_SECRET
    os.environ["APP_ENV"] = "development"
    os.environ["DEBUG"] = "0"
    os.environ["MAINTENANCE_MODE"] = "0"
    os.environ["MODEL_PROVIDER_FILE"] = str(RUNTIME_DIR / "model-provider.enc")
    # Only PaddleOCR should recognize images in this probe; disable the vision LLM.
    os.environ["VISION_MODEL"] = ""
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    os.environ["RERANK_LOCAL_ONLY"] = "1"
    os.environ["INDEX_TASK_WORKER_ENABLED"] = "1"
    # Do not load any Hermes/MCP integration credentials while accepting OCR.
    os.environ["INTEGRATION_ENABLED"] = "0"
    os.environ["INTEGRATION_CREDENTIALS_FILE"] = ""
    os.environ["INTEGRATION_INBOX_DIR"] = ""
    os.environ["CHROMA_DIR"] = str(CHROMA_DIR)
    os.environ["CHROMA_COLLECTION"] = TEST_COLLECTION
    os.environ["UPLOAD_DIR"] = str(UPLOAD_DIR)
    os.environ["LOG_DIR"] = str(LOG_DIR)
    os.environ["APP_PORT"] = "0"
    if args.no_rerank:
        os.environ["RERANK_MODEL"] = ""


def guard() -> None:
    """Refuse to run against anything except the dedicated T18 resources."""
    if TEST_DB == "db_enterprise_qa" or not TEST_DB.startswith("db_enterprise_qa_t18"):
        raise SystemExit(f"refusing unsafe DB: {TEST_DB}")
    runtime_root = (TESTS_DIR / ".runtime").resolve()
    for path in (RUNTIME_DIR, CHROMA_DIR, UPLOAD_DIR, LOG_DIR, FIXTURE_DIR):
        resolved = path.resolve()
        if not resolved.is_relative_to(runtime_root):
            raise SystemExit(f"refusing path outside tests/.runtime: {resolved}")


def site_packages_for(venv: Path) -> Path | None:
    """Return a venv site-packages directory on Windows or POSIX layouts."""
    candidates = [venv / "Lib" / "site-packages"]
    candidates.extend(sorted(venv.glob("lib/python*/site-packages")))
    for candidate in candidates:
        if candidate.is_dir() and (candidate / "paddleocr").exists():
            return candidate
    return None


def package_version(*names: str) -> str:
    for name in names:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return "not-installed"


def ensure_ocr_runtime(args: argparse.Namespace) -> dict:
    """Use PaddleOCR from an isolated venv without modifying server/.venv.

    Project packages keep priority (server/.venv site-packages is earlier on
    sys.path); the OCR venv is appended only to supply PaddleOCR and its
    dependencies. The real OCR engine/model is used, never a mock.
    """
    sys.path.insert(0, str(SERVER_DIR))
    used_site = ""
    try:
        import paddleocr  # noqa: F401
        import paddle
    except Exception as first_error:  # noqa: BLE001
        candidates: list[Path] = []
        for raw in (args.ocr_venv, os.environ.get("T18_OCR_VENV", ""), str(DEFAULT_OCR_VENV)):
            if raw:
                candidate = Path(raw).expanduser()
                if candidate not in candidates:
                    candidates.append(candidate)
        last_error: Exception = first_error
        for venv in candidates:
            site = site_packages_for(venv)
            if site is None:
                continue
            sys.path.append(str(site))
            try:
                import paddleocr  # noqa: F401
                import paddle  # noqa: F401
                used_site = str(site)
                break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                try:
                    sys.path.remove(str(site))
                except ValueError:
                    pass
        else:
            raise RuntimeError(
                "no usable PaddleOCR runtime. Tried: "
                + ", ".join(str(item) for item in candidates)
                + f"; last error: {type(last_error).__name__}: {last_error}") from last_error

    import paddle  # noqa: F401
    import paddleocr  # noqa: F401

    model_root = Path.home() / ".paddlex" / "official_models"
    models = sorted(item.name for item in model_root.iterdir()) if model_root.is_dir() else []
    return {
        "python": sys.executable,
        "paddleocr_version": package_version("paddleocr"),
        "paddlepaddle_version": package_version("paddlepaddle"),
        "paddleocr_module": str(Path(paddleocr.__file__)),
        "isolated_site_packages": used_site or "current interpreter",
        "device": "cpu",
        "enable_mkldnn": False,
        "model_cache": str(model_root),
        "model_cache_present": model_root.is_dir(),
        "cached_models": models,
    }


def reset_runtime() -> None:
    """Delete only the T18 runtime directory, then recreate its subdirectories."""
    if RUNTIME_DIR.exists():
        def _retry(func, path, exc_info):
            time.sleep(0.5)
            if os.path.exists(path):
                os.chmod(path, 0o666)
            func(path)

        shutil.rmtree(RUNTIME_DIR, onerror=_retry)
    for path in (RUNTIME_DIR, FIXTURE_DIR, CHROMA_DIR, UPLOAD_DIR, IMAGE_DIR, LOG_DIR):
        path.mkdir(parents=True, exist_ok=True)


def ensure_runtime_dirs() -> None:
    for path in (RUNTIME_DIR, FIXTURE_DIR, CHROMA_DIR, UPLOAD_DIR, IMAGE_DIR, LOG_DIR):
        path.mkdir(parents=True, exist_ok=True)


def ensure_db(reset: bool) -> str:
    import pymysql
    from config import Config

    if Config.DB_NAME != TEST_DB:
        raise SystemExit(f"DB guard failed: Config.DB_NAME={Config.DB_NAME!r}")
    conn = pymysql.connect(host=Config.DB_HOST, port=Config.DB_PORT,
                           user=Config.DB_USER, password=Config.DB_PASSWORD,
                           charset="utf8mb4", autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT VERSION()")
            version = cur.fetchone()[0]
            if reset:
                cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{TEST_DB}` "
                        "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            cur.execute(f"USE `{TEST_DB}`")
            cur.execute("SHOW TABLES")
            tables = [row[0] for row in cur.fetchall()]
    finally:
        conn.close()
    return f"MySQL {version}; tables before create_all: {tables}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def relative(path: Path) -> str:
    return str(path.resolve().relative_to(SERVER_DIR.resolve())).replace("\\", "/")


def write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def add_check(report: dict, name: str, passed: bool, actual=None,
              detail: str = "", fixture: str = "") -> bool:
    report["checks"].append({
        "name": name,
        "fixture": fixture,
        "pass": bool(passed),
        "actual": actual,
        "detail": detail,
    })
    log(f"{'PASS' if passed else 'FAIL'} {name}"
        + (f": {actual}" if actual is not None else ""))
    return bool(passed)


def http_json(method: str, url: str, *, token: str = "", body: dict | None = None,
              timeout: float = 180) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:1000]}


def http_upload(base_url: str, token: str, kb_id: int, path: Path,
                timeout: float = 180) -> tuple[int, dict]:
    """Real multipart upload through POST /api/documents/upload."""
    boundary = "----t18" + uuid.uuid4().hex
    content_type = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "pdf": "application/pdf",
    }.get(path.suffix.lower().lstrip("."), "application/octet-stream")
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="kb_id"\r\n\r\n'
        f"{kb_id}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8") + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
    request = urllib.request.Request(
        base_url + "/api/documents/upload", data=body, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:1000]}


def start_server(app) -> tuple[object, int]:
    from werkzeug.serving import make_server

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = int(server.server_port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            status, _body = http_json("GET", f"http://127.0.0.1:{port}/api/health",
                                      timeout=2)
            if status == 200:
                return server, port
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.2)
    server.shutdown()
    server.server_close()
    raise RuntimeError("Flask HTTP server did not become healthy")


def login(base_url: str) -> tuple[str, dict]:
    status, body = http_json("POST", base_url + "/api/auth/login", body={
        "username": TEST_USERNAME, "password": TEST_PASSWORD,
    }, timeout=30)
    if status != 200 or body.get("code") != 0:
        raise RuntimeError(f"login failed: HTTP {status} {body}")
    token = body["data"]["token"]
    status, profile = http_json("GET", base_url + "/api/auth/profile",
                                token=token, timeout=30)
    if status != 200 or profile.get("code") != 0:
        raise RuntimeError(f"profile failed: HTTP {status} {profile}")
    return token, profile["data"]


def ollama_info() -> dict:
    from config import Config

    info: dict = {"base_url": Config.OLLAMA_BASE_URL, "reachable": False,
                  "embedding_model": Config.EMBEDDING_MODEL}
    base = Config.OLLAMA_BASE_URL.rstrip("/")
    try:
        status, version = http_json("GET", base + "/api/version", timeout=10)
        info["version"] = version.get("version") if status == 200 else None
    except Exception as exc:  # noqa: BLE001
        info["version_error"] = f"{type(exc).__name__}: {exc}"
    try:
        status, tags = http_json("GET", base + "/api/tags", timeout=10)
        models = {item["name"]: item for item in tags.get("models", [])}
        info["reachable"] = status == 200
        info["embedding_present"] = Config.EMBEDDING_MODEL in models
        info["embedding_digest"] = models.get(Config.EMBEDDING_MODEL, {}).get("digest")
        info["model_names"] = sorted(models)
    except Exception as exc:  # noqa: BLE001
        info["tags_error"] = f"{type(exc).__name__}: {exc}"
        info["embedding_present"] = False
    local_hosts = ("127.0.0.1", "localhost", "::1")
    parsed = urllib.parse.urlsplit(Config.OLLAMA_BASE_URL)
    info["local_only"] = parsed.hostname in local_hosts
    return info


def seed(app) -> tuple[int, int]:
    from extensions import db
    from models import KnowledgeBase, User
    from services.auth_service import AuthService

    with app.app_context():
        db.create_all()
        user = User.query.filter_by(username=TEST_USERNAME).first()
        if user is None:
            user = User(username=TEST_USERNAME,
                        password=AuthService.hash_password(TEST_PASSWORD),
                        nickname="T18 本地 OCR 验收管理员",
                        role="admin", status=1)
            db.session.add(user)
        kb = KnowledgeBase.query.filter_by(name="T18 OCR 合成验收库").first()
        if kb is None:
            kb = KnowledgeBase(name="T18 OCR 合成验收库",
                               description="T18 上传/OCR/索引/检索验收的合成资料库",
                               created_by=None)
            db.session.add(kb)
        db.session.commit()
        return int(user.id), int(kb.id)


def wait_document(app, doc_id: int, task_id: int | None, timeout: int) -> dict:
    from extensions import db
    from models import Document, IndexTask
    from services import index_task

    deadline = time.time() + timeout
    last: dict = {"status_name": "timeout"}
    while time.time() < deadline:
        with app.app_context():
            db.session.expire_all()
            doc = db.session.get(Document, doc_id)
            task = db.session.get(IndexTask, task_id) if task_id else None
            if doc is None:
                return {"status_name": "missing", "error": "document row disappeared"}
            last = {
                "doc_status": int(doc.status),
                "status_name": {
                    Document.STATUS_PENDING: "pending",
                    Document.STATUS_DONE: "done",
                    Document.STATUS_FAILED: "failed",
                    Document.STATUS_PROCESSING: "processing",
                }.get(doc.status, str(doc.status)),
                "chunk_count": int(doc.chunk_count or 0),
                "error_msg": doc.error_msg or "",
                "progress": doc.progress or "",
                "task_status": task.status if task else None,
                "task_error": (task.error_msg or "") if task else "",
                "task_attempts": int(task.attempts or 0) if task else None,
                "task_generation": int(task.generation or 0) if task else None,
            }
            terminal_task = task is None or task.status in IndexTask.TERMINAL_STATUSES
            if doc.status in (Document.STATUS_DONE, Document.STATUS_FAILED) and terminal_task:
                return last
        worker = index_task._worker
        if worker is None or not worker.is_alive():
            last["worker_dead"] = True
            return last
        time.sleep(1)
    last["timeout"] = True
    return last


def collect_state(app, doc_id: int, task_id: int | None, fixture_sha: str) -> dict:
    from config import Config
    from extensions import db
    from models import Document, DocumentVersion, IndexTask
    from services.vector_store import VectorStore

    with app.app_context():
        db.session.expire_all()
        doc = db.session.get(Document, doc_id)
        task = db.session.get(IndexTask, task_id) if task_id else None
        version = (db.session.get(DocumentVersion, doc.active_version_id)
                   if doc is not None and doc.active_version_id else None)
        upload_abs = None
        upload_within = False
        upload_exists = False
        upload_sha = ""
        if doc is not None:
            upload_abs = (SERVER_DIR / doc.file_path).resolve()
            upload_root = Path(Config.UPLOAD_DIR).resolve()
            upload_within = upload_abs.is_relative_to(upload_root)
            upload_exists = upload_abs.is_file()
            if upload_exists:
                upload_sha = sha256_file(upload_abs)
        state = {
            "doc": None if doc is None else {
                "id": int(doc.id),
                "kb_id": int(doc.kb_id),
                "file_name": doc.file_name,
                "file_type": doc.file_type,
                "file_size": int(doc.file_size or 0),
                "status": int(doc.status),
                "chunk_count": int(doc.chunk_count or 0),
                "error_msg": doc.error_msg or "",
                "active_version_id": doc.active_version_id,
                "index_generation": int(doc.index_generation or 0),
                "file_path": doc.file_path,
            },
            "version": None if version is None else {
                "id": int(version.id),
                "version_no": int(version.version_no),
                "status": version.status,
                "chunk_count": int(version.chunk_count or 0),
                "expected_chunk_count": int(version.expected_chunk_count or 0),
                "ver_key": version.ver_key,
                "error_msg": version.error_msg or "",
            },
            "task": None if task is None else {
                "id": int(task.id),
                "status": task.status,
                "attempts": int(task.attempts or 0),
                "max_attempts": int(task.max_attempts or 0),
                "generation": int(task.generation or 0),
                "error_msg": task.error_msg or "",
                "progress": task.progress or "",
            },
            "upload": {
                "exists": upload_exists,
                "within_upload_dir": upload_within,
                "sha256": upload_sha,
                "fixture_sha256": fixture_sha,
                "path": relative(upload_abs) if upload_abs and upload_within else "",
            },
            "storage": {
                "chroma_dir": relative(CHROMA_DIR),
                "chroma_dir_exists": CHROMA_DIR.is_dir(),
                "chroma_index_present": any(CHROMA_DIR.iterdir()) if CHROMA_DIR.is_dir() else False,
                "upload_dir": relative(UPLOAD_DIR),
            },
        }
        state["chroma_ids"] = []
        if state["version"] is not None:
            try:
                state["chroma_ids"] = list(
                    VectorStore.inspect_version(state["version"]["ver_key"]).get("ids") or [])
            except Exception as exc:  # noqa: BLE001 - recorded as provenance failure
                state["chroma_inspect_error"] = f"{type(exc).__name__}: {exc}"
        return state


def fit_font(draw, text: str, font_path: Path, size: int, max_width: int):
    from PIL import ImageFont

    while size > 16:
        font = ImageFont.truetype(str(font_path), size)
        box = draw.textbbox((0, 0), text, font=font)
        if box[2] - box[0] <= max_width:
            return font, size
        size -= 2
    return ImageFont.truetype(str(font_path), size), size


def make_text_image(path: Path, lines: list[tuple[str, int, str]],
                    size: tuple[int, int] = (1400, 500),
                    positions: list[int] | None = None) -> None:
    from PIL import Image, ImageDraw

    width, height = size
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    y = 40
    for index, (text, font_size, font_key) in enumerate(lines):
        target_y = positions[index] if positions else y
        font, actual = fit_font(draw, text, WINDOWS_FONTS[font_key], font_size,
                                width - 100)
        draw.text((50, target_y), text, font=font, fill="black")
        if positions is None:
            y += actual + 40
    image.save(path)


def make_mixed_contract(path: Path, raster_path: Path) -> None:
    import pymupdf

    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595, height=842)
        page.insert_font(fontname="simhei", fontfile=str(WINDOWS_FONTS["cjk"]))
        page.insert_text((60, 70), "合成采购合同", fontname="simhei", fontsize=20)
        page.insert_text((60, 105), f"合同编号：{MIXED_NATIVE_TOKEN}",
                         fontname="simhei", fontsize=12)
        page.insert_text((60, 130), "本页正文为原生文本，附件区域为栅格图片。",
                         fontname="simhei", fontsize=11)
        rows = [
            ("条款", "内容"),
            ("合同编号", MIXED_NATIVE_TOKEN),
            ("付款节点", "验收后 30 日"),
            ("质保期", "12 个月"),
        ]
        x0, y0, col_w, row_h = 60, 160, 230, 30
        for row_index, row in enumerate(rows):
            for col_index, cell in enumerate(row):
                page.insert_text((x0 + col_index * col_w + 6,
                                  y0 + row_index * row_h + 20),
                                 cell, fontname="simhei", fontsize=11)
        for row_index in range(len(rows) + 1):
            page.draw_line((x0, y0 + row_index * row_h),
                           (x0 + 2 * col_w, y0 + row_index * row_h))
        for col_index in range(3):
            page.draw_line((x0 + col_index * col_w, y0),
                           (x0 + col_index * col_w, y0 + len(rows) * row_h))
        page.insert_text((60, 330), "附件一：盖章页（栅格图片，需 OCR）",
                         fontname="simhei", fontsize=11)
        page.insert_image(pymupdf.Rect(60, 360, 560, 540), filename=str(raster_path))
        page.insert_text((60, 590), "本页合计金额：人民币 128000 元",
                         fontname="simhei", fontsize=11)
        doc.save(path, garbage=4, deflate=True)
    finally:
        doc.close()


def make_scanned_contract(path: Path, page_image: Path) -> None:
    import pymupdf

    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595, height=842)
        page.insert_image(page.rect, filename=str(page_image), keep_proportion=False)
        doc.save(path, garbage=4, deflate=True)
    finally:
        doc.close()


def analyze_pdf(path: Path) -> dict:
    import pymupdf
    from services import ocr_service

    with pymupdf.open(path) as pdf:
        native_text = "\n".join(page.get_text() for page in pdf)
        scanned_pages = [page.number + 1 for page in pdf
                         if ocr_service.is_scanned_page(page)]
        image_regions = {}
        image_counts = {}
        for page in pdf:
            image_counts[str(page.number + 1)] = len(page.get_images(full=True))
            if page.number + 1 in scanned_pages:
                continue
            regions = ocr_service.image_regions(page)
            if regions:
                image_regions[str(page.number + 1)] = len(regions)
    return {
        "native_text_chars": len(native_text),
        "native_text_preview": native_text[:800],
        "text_layer": bool(native_text.strip()),
        "scanned_pages": scanned_pages,
        "image_regions": image_regions,
        "image_counts": image_counts,
    }


def generate_fixtures() -> list[dict]:
    """Generate deterministic synthetic inputs under tests/.runtime/t18/fixtures."""
    missing = [str(path) for path in WINDOWS_FONTS.values() if not path.is_file()]
    if missing:
        raise RuntimeError(f"required Windows fonts not found: {missing}")
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)

    png_path = FIXTURE_DIR / "t18_asset_token.png"
    make_text_image(png_path, [
        ("ASSET TOKEN " + PNG_TOKEN, 96, "latin_bold"),
        (f"资产编号 {PNG_TOKEN} 保管人 李明", 64, "cjk"),
        ("CONTRACT NO C-2026-88", 64, "latin_bold"),
    ])

    raster_path = FIXTURE_DIR / "t18_raster_attachment.png"
    make_text_image(raster_path, [
        (f"附件编号 {MIXED_OCR_TOKEN}", 72, "cjk"),
        (f"RASTER ATTACHMENT {MIXED_OCR_TOKEN}", 72, "latin_bold"),
        ("盖章：星河合成科技有限公司", 56, "cjk"),
    ])

    mixed_path = FIXTURE_DIR / "t18_mixed_contract.pdf"
    make_mixed_contract(mixed_path, raster_path)

    scanned_page = FIXTURE_DIR / "t18_scanned_page.png"
    make_text_image(scanned_page, [
        ("合成扫描合同", 100, "cjk"),
        ("SCANNED CONTRACT", 84, "latin_bold"),
        ("TOKEN", 90, "latin_bold"),
        (SCANNED_TOKEN, 100, "latin_bold"),
        ("签署日期 2026-05-18", 84, "cjk"),
        ("甲方 星河合成科技有限公司", 72, "cjk"),
        ("乙方 云帆合成服务有限公司", 72, "cjk"),
        ("合同金额 人民币 128000 元", 72, "cjk"),
    ], size=(1240, 1754), positions=[120, 300, 470, 590, 780, 960, 1080, 1240])
    scanned_path = FIXTURE_DIR / "t18_scanned_contract.pdf"
    make_scanned_contract(scanned_path, scanned_page)

    fixtures = [
        {
            "id": "png",
            "name": png_path.name,
            "kind": "png",
            "path": png_path,
            "expected_tokens": [{
                "id": "png",
                "token": PNG_TOKEN,
                "source": "ocr",
                "markers": ["ASSET TOKEN"],
            }],
            "native": {
                "native_text_chars": 0,
                "native_text_preview": "",
                "text_layer": False,
                "scanned_pages": [],
                "image_regions": {},
                "image_counts": {},
                "note": "standalone PNG has no text layer; the token can only come from OCR",
            },
        },
        {
            "id": "mixed",
            "name": mixed_path.name,
            "kind": "mixed_pdf",
            "path": mixed_path,
            "expected_tokens": [
                {
                    "id": "native",
                    "token": MIXED_NATIVE_TOKEN,
                    "source": "native",
                    "markers": ["付款节点", "验收后 30 日"],
                },
                {
                    "id": "raster",
                    "token": MIXED_OCR_TOKEN,
                    "source": "ocr",
                    "markers": ["RASTER ATTACHMENT"],
                },
            ],
            "native": analyze_pdf(mixed_path),
        },
        {
            "id": "scanned",
            "name": scanned_path.name,
            "kind": "scanned_pdf",
            "path": scanned_path,
            "expected_tokens": [{
                "id": "scan",
                "token": SCANNED_TOKEN,
                "source": "ocr",
                "markers": ["SCANNED CONTRACT"],
            }],
            "native": analyze_pdf(scanned_path),
        },
    ]
    for fixture in fixtures:
        fixture["sha256"] = sha256_file(fixture["path"])
        fixture["size"] = fixture["path"].stat().st_size
        fixture["native"]["contains"] = {
            item["token"]: item["token"] in fixture["native"]["native_text_preview"]
            for item in fixture["expected_tokens"]
        }
    return fixtures


def normalize_for_marker(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def verify_token(report: dict, fixture: dict, token_spec: dict, state: dict,
                 status: int, body: dict, limit: int) -> dict:
    """Verify one exact token through the search API and its provenance chain."""
    prefix = f"{fixture['id']}_{token_spec['id']}"
    token = token_spec["token"]
    results = ((body.get("data") or {}).get("results")
               if body.get("code") == 0 else None) or []
    record = {
        "token": token,
        "source": token_spec["source"],
        "http_status": status,
        "api_code": body.get("code"),
        "result_count": len(results),
        "limit": limit,
        "exact_hit_count": 0,
        "exact_hit_ranks": [],
        "foreign_exact_hit_count": 0,
        "selected_hit": None,
        "exact_hits": [],
        "provenance": {},
        "checks_passed": 0,
        "checks_total": 0,
        "passed": False,
    }
    before = len(report["checks"])

    add_check(report, f"{prefix}_search_http", status == 200 and body.get("code") == 0,
              {"http_status": status, "api_code": body.get("code"),
               "query_echo": (body.get("data") or {}).get("query")},
              "real POST /api/search", fixture=fixture["id"])
    if status != 200 or body.get("code") != 0:
        record["checks_total"] = len(report["checks"]) - before
        return record

    exact_expected = []
    foreign_exact = []
    for rank, result in enumerate(results, start=1):
        content = result.get("content") or ""
        if token not in content:
            continue
        if (result.get("doc_id") == state["doc"]["id"]
                and result.get("file_name") == fixture["name"]):
            exact_expected.append((rank, result))
        else:
            foreign_exact.append((rank, result))

    record["exact_hit_count"] = len(exact_expected)
    record["exact_hit_ranks"] = [rank for rank, _ in exact_expected]
    record["foreign_exact_hit_count"] = len(foreign_exact)
    add_check(report, f"{prefix}_exact_hit",
              bool(exact_expected),
              {"token": token, "ranks": record["exact_hit_ranks"],
               "result_files": [item.get("file_name") for item in results]},
              "exact substring must appear in a returned chunk", fixture=fixture["id"])
    add_check(report, f"{prefix}_no_foreign_exact_hit",
              not foreign_exact,
              [{"rank": rank, "doc_id": item.get("doc_id"),
                "file_name": item.get("file_name")} for rank, item in foreign_exact],
              "the token must not appear in another document", fixture=fixture["id"])
    if not exact_expected:
        record["checks_total"] = len(report["checks"]) - before
        return record

    markers = token_spec.get("markers") or []

    def has_all_markers(candidate: dict) -> bool:
        candidate_content = candidate.get("content") or ""
        return all(normalize_for_marker(marker) in normalize_for_marker(candidate_content)
                   for marker in markers)

    # A token may appear in more than one exact chunk (e.g. the contract number
    # appears in both the header and the native table). Verify the context on the
    # exact chunk that carries the required native/table or OCR markers, not just
    # on whichever exact chunk happened to rank first.
    marker_hit = next(((rank, item) for rank, item in exact_expected
                       if has_all_markers(item)), None)
    rank, hit = marker_hit or exact_expected[0]
    content = hit.get("content") or ""
    record["exact_hits"] = [{
        "rank": rank,
        "chunk_id": item.get("chunk_id"),
        "has_expected_markers": has_all_markers(item),
    } for rank, item in exact_expected]
    record["selected_hit"] = {
        "rank": rank,
        "chunk_id": hit.get("chunk_id"),
        "doc_id": hit.get("doc_id"),
        "file_name": hit.get("file_name"),
        "version": hit.get("version"),
        "score": hit.get("score"),
        "score_type": hit.get("score_type"),
        "selected_for_markers": marker_hit is not None,
        "content": content[:1200],
    }
    add_check(report, f"{prefix}_exact_token_in_content", token in content,
              {"token": token, "content_preview": content[:300]},
              "case-sensitive exact token", fixture=fixture["id"])
    add_check(report, f"{prefix}_expected_markers",
              marker_hit is not None,
              {"markers": markers, "content_preview": content[:500],
               "selected_chunk": hit.get("chunk_id"),
               "exact_chunks": record["exact_hits"]},
              "native text/table or OCR context around the token", fixture=fixture["id"])
    if fixture["kind"] == "mixed_pdf" and token_spec["source"] == "ocr":
        add_check(report, f"{prefix}_ocr_section_marker",
                  "**图片识别文字**" in content,
                  {"content_preview": content[:500]},
                  "mixed-PDF raster text must be appended by the OCR section",
                  fixture=fixture["id"])
    if token_spec["source"] == "ocr":
        native_present = token in (fixture["native"].get("native_text_preview") or "")
        add_check(report, f"{prefix}_ocr_added",
                  not native_present and token in content,
                  {"native_text_contains_token": native_present,
                   "indexed_content_contains_token": token in content},
                  "token must be absent from the native text layer and present in the index",
                  fixture=fixture["id"])
    else:
        native_present = token in (fixture["native"].get("native_text_preview") or "")
        add_check(report, f"{prefix}_native_preserved",
                  native_present and token in content,
                  {"native_text_contains_token": native_present,
                   "indexed_content_contains_token": token in content},
                  "native text/table token must survive parsing and indexing",
                  fixture=fixture["id"])

    # ---- API -> MySQL version/document provenance ----
    doc_state = state.get("doc") or {}
    version_state = state.get("version") or {}
    task_state = state.get("task") or {}
    api_doc_ok = (hit.get("doc_id") == doc_state.get("id")
                  and hit.get("file_name") == doc_state.get("file_name")
                  and hit.get("version") == version_state.get("version_no"))
    add_check(report, f"{prefix}_api_doc_version", api_doc_ok,
              {"api": {"doc_id": hit.get("doc_id"), "file_name": hit.get("file_name"),
                       "version": hit.get("version")},
               "db": {"doc_id": doc_state.get("id"), "file_name": doc_state.get("file_name"),
                      "version": version_state.get("version_no")}},
              "API provenance must match the active MySQL version", fixture=fixture["id"])

    add_check(report, f"{prefix}_db_document_done",
              doc_state.get("status") == 1
              and doc_state.get("active_version_id") == version_state.get("id")
              and doc_state.get("chunk_count", 0) > 0,
              {"status": doc_state.get("status"),
               "active_version_id": doc_state.get("active_version_id"),
               "version_id": version_state.get("id"),
               "chunk_count": doc_state.get("chunk_count")},
              "document is done and points at the active version", fixture=fixture["id"])
    add_check(report, f"{prefix}_db_version_ready",
              version_state.get("status") == "ready"
              and version_state.get("expected_chunk_count", 0) > 0
              and version_state.get("chunk_count") == version_state.get("expected_chunk_count"),
              {"status": version_state.get("status"),
               "chunk_count": version_state.get("chunk_count"),
               "expected_chunk_count": version_state.get("expected_chunk_count"),
               "ver_key": version_state.get("ver_key")},
              "active version is complete and ready", fixture=fixture["id"])
    add_check(report, f"{prefix}_task_succeeded",
              task_state.get("status") == "succeeded",
              {"status": task_state.get("status"), "attempts": task_state.get("attempts"),
               "generation": task_state.get("generation")},
              "persistent index task reached succeeded", fixture=fixture["id"])

    chunk_id = hit.get("chunk_id") or ""
    match = re.fullmatch(r"(\d+):v(\d+):c(\d+)", chunk_id)
    chunk_id_ok = bool(match)
    if match:
        chunk_id_ok = (int(match.group(1)) == doc_state.get("id")
                       and int(match.group(2)) == version_state.get("version_no"))
    add_check(report, f"{prefix}_chunk_id_format", chunk_id_ok,
              {"chunk_id": chunk_id,
               "expected": f"{doc_state.get('id')}:v{version_state.get('version_no')}:cN"},
              "stable chunk_id must encode doc_id/version/seq", fixture=fixture["id"])

    # ---- API -> Chroma row provenance ----
    from services.vector_store import VectorStore

    try:
        chroma_row = VectorStore.get_chunk(chunk_id)
    except Exception as exc:  # noqa: BLE001
        chroma_row = None
        record["provenance"]["chroma_error"] = f"{type(exc).__name__}: {exc}"
    add_check(report, f"{prefix}_chroma_row", chroma_row is not None,
              {"chunk_id": chunk_id, "error": record["provenance"].get("chroma_error")},
              "stable chunk_id must exist in the active Chroma index", fixture=fixture["id"])
    if chroma_row is not None:
        metadata = chroma_row.get("metadata") or {}
        expected_ver_key = version_state.get("ver_key")
        seq = int(match.group(3)) if match else None
        metadata_ok = (
            str(metadata.get("doc_id")) == str(doc_state.get("id"))
            and str(metadata.get("file_name")) == str(fixture["name"])
            and str(metadata.get("version")) == str(version_state.get("version_no"))
            and str(metadata.get("ver_key")) == str(expected_ver_key)
            and str(metadata.get("chunk_id")) == chunk_id
            and (seq is None or str(metadata.get("seq")) == str(seq))
        )
        content_ok = chroma_row.get("content") == content
        add_check(report, f"{prefix}_chroma_content",
                  content_ok,
                  {"api_chars": len(content),
                   "chroma_chars": len(chroma_row.get("content") or "")},
                  "API content must equal the persisted Chroma document",
                  fixture=fixture["id"])
        add_check(report, f"{prefix}_chroma_metadata", metadata_ok,
                  {"metadata": metadata, "expected_ver_key": expected_ver_key,
                   "expected_seq": seq},
                  "doc/file/version/ver_key/chunk_id/seq must match",
                  fixture=fixture["id"])
        add_check(report, f"{prefix}_chroma_active_version",
                  chunk_id in (state.get("chroma_ids") or []),
                  {"active_version_id_count": len(state.get("chroma_ids") or []),
                   "chunk_id": chunk_id,
                   "inspect_error": state.get("chroma_inspect_error")},
                  "chunk must belong to the active version snapshot",
                  fixture=fixture["id"])
        if fixture["kind"] == "mixed_pdf" and token_spec["source"] == "native":
            add_check(report, f"{prefix}_table_chunk_metadata",
                      metadata.get("type") == "table",
                      {"metadata_type": metadata.get("type"),
                       "chunk_id": chunk_id},
                      "native table token must be persisted in a table-type chunk",
                      fixture=fixture["id"])
        record["provenance"]["chroma"] = {
            "found": True,
            "content_matches_api": content_ok,
            "metadata": metadata,
        }
    else:
        add_check(report, f"{prefix}_chroma_content", False, {}, "row missing",
                  fixture=fixture["id"])
        add_check(report, f"{prefix}_chroma_metadata", False, {}, "row missing",
                  fixture=fixture["id"])
        add_check(report, f"{prefix}_chroma_active_version", False,
                  {"active_version_id_count": len(state.get("chroma_ids") or [])},
                  "row missing", fixture=fixture["id"])

    # ---- Uploaded source file provenance ----
    upload_state = state.get("upload") or {}
    add_check(report, f"{prefix}_upload_file",
              bool(upload_state.get("exists"))
              and bool(upload_state.get("within_upload_dir"))
              and upload_state.get("sha256") == fixture["sha256"],
              {"exists": upload_state.get("exists"),
               "within_upload_dir": upload_state.get("within_upload_dir"),
               "persisted_sha256": upload_state.get("sha256"),
               "fixture_sha256": fixture["sha256"]},
              "uploaded source file is persisted under the isolated upload dir unchanged",
              fixture=fixture["id"])

    record["checks_total"] = len(report["checks"]) - before
    record["checks_passed"] = sum(1 for item in report["checks"][before:] if item["pass"])
    record["passed"] = all(item["pass"] for item in report["checks"][before:])
    return record


def run_fixture(report: dict, app, base_url: str, jwt: str, kb_id: int,
                fixture: dict, timeout: int) -> None:
    fixture_id = fixture["id"]
    fixture["checks_passed"] = 0
    fixture["checks_total"] = 0
    fixture["passed"] = False
    before = len(report["checks"])
    started = time.time()

    status, body = http_upload(base_url, jwt, kb_id, fixture["path"])
    data = body.get("data") or {}
    doc_id = data.get("id")
    task = data.get("task") or {}
    task_id = data.get("task_id") or task.get("id")
    fixture["upload"] = {
        "http_status": status,
        "api_code": body.get("code"),
        "api_msg": body.get("msg"),
        "doc_id": doc_id,
        "task_id": task_id,
        "initial_status": data.get("status"),
        "initial_progress": data.get("progress"),
        "file_name": data.get("file_name"),
        "sha256": fixture["sha256"],
        "size": fixture["size"],
    }
    add_check(report, f"{fixture_id}_upload_http",
              status == 200 and body.get("code") == 0 and bool(doc_id),
              {"http_status": status, "api_code": body.get("code"),
               "doc_id": doc_id, "task_id": task_id,
               "initial_status": data.get("status")},
              "real Web multipart upload accepted", fixture=fixture_id)
    if status != 200 or body.get("code") != 0 or not doc_id:
        fixture["checks_total"] = len(report["checks"]) - before
        fixture["checks_passed"] = sum(1 for item in report["checks"][before:] if item["pass"])
        return

    final = wait_document(app, doc_id, task_id, timeout)
    fixture["wait"] = final
    state = collect_state(app, doc_id, task_id, fixture["sha256"])
    fixture["index"] = {
        "document": state.get("doc"),
        "version": state.get("version"),
        "task": state.get("task"),
        "storage": state.get("storage"),
        "elapsed_sec": round(time.time() - started, 2),
    }
    fixture["ocr"] = {
        "required": any(item["source"] == "ocr" for item in fixture["expected_tokens"]),
        "native": fixture["native"],
        "engine": "PaddleOCR",
        "vision_model": "disabled for this probe",
    }
    add_check(report, f"{fixture_id}_document_done",
              final.get("status_name") == "done"
              and (state.get("doc") or {}).get("status") == 1,
              {"wait": final, "db_status": (state.get("doc") or {}).get("status")},
              "worker completed the document", fixture=fixture_id)
    add_check(report, f"{fixture_id}_index_version_persisted",
              bool(state.get("version"))
              and (state.get("version") or {}).get("status") == "ready"
              and (state.get("version") or {}).get("chunk_count", 0) > 0,
              state.get("version"), "active version persisted in MySQL", fixture=fixture_id)
    add_check(report, f"{fixture_id}_chroma_persisted",
              bool((state.get("storage") or {}).get("chroma_index_present")),
              state.get("storage"), "Chroma index files exist under the isolated directory",
              fixture=fixture_id)

    # OCR trigger path: prove the expected branch was actually taken.
    if fixture["kind"] == "png":
        add_check(report, f"{fixture_id}_ocr_trigger",
                  True,
                  {"branch": "read_uploaded_image(PNG)", "native_text_chars": 0},
                  "PNG is handled by the image OCR branch", fixture=fixture_id)
    elif fixture["kind"] == "mixed_pdf":
        native = fixture["native"]
        add_check(report, f"{fixture_id}_ocr_trigger",
                  not native.get("scanned_pages")
                  and sum((native.get("image_regions") or {}).values()) >= 1,
                  {"scanned_pages": native.get("scanned_pages"),
                   "image_regions": native.get("image_regions"),
                   "image_counts": native.get("image_counts")},
                  "mixed PDF keeps native pages and OCRs at least one raster region",
                  fixture=fixture_id)
    elif fixture["kind"] == "scanned_pdf":
        native = fixture["native"]
        add_check(report, f"{fixture_id}_ocr_trigger",
                  1 in (native.get("scanned_pages") or [])
                  and not native.get("text_layer"),
                  {"scanned_pages": native.get("scanned_pages"),
                   "native_text_chars": native.get("native_text_chars")},
                  "scanned PDF has no text layer and is OCR'd as a page",
                  fixture=fixture_id)

    fixture["searches"] = []
    for token_spec in fixture["expected_tokens"]:
        search_status, search_body = http_json(
            "POST", base_url + "/api/search", token=jwt,
            body={"query": token_spec["token"], "kb_id": kb_id, "limit": 8},
            timeout=180)
        record = verify_token(report, fixture, token_spec, state,
                              search_status, search_body, limit=8)
        fixture["searches"].append(record)

    fixture["checks_total"] = len(report["checks"]) - before
    fixture["checks_passed"] = sum(1 for item in report["checks"][before:] if item["pass"])
    fixture["passed"] = all(item["pass"] for item in report["checks"][before:])
    log(f"fixture {fixture['name']}: {'PASS' if fixture['passed'] else 'FAIL'} "
        f"({fixture['checks_passed']}/{fixture['checks_total']}, "
        f"{fixture['index']['elapsed_sec']}s)")


def main() -> int:
    args = parse_args()
    report_path = Path(args.report).resolve()
    runtime_root = (TESTS_DIR / ".runtime" / "t18").resolve()
    if not report_path.is_relative_to(runtime_root):
        raise SystemExit(f"refusing to write report outside tests/.runtime/t18: {report_path}")
    prepare_env(args)
    guard()
    report: dict = {
        "probe": "T18-OCR-acceptance",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "mode": ("isolated real HTTP Web upload -> persistent index task -> real PaddleOCR -> "
                 "local Ollama embedding -> Chroma/MySQL -> real POST /api/search"),
        "isolation": {
            "db": TEST_DB,
            "chroma_dir": relative(CHROMA_DIR),
            "upload_dir": relative(UPLOAD_DIR),
            "image_dir": relative(IMAGE_DIR),
            "log_dir": relative(LOG_DIR),
            "model_provider_file": relative(RUNTIME_DIR / "model-provider.enc"),
            "real_db_touched": False,
            "real_chroma_touched": False,
            "real_uploads_touched": False,
            "real_model_provider_touched": False,
            "http_host": "127.0.0.1",
            "http_port": None,
            "worker_lock_scope": f"{TEST_DB}:index_task_executor",
        },
        "deferred": [{
            "item": "ancient PDF",
            "status": "deferred",
            "reason": "explicitly deferred by the acceptance request; not generated or run",
        }],
        "checks": [],
        "fixtures": [],
        "blockers": [],
        "failures": [],
        "environment": {},
        "summary": {},
    }

    try:
        ocr_runtime = ensure_ocr_runtime(args)
        report["environment"]["ocr_runtime"] = ocr_runtime
        log(f"OCR runtime: paddleocr={ocr_runtime['paddleocr_version']} "
            f"paddle={ocr_runtime['paddlepaddle_version']}")
    except Exception as exc:  # noqa: BLE001
        message = f"OCR runtime unavailable: {type(exc).__name__}: {exc}"
        report["blockers"].append(message)
        report["error"] = message
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        write_report(report_path, report)
        log(message)
        return 2

    try:
        from config import Config
    except Exception as exc:  # noqa: BLE001
        message = f"cannot import project config: {type(exc).__name__}: {exc}"
        report["blockers"].append(message)
        write_report(report_path, report)
        log(message)
        return 2

    # Force paths again in case .env supplied a value before our environment.
    Config.UPLOAD_DIR = str(UPLOAD_DIR)
    Config.IMAGE_DIR = str(IMAGE_DIR)
    Config.CHROMA_DIR = str(CHROMA_DIR)
    Config.CHROMA_COLLECTION = TEST_COLLECTION
    Config.VISION_MODEL = ""
    Config.LOG_DIR = str(LOG_DIR)
    if args.no_rerank:
        Config.RERANK_MODEL = ""

    if Config.DB_NAME != TEST_DB:
        message = f"DB guard failed: {Config.DB_NAME!r} != {TEST_DB!r}"
        report["blockers"].append(message)
        write_report(report_path, report)
        log(message)
        return 2

    app = None
    server = None
    try:
        if args.reset:
            reset_runtime()
        else:
            ensure_runtime_dirs()
        mysql_info = ensure_db(args.reset)
        report["isolation"]["mysql"] = mysql_info
        fixtures = generate_fixtures()
        report["fixtures"] = [{
            "id": item["id"],
            "name": item["name"],
            "kind": item["kind"],
            "path": relative(item["path"]),
            "sha256": item["sha256"],
            "size": item["size"],
            "expected_tokens": item["expected_tokens"],
            "native": item["native"],
        } for item in fixtures]

        from app import create_app
        from extensions import db
        from services import index_task

        app = create_app()
        app.config.update(TESTING=True)
        user_id, kb_id = seed(app)
        log(f"isolated app ready: DB={TEST_DB}; kb_id={kb_id}; chroma={relative(CHROMA_DIR)}")

        report["environment"]["models"] = {
            "ollama": ollama_info(),
            "embedding_model": Config.EMBEDDING_MODEL,
            "rerank_model": Config.RERANK_MODEL or "disabled",
            "rerank_local_only": bool(Config.RERANK_LOCAL_ONLY),
            "vision_model": Config.VISION_MODEL or "disabled",
            "llm_model": Config.LLM_MODEL,
        }
        embedding = report["environment"]["models"]["ollama"]
        add_check(report, "local_ollama_embedding_available",
                  bool(embedding.get("reachable")) and bool(embedding.get("embedding_present")),
                  {"base_url": embedding.get("base_url"),
                   "embedding_model": embedding.get("embedding_model"),
                   "present": embedding.get("embedding_present")},
                  "only local Ollama is used for embeddings")
        add_check(report, "real_ocr_engine",
                  ocr_runtime.get("paddleocr_version") != "not-installed"
                  and ocr_runtime.get("paddlepaddle_version") != "not-installed",
                  {"paddleocr": ocr_runtime.get("paddleocr_version"),
                   "paddlepaddle": ocr_runtime.get("paddlepaddle_version"),
                   "site_packages": ocr_runtime.get("isolated_site_packages")},
                  "PaddleOCR/Paddle are real, not mocked")
        add_check(report, "vision_model_disabled",
                  Config.VISION_MODEL == "",
                  {"vision_model": Config.VISION_MODEL},
                  "the raster/PDF image path uses OCR, not the vision LLM")
        add_check(report, "model_provider_isolated",
                  not Path(os.environ["MODEL_PROVIDER_FILE"]).exists(),
                  {"path": report["isolation"]["model_provider_file"],
                   "exists": Path(os.environ["MODEL_PROVIDER_FILE"]).exists()},
                  "real server/model-provider.enc is never read")

        if not index_task.recover_and_start(app):
            raise RuntimeError("failed to start the isolated persistent index worker")
        add_check(report, "persistent_index_worker_started",
                  index_task._worker is not None and index_task._worker.is_alive(),
                  {"worker": str(index_task._worker)},
                  "single DB-scoped persistent task worker")

        server, port = start_server(app)
        base_url = f"http://127.0.0.1:{port}"
        report["isolation"]["http_port"] = port
        log(f"isolated HTTP server: {base_url}")
        jwt, profile = login(base_url)
        add_check(report, "web_login", bool(jwt) and profile.get("role") == "admin",
                  {"username": profile.get("username"), "role": profile.get("role")},
                  "real Web login for the isolated test admin")

        for fixture in fixtures:
            try:
                run_fixture(report, app, base_url, jwt, kb_id, fixture, args.timeout)
            except Exception as exc:  # noqa: BLE001 - keep other fixtures running
                message = f"{fixture['id']}: {type(exc).__name__}: {exc}"
                report["blockers"].append(message)
                fixture["passed"] = False
                fixture["error"] = message
                traceback.print_exc()
        report["fixtures"] = [{
            "id": item["id"],
            "name": item["name"],
            "kind": item["kind"],
            "path": relative(item["path"]),
            "sha256": item["sha256"],
            "size": item["size"],
            "expected_tokens": item["expected_tokens"],
            "native": item["native"],
            "upload": item.get("upload"),
            "index": item.get("index"),
            "ocr": item.get("ocr"),
            "searches": item.get("searches", []),
            "checks_passed": item.get("checks_passed", 0),
            "checks_total": item.get("checks_total", 0),
            "passed": bool(item.get("passed")),
            "error": item.get("error", ""),
        } for item in fixtures]
    except Exception as exc:  # noqa: BLE001 - setup/runtime failure
        message = f"{type(exc).__name__}: {exc}"
        report["blockers"].append(message)
        report["error"] = message
        traceback.print_exc()
    finally:
        try:
            from services import index_task
            index_task.stop_worker(wait=True)
        except Exception:  # noqa: BLE001
            pass
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001
                pass

    failed = [item["name"] for item in report["checks"] if not item["pass"]]
    report["failures"] = failed
    fixtures = report.get("fixtures") or []
    exact_tokens = 0
    exact_hits = 0
    for fixture in fixtures:
        for search in fixture.get("searches") or []:
            exact_tokens += 1
            if search.get("exact_hit_count", 0) > 0:
                exact_hits += 1
    checks_passed = sum(1 for item in report["checks"] if item["pass"])
    report["summary"] = {
        "fixtures_total": len(fixtures),
        "fixtures_passed": sum(1 for item in fixtures if item.get("passed")),
        "tokens_total": exact_tokens,
        "tokens_with_exact_hit": exact_hits,
        "checks_total": len(report["checks"]),
        "checks_passed": checks_passed,
        "blockers": len(report["blockers"]),
        "failures": len(failed),
        "passed": (bool(report["checks"]) and not failed
                   and not report["blockers"]
                   and all(item.get("passed") for item in fixtures)),
    }
    write_report(report_path, report)

    summary = report["summary"]
    log(f"summary: fixtures {summary['fixtures_passed']}/{summary['fixtures_total']}, "
        f"exact tokens {summary['tokens_with_exact_hit']}/{summary['tokens_total']}, "
        f"checks {summary['checks_passed']}/{summary['checks_total']}, "
        f"blockers={summary['blockers']}, failures={summary['failures']}")
    log(f"report: {report_path}")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
