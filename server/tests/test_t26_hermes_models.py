"""T26 offline checks: admin-only Hermes (WeChat) online model settings.

All Hermes files live in a temporary home.  HTTP and subprocess calls are
mocked, so these tests never touch a real gateway, WeChat account, DeepSeek
key, network endpoint, KB, Chroma, MySQL or the deployment profile.

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t26_hermes_models -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from .test_t13_security_hardening import T13AppBase
else:  # pragma: no cover - direct execution fallback
    from test_t13_security_hardening import T13AppBase

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from flask import Flask  # noqa: E402

from api.hermes_model_settings import hermes_model_settings_bp  # noqa: E402
from extensions import db  # noqa: E402
from models import User  # noqa: E402
from services import hermes_model_service as service_module  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.hermes_model_service import (  # noqa: E402
    HermesModelError,
    HermesModelService,
)

PROFILE_CONFIG = """\
# operator comment must survive
_config_version: 54
model:
  default: deepseek-flash  # keep this comment
  provider: deepseek
  streaming: true
agent:
  max_turns: 20
terminal:
  backend: local
platform_toolsets:
  weixin:
    - tts
platforms:
  weixin:
    stt_echo_transcripts: false
    gateway_restart_notification: false
plugins:
  enabled:
    - enterprise-kb-weixin-bridge
  entries:
    enterprise-kb-weixin-bridge:
      allow_tool_override: false
      settings:
        online_mode: true
        allow_online_excerpts: false
        kb_id: 9
