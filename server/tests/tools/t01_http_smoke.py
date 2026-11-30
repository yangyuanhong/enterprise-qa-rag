"""T01 real-HTTP smoke test on an ephemeral port.

This starts the real Flask app factory with the isolated test database and a
temporary in-process Werkzeug server, then checks health/login/profile/document
list over TCP. It does not upload files (that is covered by the isolated runner),
does not start the Vite frontend, and does not touch the real database, Chroma
index, or upload directory.

Prerequisite: run ``t01_isolated_run.py --reset`` first so the test database and
the ``t01_admin`` account exist.

Usage (from the repository root):
    server/.venv/Scripts/python.exe server/tests/tools/t01_http_smoke.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime"
TEST_DB_NAME = "db_enterprise_qa_t01"
TEST_USERNAME = "t01_admin"
TEST_PASSWORD = "t01-local-only"


def http_json(url: str, method: str = "GET", body: dict | None = None,
              token: str | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def main() -> int:
    os.environ["DB_NAME"] = TEST_DB_NAME
    os.environ["JWT_SECRET"] = "t01-local-jwt-secret-not-for-production-0123456789"
    os.environ["VISION_MODEL"] = ""
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    sys.path.insert(0, str(SERVER_DIR))

    from config import Config
    if Config.DB_NAME != TEST_DB_NAME:
        print(f"refusing to run: DB_NAME={Config.DB_NAME!r}", file=sys.stderr)
        return 1
    Config.UPLOAD_DIR = str(RUNTIME_DIR / "uploads")
    Config.IMAGE_DIR = str(RUNTIME_DIR / "uploads" / "images")
    Config.CHROMA_DIR = str(RUNTIME_DIR / "chroma_t01")
    Config.CHROMA_COLLECTION = "t01_verification"
    Config.VISION_MODEL = ""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    from app import create_app
    from werkzeug.serving import make_server

    app = create_app()
    app.config.update(TESTING=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    checks = []
    try:
        status, health = http_json(base + "/api/health")
        checks.append(("health", status == 200 and health.get("status") == "ok",
                       f"HTTP {status} {health}"))

        status, login = http_json(
            base + "/api/auth/login", "POST",
            {"username": TEST_USERNAME, "password": TEST_PASSWORD},
        )
        token = (login.get("data") or {}).get("token") if login.get("code") == 0 else None
        checks.append(("login", status == 200 and token is not None,
                       f"HTTP {status} code={login.get('code')}"))

        status, profile = http_json(base + "/api/auth/profile", token=token)
        checks.append(("profile", status == 200 and profile.get("code") == 0
                       and profile["data"].get("role") == "admin",
                       f"HTTP {status} role={(profile.get('data') or {}).get('role')}"))

        status, docs = http_json(base + "/api/documents?page=1&size=20", token=token)
        count = len((docs.get("data") or {}).get("list", []))
        checks.append(("document_list", status == 200 and docs.get("code") == 0 and count == 7,
                       f"HTTP {status} documents={count}"))
    finally:
        server.shutdown()
        thread.join(timeout=5)

    for name, ok, detail in checks:
        print(f"[http] {name}: {'ok' if ok else 'FAIL'} ({detail})")
    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"http smoke: {passed}/{len(checks)} passed (ephemeral port {port})")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
