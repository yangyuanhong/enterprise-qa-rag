"""Outbound-payload probe for the isolated WeChat online profile.

Run with the Hermes interpreter (not the server venv) from the Hermes source
directory, with ``PYTHONPATH`` containing this directory:

    python tests\\online_payload_probe.py

It starts a loopback-only fake OpenAI-compatible server, builds the real
``AIAgent`` twice (online profile home and a synthetic local home), and records
the exact JSON bodies Hermes would POST.  No real provider, WeChat gateway,
message, database or secret is touched.  The probe prints only booleans and
sizes, never message contents.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class _Wire:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        wire = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def do_GET(self):
                if self.path.endswith("/models"):
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "object": "list",
                        "data": [{"id": "deepseek-flash", "object": "model",
                                  "owned_by": "synthetic", "context_length": 131072}],
                    }).encode())
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("content-length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if not self.path.endswith("/chat/completions"):
                    self.send_response(404)
                    self.end_headers()
                    return
                wire.requests.append(body)
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    for chunk in (
                        {"id": "c1", "object": "chat.completion.chunk", "created": 1,
                         "model": "deepseek-flash",
                         "choices": [{"index": 0, "delta": {"role": "assistant",
                                                            "content": "合成在线回答"},
                                      "finish_reason": None}]},
                        {"id": "c1", "object": "chat.completion.chunk", "created": 1,
                         "model": "deepseek-flash",
                         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                                   "total_tokens": 12}},
                    ):
                        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                payload = {
                    "id": "c1", "object": "chat.completion", "created": 1,
                    "model": "deepseek-flash",
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant",
                                             "content": "合成在线回答"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                              "total_tokens": 12},
                }
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _home(root: Path, *, with_secret: bool) -> Path:
    home = root / ("local-home" if with_secret else "online-home")
    (home / "memories").mkdir(parents=True)
    (home / "sessions").mkdir()
    (home / "skills").mkdir()
    (home / "config.yaml").write_text(
        "model:\n  default: deepseek-flash\n  provider: custom\n"
        "memory:\n  enabled: true\n  user_profile_enabled: true\n",
        encoding="utf-8")
    if with_secret:
        (home / "SOUL.md").write_text("LOCAL_ONLY_SECRET_SOUL\n", encoding="utf-8")
        (home / "memories" / "MEMORY.md").write_text(
            "LOCAL_ONLY_SECRET_MEMORY\n", encoding="utf-8")
        (home / "memories" / "USER.md").write_text(
            "LOCAL_ONLY_SECRET_USER\n", encoding="utf-8")
    return home


def _copy_online_home(source: Path, root: Path) -> Path:
    """Copy only the safety-relevant profile config; leave .env and history behind."""
    home = root / "installed-online-home"
    (home / "memories").mkdir(parents=True)
    (home / "sessions").mkdir()
    (home / "skills").mkdir()
    (home / "workspace").mkdir()
    shutil.copy2(source / "config.yaml", home / "config.yaml")
    return home


def _agent(base_url: str):
    from run_agent import AIAgent
    return AIAgent(
        api_key="synthetic-key",
        base_url=base_url,
        model="deepseek-flash",
        provider="custom",
        platform="weixin",
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=False,
        enabled_toolsets=["tts"],
        max_iterations=2,
    )


def _run(home: Path, base_url: str, wire: _Wire) -> list[dict]:
    os.environ["HERMES_HOME"] = str(home)
    wire.requests.clear()
    agent = _agent(base_url)
    first = agent.run_conversation("第一轮合成问题：你好")
    agent.run_conversation(
        "第二轮合成问题：继续",
        conversation_history=first.get("messages") if isinstance(first, dict) else None)
    return list(wire.requests)


def _request_text(body: dict) -> str:
    return json.dumps(body, ensure_ascii=False)


def _tools(body: dict) -> set[str]:
    names = set()
    for tool in body.get("tools") or []:
        if isinstance(tool, dict):
            name = tool.get("name")
            if not name and isinstance(tool.get("function"), dict):
                name = tool["function"].get("name")
            if name:
                names.add(str(name))
    return names


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--online-home", default="",
                        help="installed online profile home; only its config.yaml is copied")
    args = parser.parse_args()
    from run_agent import AIAgent  # noqa: F401 - fail early with a clear ImportError
    wire = _Wire()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            if args.online_home:
                online = _copy_online_home(Path(args.online_home), root)
            else:
                online = _home(root, with_secret=False)
            local = _home(root, with_secret=True)
            online_requests = _run(online, wire.base_url, wire)
            local_requests = _run(local, wire.base_url, wire)
    finally:
        wire.close()

    online_text = "\n".join(_request_text(r) for r in online_requests)
    local_text = "\n".join(_request_text(r) for r in local_requests)
    first_online = online_requests[0] if online_requests else {}
    second_online = online_requests[-1] if len(online_requests) >= 2 else {}
    online_tools = _tools(first_online)
    second_messages = second_online.get("messages") or []

    checks = {
        "at_least_two_online_requests": len(online_requests) >= 2,
        "first_request_present": bool(first_online),
        "no_local_soul_in_online": "LOCAL_ONLY_SECRET_SOUL" not in online_text,
        "no_local_memory_in_online": "LOCAL_ONLY_SECRET_MEMORY" not in online_text,
        "no_local_user_memory_in_online": "LOCAL_ONLY_SECRET_USER" not in online_text,
        "control_home_does_load_secret": "LOCAL_ONLY_SECRET_MEMORY" in local_text,
        # Hermes may expose a progressive-disclosure catalog instead of one
        # schema per tool, so check the whole outbound body as well.
        "tts_tool_available_online": (
            "text_to_speech" in online_tools or "text_to_speech" in online_text),
        "no_kb_mcp_tool_online": (
            not any(name.startswith("mcp__enterprise_kb__") for name in online_tools)
            and "mcp__enterprise_kb__" not in online_text),
        "second_turn_carries_first_online_text": any(
            "第一轮合成问题" in _request_text(m) for m in second_messages if isinstance(m, dict)),
        "second_turn_has_no_local_secret": "LOCAL_ONLY_SECRET" not in _request_text(second_online),
    }
    print(json.dumps({
        "checks": checks,
        "online_tool_names": sorted(online_tools),
        "online_request_count": len(online_requests),
    }, ensure_ascii=False, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