mcp_servers: {}
"""


class HermesFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.profile = self.home / "profiles" / "wechat-online"
        self.profile.mkdir(parents=True)
        (self.profile / "config.yaml").write_text(PROFILE_CONFIG, encoding="utf-8")
        (self.profile / ".env").write_text(
            "DEEPSEEK_API_KEY=sk-test-secret-not-real\n", encoding="utf-8")
        self.service = HermesModelService(home=self.home)

    def write_gateway_state(self, start_time: float, **overrides) -> None:
        state = {
            "gateway_state": "running",
            "pid": os.getpid(),
            "hermes_home": str(self.home),
            "start_time": int(start_time * 100),
            "served_profiles": ["default", "wechat-online"],
            "platforms": {"weixin": {"state": "connected"}},
            "updated_at": "2026-12-02T00:00:00+00:00",
        }
        state.update(overrides)
        (self.home / "gateway_state.json").write_text(
            json.dumps(state), encoding="utf-8")


class StatusTests(HermesFixture):
    def test_status_is_read_only_and_never_calls_http_or_cli(self) -> None:
        with (
            patch.object(service_module.httpx, "Client",
                         side_effect=AssertionError("no HTTP")),
            patch.object(service_module.subprocess, "run",
                         side_effect=AssertionError("no CLI")),
        ):
            status = self.service.status()
        self.assertEqual(status["saved_model"], "deepseek-flash")
        self.assertEqual(status["models"], ["deepseek-flash", "deepseek-v4-pro"])
        self.assertEqual(status["preferred_model"], "deepseek-v4-pro")
        self.assertTrue(status["has_api_key"])
        self.assertEqual(status["endpoint"], "https://api.deepseek.com/v1")
        self.assertTrue(status["endpoint_trusted"])
        self.assertEqual(status["current_model_status"], "unknown")

    def test_current_model_unknown_when_config_is_newer_than_gateway(self) -> None:
        mtime = (self.profile / "config.yaml").stat().st_mtime
        self.write_gateway_state(mtime - 100)
        status = self.service.status()
        self.assertIsNone(status["current_model"])
        self.assertFalse(status["current_model_verified"])
        self.assertEqual(status["current_model_status"], "unknown")
        self.assertTrue(status["gateway"]["profile_served"])

    def test_current_model_verified_only_after_a_later_gateway_start(self) -> None:
        mtime = (self.profile / "config.yaml").stat().st_mtime
        self.write_gateway_state(mtime + 10)
        status = self.service.status()
        self.assertEqual(status["current_model"], "deepseek-flash")
        self.assertTrue(status["current_model_verified"])

    def test_explicit_gateway_model_is_verified(self) -> None:
        self.write_gateway_state(time.time(), current_model="deepseek-v4-pro")
        status = self.service.status()
        self.assertEqual(status["current_model"], "deepseek-v4-pro")
        self.assertTrue(status["current_model_verified"])

    def test_dead_gateway_pid_is_reported_as_stopped(self) -> None:
        self.write_gateway_state(time.time(), pid=2**31 - 1)
        gateway = self.service.status()["gateway"]
        if gateway["running"] is None:  # psutil unavailable: cannot verify
            self.skipTest("psutil unavailable")
        self.assertFalse(gateway["running"])
        self.assertEqual(gateway["state"], "stopped")
        self.assertFalse(gateway["connected"])

    def test_home_mismatch_is_not_reported_as_connected(self) -> None:
        self.write_gateway_state(time.time(), hermes_home=str(self.home / "other"))
        gateway = self.service.status()["gateway"]
        self.assertEqual(gateway["state"], "unknown")
        self.assertIsNone(gateway["connected"])
        self.assertEqual(gateway["reason"], "home_mismatch")

    def test_untrusted_configured_endpoint_is_reported_not_used(self) -> None:
        (self.profile / ".env").write_text(
            "DEEPSEEK_API_KEY=sk-test-secret-not-real\n"
            "DEEPSEEK_BASE_URL=https://api.deepseek.com.evil.example/v1\n",
            encoding="utf-8",
        )
        status = self.service.status()
        self.assertFalse(status["endpoint_trusted"])
        self.assertIn("api.deepseek.com.evil.example", status["endpoint"])
        self.assertTrue(status["endpoint_error"])


class SaveTests(HermesFixture):
    def test_save_preserves_comments_and_all_other_fields(self) -> None:
        original = (self.profile / "config.yaml").read_text(encoding="utf-8")
        result = self.service.save_model("deepseek-v4-pro")
        self.assertTrue(result["changed"])
        self.assertEqual(result["saved_model"], "deepseek-v4-pro")
        updated = (self.profile / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("# operator comment must survive", updated)
        self.assertIn("default: deepseek-v4-pro  # keep this comment", updated)
        self.assertIn("mcp_servers: {}", updated)
        self.assertIn("online_mode: true", updated)
        self.assertIn("allow_online_excerpts: false", updated)
        self.assertNotIn("sk-test-secret-not-real", updated)
        # Every line outside the model value is byte-identical.
        self.assertEqual(
            original.replace("default: deepseek-flash", "default: deepseek-v4-pro"),
            updated,
        )

    def test_save_same_model_is_idempotent_and_does_not_rewrite(self) -> None:
        before = (self.profile / "config.yaml").read_text(encoding="utf-8")
        before_mtime = (self.profile / "config.yaml").stat().st_mtime_ns
        result = self.service.save_model("deepseek-flash")
        self.assertFalse(result["changed"])
        self.assertEqual(
            (self.profile / "config.yaml").read_text(encoding="utf-8"), before)
        self.assertEqual(
            (self.profile / "config.yaml").stat().st_mtime_ns, before_mtime)

    def test_save_rejects_unlisted_or_non_string_model(self) -> None:
        for value in ("deepseek-v4", "gpt-4o", "", None, 123):
            with self.subTest(value=value):
                with self.assertRaises(HermesModelError):
                    self.service.save_model(value)
        self.assertIn(
            "default: deepseek-flash",
            (self.profile / "config.yaml").read_text(encoding="utf-8"))

    def test_atomic_failure_leaves_original_config_untouched(self) -> None:
        before = (self.profile / "config.yaml").read_text(encoding="utf-8")
        with patch.object(service_module.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.service.save_model("deepseek-v4-pro")
        self.assertEqual(
            (self.profile / "config.yaml").read_text(encoding="utf-8"), before)
        leftovers = list(self.profile.glob(".config.yaml.*.tmp"))
        self.assertEqual(leftovers, [])

    def test_save_does_not_modify_env_or_isolation_sections(self) -> None:
        env_before = (self.profile / ".env").read_text(encoding="utf-8")
        self.service.save_model("deepseek-v4-pro")
        self.assertEqual(
            (self.profile / ".env").read_text(encoding="utf-8"), env_before)
        text = (self.profile / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("mcp_servers: {}", text)
        self.assertIn("online_mode: true", text)
        self.assertIn("gateway_restart_notification: false", text)

    def test_save_preserves_crlf_line_endings(self) -> None:
        (self.profile / "config.yaml").write_bytes(
            PROFILE_CONFIG.replace("\n", "\r\n").encode("utf-8"))
        self.service.save_model("deepseek-v4-pro")
        raw = (self.profile / "config.yaml").read_bytes()
        self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"))
        self.assertIn(b"default: deepseek-v4-pro", raw)

    def test_save_supports_model_key_without_default(self) -> None:
        (self.profile / "config.yaml").write_text(
            "model:\n  model: deepseek-flash\n  provider: deepseek\n", encoding="utf-8")
        result = self.service.save_model("deepseek-v4-pro")
        self.assertEqual(result["saved_model_key"], "model")
        text = (self.profile / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("model: deepseek-v4-pro", text)


class NotificationTests(HermesFixture):
    def test_notification_setting_is_forced_false_without_touching_other_fields(self) -> None:
        config = PROFILE_CONFIG.replace(
            "gateway_restart_notification: false",
            "gateway_restart_notification: true  # no ping")
        (self.profile / "config.yaml").write_text(config, encoding="utf-8")
        changed = self.service._ensure_notifications_suppressed()
        self.assertTrue(changed)
        text = (self.profile / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("gateway_restart_notification: false  # no ping", text)
        self.assertIn("mcp_servers: {}", text)
        self.assertIn("online_mode: true", text)

    def test_notification_setting_is_added_when_absent(self) -> None:
        (self.profile / "config.yaml").write_text(
            "model:\n  default: deepseek-flash\n  provider: deepseek\n",
            encoding="utf-8")
        self.assertTrue(self.service._ensure_notifications_suppressed())
        text = (self.profile / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("platforms:", text)
        self.assertIn("gateway_restart_notification: false", text)


class FakeResponse:
    def __init__(self, status_code: int = 200, body: dict | None = None) -> None:
        self.status_code = status_code
        self._body = body if body is not None else {
            "choices": [{"message": {"content": "OK"}}]}

    def json(self) -> dict:
        return self._body


class FakeClient:
    instances: list["FakeClient"] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.posts: list[dict] = []
        FakeClient.instances.append(self)

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *args) -> None:
        return None

    def post(self, url: str, **kwargs):
        self.posts.append({"url": url, **kwargs})
        return FakeResponse()


class ConnectivityTests(HermesFixture):
    def setUp(self) -> None:
        super().setUp()
        FakeClient.instances = []

    def test_probe_uses_only_the_fixed_trusted_endpoint_and_never_returns_key(self) -> None:
        with patch.object(service_module.httpx, "Client", FakeClient):
            result = self.service.test_connection("deepseek-v4-pro")
        self.assertTrue(result["ok"])
        client = FakeClient.instances[-1]
        self.assertFalse(client.kwargs["trust_env"])
        self.assertFalse(client.kwargs["follow_redirects"])
        post = client.posts[-1]
        self.assertEqual(post["url"], "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(post["json"]["model"], "deepseek-v4-pro")
        self.assertIn("sk-test-secret-not-real", post["headers"]["Authorization"])
        self.assertNotIn("sk-test-secret-not-real", json.dumps(result))

    def test_untrusted_configured_endpoint_is_rejected_before_http(self) -> None:
        (self.profile / ".env").write_text(
            "DEEPSEEK_API_KEY=sk-test-secret-not-real\n"
            "DEEPSEEK_BASE_URL=https://evil.example/v1\n",
            encoding="utf-8")
        with patch.object(service_module.httpx, "Client",
                          side_effect=AssertionError("no HTTP")):
            with self.assertRaises(HermesModelError) as raised:
                self.service.test_connection("deepseek-flash")
        self.assertIn("受信任", str(raised.exception))

    def test_non_deepseek_provider_is_rejected(self) -> None:
        config = (self.profile / "config.yaml").read_text(encoding="utf-8")
        (self.profile / "config.yaml").write_text(
            config.replace("provider: deepseek", "provider: openai"),
            encoding="utf-8")
        with patch.object(service_module.httpx, "Client",
                          side_effect=AssertionError("no HTTP")):
            with self.assertRaises(HermesModelError):
                self.service.test_connection("deepseek-flash")

    def test_unlisted_model_is_rejected_before_http(self) -> None:
        with patch.object(service_module.httpx, "Client",
                          side_effect=AssertionError("no HTTP")):
            with self.assertRaises(HermesModelError):
                self.service.test_connection("deepseek-v4")

    def test_auth_failure_is_safe_and_does_not_leak_key(self) -> None:
        class DeniedClient(FakeClient):
            def post(self, url: str, **kwargs):
                self.posts.append({"url": url, **kwargs})
                return FakeResponse(status_code=401, body={"error": "bad key"})

        with patch.object(service_module.httpx, "Client", DeniedClient):
            with self.assertRaises(HermesModelError) as raised:
                self.service.test_connection("deepseek-flash")
        message = str(raised.exception)
        self.assertNotIn("sk-test-secret-not-real", message)
        self.assertIn("401", message)


class ReloadTests(HermesFixture):
    def setUp(self) -> None:
        super().setUp()
        (self.home / "bin").mkdir()
        self.executable = self.home / "bin" / "hermes.exe"
        self.executable.write_bytes(b"fake")

    def test_reload_uses_fixed_args_and_reports_actual_connection(self) -> None:
        mtime = (self.profile / "config.yaml").stat().st_mtime
        self.write_gateway_state(mtime - 100)
        captured: dict = {}

        def fake_run(command, **kwargs):
            captured["command"] = command
            captured["kwargs"] = kwargs
            self.write_gateway_state(mtime + 10)
            return SimpleNamespace(returncode=0)

        with patch.object(service_module.subprocess, "run", side_effect=fake_run), \
                patch.object(service_module.time, "sleep", return_value=None):
            result = self.service.reload_gateway()

        self.assertEqual(captured["command"], [
            str(self.executable), "gateway", "restart", "--detach", "--yes"])
        self.assertEqual(captured["kwargs"]["cwd"], str(self.home))
        self.assertEqual(captured["kwargs"]["env"]["HERMES_HOME"], str(self.home))
        self.assertNotIn("HERMES_PROFILE", captured["kwargs"]["env"])
        self.assertEqual(captured["kwargs"]["timeout"], 60.0)
        self.assertNotIn("shell", captured["kwargs"])
        self.assertTrue(result["reload"]["ok"])
        self.assertTrue(result["reload"]["gateway"]["connected"])
        self.assertTrue(result["current_model_verified"])
        self.assertEqual(result["current_model"], "deepseek-flash")

    def test_reload_failure_reports_not_ok_without_claiming_connection(self) -> None:
        mtime = (self.profile / "config.yaml").stat().st_mtime
        self.write_gateway_state(mtime - 100)
        with patch.object(service_module.subprocess, "run",
                          return_value=SimpleNamespace(returncode=1)), \
                patch.object(service_module, "RELOAD_CONNECT_TIMEOUT_SECONDS", 0), \
                patch.object(service_module.time, "sleep", return_value=None):
            result = self.service.reload_gateway()
        self.assertFalse(result["reload"]["ok"])
        self.assertEqual(result["reload"]["returncode"], 1)
        # The old gateway may still be connected; report actual state, not a guess.
        self.assertTrue(result["reload"]["gateway"]["connected"])

    def test_reload_timeout_is_reported_as_unknown(self) -> None:
        import subprocess as subprocess_module

        with patch.object(service_module.subprocess, "run",
                          side_effect=subprocess_module.TimeoutExpired("hermes", 60)), \
                patch.object(service_module, "RELOAD_CONNECT_TIMEOUT_SECONDS", 0), \
                patch.object(service_module.time, "sleep", return_value=None):
            result = self.service.reload_gateway()
        self.assertFalse(result["reload"]["ok"])
        self.assertTrue(result["reload"]["timed_out"])
        self.assertIsNone(result["reload"]["returncode"])

    def test_missing_executable_raises_before_any_process_start(self) -> None:
        self.executable.unlink()
        with patch.object(service_module.subprocess, "run",
                          side_effect=AssertionError("no process")):
            with self.assertRaises(HermesModelError) as raised:
                self.service.reload_gateway()
        self.assertIn("可执行文件", str(raised.exception))

    def test_reload_refuses_an_unsupported_saved_model(self) -> None:
        config = (self.profile / "config.yaml").read_text(encoding="utf-8")
        (self.profile / "config.yaml").write_text(
            config.replace("default: deepseek-flash", "default: gpt-4o"),
            encoding="utf-8")
        with patch.object(service_module.subprocess, "run",
                          side_effect=AssertionError("no process")):
            with self.assertRaises(HermesModelError) as raised:
                self.service.reload_gateway()
        self.assertIn("允许列表", str(raised.exception))


class HermesApiTests(T13AppBase):
    def setUp(self) -> None:
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        profile = self.home / "profiles" / "wechat-online"
        profile.mkdir(parents=True)
        (profile / "config.yaml").write_text(PROFILE_CONFIG, encoding="utf-8")
        (profile / ".env").write_text(
            "DEEPSEEK_API_KEY=sk-test-secret-not-real\n", encoding="utf-8")
        self.env_patch = patch.dict(
            os.environ, {"HERMES_HOME": str(self.home)}, clear=False)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.app.register_blueprint(
            hermes_model_settings_bp, url_prefix="/api/model-settings/hermes")
        self.admin = self.make_user("admin26", "AdminPass123", role="admin")
        self.user = self.make_user("user26", "UserPass123", role="user")
        self.admin_headers = {"Authorization": f"Bearer {self.token(self.admin)}"}
        self.user_headers = {"Authorization": f"Bearer {self.token(self.user)}"}

    def token(self, user: User) -> str:
        with self.app.app_context():
            return AuthService.create_token(user)

    def test_all_endpoints_require_admin(self) -> None:
        for method, path in (
            ("get", ""), ("put", ""), ("post", "/test"), ("post", "/reload"),
        ):
            with self.subTest(method=method, path=path):
                response = getattr(self.client, method)(
                    "/api/model-settings/hermes" + path,
                    json={"model": "deepseek-flash"} if method in ("put",) else None,
                )
                self.assertEqual(response.status_code, 401)
                response = getattr(self.client, method)(
                    "/api/model-settings/hermes" + path,
                    json={"model": "deepseek-flash"} if method in ("put",) else None,
                    headers=self.user_headers,
                )
                self.assertEqual(response.status_code, 403)

    def test_read_and_save_are_separate(self) -> None:
        response = self.client.get(
            "/api/model-settings/hermes", headers=self.admin_headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["saved_model"], "deepseek-flash")
        with patch.object(service_module.subprocess, "run",
                          side_effect=AssertionError("save must not reload")):
            response = self.client.put(
                "/api/model-settings/hermes",
                json={"model": "deepseek-v4-pro"}, headers=self.admin_headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["data"]["saved_model"], "deepseek-v4-pro")

    def test_bodies_cannot_control_home_profile_endpoint_or_provider(self) -> None:
        for payload in (
            {"model": "deepseek-flash", "home": "C:/tmp"},
            {"model": "deepseek-flash", "profile": "default"},
            {"model": "deepseek-flash", "endpoint": "https://evil.example"},
            {"model": "deepseek-flash", "provider": "openai"},
            {"model": "deepseek-flash", "api_key": "sk-evil"},
        ):
            with self.subTest(payload=payload):
                response = self.client.put(
                    "/api/model-settings/hermes",
                    json=payload, headers=self.admin_headers)
                self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/api/model-settings/hermes/test",
            json={"model": "deepseek-flash", "base_url": "https://evil.example"},
            headers=self.admin_headers)
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/api/model-settings/hermes/reload",
            json={"model": "deepseek-flash"}, headers=self.admin_headers)
        self.assertEqual(response.status_code, 400)

    def test_test_and_reload_are_explicit_and_safe(self) -> None:
        status = {
            "profile": "wechat-online", "saved_model": "deepseek-flash",
            "current_model": None, "current_model_status": "unknown",
            "current_model_verified": False, "gateway": {},
        }
        with patch.object(HermesModelService, "test_connection",
                          return_value={"ok": True, "model": "deepseek-flash",
                                        "endpoint": "https://api.deepseek.com/v1",
                                        "latency_ms": 1}) as test_call:
            response = self.client.post(
                "/api/model-settings/hermes/test",
                json={"model": "deepseek-flash"}, headers=self.admin_headers)
        self.assertEqual(response.status_code, 200)
        test_call.assert_called_once_with("deepseek-flash")
        with patch.object(HermesModelService, "reload_gateway",
                          return_value={"reload": {"ok": True}, **status}) as reload_call:
            response = self.client.post(
                "/api/model-settings/hermes/reload", json={},
                headers=self.admin_headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["data"]["reload"]["ok"])
        reload_call.assert_called_once_with()

    def test_response_contains_no_secret(self) -> None:
        response = self.client.get(
            "/api/model-settings/hermes", headers=self.admin_headers)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("sk-test-secret-not-real", response.get_data(as_text=True))
        self.assertNotIn("DEEPSEEK_API_KEY", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
