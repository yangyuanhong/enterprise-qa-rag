"""T27 AICodeWith 生图任务契约：专用权限、幂等、官方 URL 允许列表、有界轮询。

全部使用内存 SQLite、临时凭据文件和假的 urllib 上游；不连接 MySQL、Chroma、
Ollama、AICodeWith，不读取任何真实密钥，也不访问结果 URL。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t27_image_generation -v
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from api.integration import integration_bp  # noqa: E402
from config import Config  # noqa: E402
from extensions import db  # noqa: E402
from models import IntegrationImageTask, User  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.image_generation import (  # noqa: E402
    _NoRedirectHandler,
    validate_result_url,
)
from services.integration_auth import IntegrationAuthService  # noqa: E402


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class FakeResponse:
    """Just enough of an ``http.client.HTTPResponse`` for the service."""

    def __init__(self, payload=None, status: int = 200, raw: bytes | None = None):
        self.status = status
        self._body = raw if raw is not None else json.dumps(payload).encode("utf-8")

    def read(self, amount: int = -1) -> bytes:
        if amount is None or amount < 0:
            data, self._body = self._body, b""
            return data
        data, self._body = self._body[:amount], self._body[amount:]
        return data

    def getheader(self, name, default=None):
        return default

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeUpstream:
    """Records exact requests and returns scripted create/poll responses."""

    def __init__(self, create=None, polls=None):
        self.calls = []
        self.create = create if create is not None else (
            lambda: FakeResponse({"id": "task_1", "status": "pending"}))
        self.polls = list(polls or [])

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if request.full_url.endswith("/v1/images/generations"):
            result = self.create() if callable(self.create) else self.create
        elif "/v1/tasks/" in request.full_url:
            if not self.polls:
                result = FakeResponse({"id": "task_1", "status": "processing"})
            else:
                result = self.polls.pop(0)
                if callable(result):
                    result = result()
        else:
            raise AssertionError(f"unexpected upstream URL: {request.full_url}")
        if isinstance(result, BaseException):
            raise result
        return result

    @property
    def create_calls(self):
        return [call for call in self.calls
                if call[0].full_url.endswith("/v1/images/generations")]

    @property
    def poll_calls(self):
        return [call for call in self.calls if "/v1/tasks/" in call[0].full_url]


class ImageGenerationApiTests(unittest.TestCase):
    TOKEN_A = "t27-token-a-0123456789abcdef"
    TOKEN_B = "t27-token-b-0123456789abcdef"
    CHAT_SCOPE = "f" * 64
    OTHER_SCOPE = "e" * 64
    DELIVERY_CHAT = "wechat:private:123456789"
    DELIVERY_SCOPE = sha256_text(DELIVERY_CHAT)

    def setUp(self) -> None:
        runtime_root = SERVER_DIR / "tests" / ".runtime"
        runtime_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=runtime_root)
        self.tmp_path = Path(self.tmp.name)
        self._old_config = {
            name: getattr(Config, name) for name in (
                "INTEGRATION_ENABLED", "INTEGRATION_CREDENTIALS_FILE",
                "AICODEWITH_API_KEY", "AICODEWITH_TIMEOUT_SECONDS",
                "AICODEWITH_TASK_TIMEOUT_SECONDS",
                "AICODEWITH_POLL_INTERVAL_SECONDS", "AICODEWITH_MAX_POLLS",
                "AICODEWITH_MAX_PROMPT_CHARS", "AICODEWITH_MAX_URL_CHARS",
                "AICODEWITH_MAX_RESPONSE_BYTES",
            )
        }
        Config.INTEGRATION_ENABLED = True
        Config.INTEGRATION_CREDENTIALS_FILE = str(self.tmp_path / "credentials.json")
        Config.AICODEWITH_API_KEY = "sk-acw-test-only-not-a-real-key"
        Config.AICODEWITH_TIMEOUT_SECONDS = 2.0
        Config.AICODEWITH_TASK_TIMEOUT_SECONDS = 60.0
        Config.AICODEWITH_POLL_INTERVAL_SECONDS = 0.0
        Config.AICODEWITH_MAX_POLLS = 5
        Config.AICODEWITH_MAX_PROMPT_CHARS = 1000
        Config.AICODEWITH_MAX_URL_CHARS = 2000
        Config.AICODEWITH_MAX_RESPONSE_BYTES = 1024 * 1024
        self._reset_auth_cache()
        self.addCleanup(self._restore)

        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite://",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            TESTING=True,
        )
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self._teardown_db)
        db.create_all()
        self.app.register_blueprint(integration_bp, url_prefix="/api/integration")
        self.client = self.app.test_client()

        self.user = User(username="hermes", password=AuthService.hash_password(
            "not-a-real-password"), nickname="hermes", role="user", status=1)
        self.other = User(username="other", password=AuthService.hash_password(
            "not-a-real-password"), nickname="other", role="user", status=1)
        db.session.add_all([self.user, self.other])
        db.session.commit()
        self.write_credentials()

    def _reset_auth_cache(self) -> None:
        IntegrationAuthService._clients = None
        IntegrationAuthService._cache_key = None

    def _restore(self) -> None:
        self._reset_auth_cache()
        for name, value in self._old_config.items():
            setattr(Config, name, value)
        self.tmp.cleanup()

    def _teardown_db(self) -> None:
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _client_entry(self, name: str, token: str, permissions: list[str],
                      username: str = "hermes") -> dict:
        return {
            "name": name,
            "token_sha256": sha256_text(token),
            "username": username,
            "kb_ids": [1],
            "permissions": permissions,
        }

    def write_credentials(self, clients: list[dict] | None = None) -> None:
        if clients is None:
            clients = [self._client_entry(
                "wechat-install-a", self.TOKEN_A, ["image"])]
        Path(Config.INTEGRATION_CREDENTIALS_FILE).write_text(
            json.dumps({"clients": clients}), encoding="utf-8")
        self._reset_auth_cache()

    def headers(self, token: str = TOKEN_A) -> dict:
        return {"Authorization": f"Bearer {token}"}

    def post(self, path: str, body: dict, token: str = TOKEN_A):
        return self.client.post(path, json=body, headers=self.headers(token))

    def get(self, path: str, token: str = TOKEN_A, scope: str | None = None):
        if "/image/tasks/" in path and "?" not in path:
            value = self.CHAT_SCOPE if scope is None else scope
            path = f"{path}?chat_scope={value}"
        return self.client.get(path, headers=self.headers(token))

    def generate(self, prompt: str = "一只橘猫坐在窗台上", key: str = "a" * 64,
                 token: str = TOKEN_A, extra: dict | None = None,
                 scope: str | None = None):
        body = {
            "prompt": prompt,
            "idempotency_key": key,
            "chat_scope": self.CHAT_SCOPE if scope is None else scope,
        }
        if extra:
            body.update(extra)
        return self.post("/api/integration/image/generate", body, token)

    def seed_reference(self, *, task_id: int = 3,
                       client_name: str = "wechat-install-a",
                       scope: str | None = None,
                       recipient: str | None = None,
                       account: str = "a" * 64,
                       status: str = IntegrationImageTask.STATUS_COMPLETED,
                       result_url: str = "https://api.aicodewith.ai/v1/files/ref.png?sig=1"):
        now = datetime.now()
        task = IntegrationImageTask(
            id=task_id,
            client_name=client_name,
            idempotency_key=f"ref-{task_id:064d}",
            chat_scope=self.DELIVERY_SCOPE if scope is None else scope,
            recipient_key=self.DELIVERY_CHAT if recipient is None else recipient,
            account_id=account,
            status=status,
            upstream_task_id="task_ref",
            result_url=result_url,
            delivery_state="skipped",
            image_state="confirmed",
            poll_count=1,
            deadline_at=now + timedelta(seconds=60),
            next_poll_at=now,
            created_at=now,
            updated_at=now,
            finished_at=now,
        )
        db.session.add(task)
        db.session.commit()
        return task

    def test_image_permission_is_dedicated_and_fails_closed(self):
        self.write_credentials([self._client_entry(
            "wechat-install-a", self.TOKEN_A, ["search"])])
        response = self.generate()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["data"]["error_code"], "scope_denied")

    def test_generate_uses_the_fixed_official_async_contract(self):
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            response = self.generate(
                prompt="一只橘猫坐在窗台上",
                extra={"message_id": "wechat-message-1"},
            )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertGreater(data["task_id"], 0)
        self.assertEqual(data["status"], "queued")
        self.assertNotIn("一只橘猫坐在窗台上", json.dumps(data))

        self.assertEqual(len(upstream.create_calls), 1)
        request, _timeout = upstream.create_calls[0]
        self.assertEqual(request.full_url,
                         "https://api.aicodewith.ai/v1/images/generations")
        self.assertEqual(request.get_method(), "POST")
        headers = {key.lower(): value for key, value in request.header_items()}
        self.assertEqual(headers["authorization"],
                         f"Bearer {Config.AICODEWITH_API_KEY}")
        self.assertEqual(headers["content-type"], "application/json")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body, {
            "model": "gpt-image-2",
            "prompt": "一只橘猫坐在窗台上",
            "size": "1:1",
            "resolution": "1K",
            "n": 1,
            "quality": "medium",
        })
        task = db.session.get(IntegrationImageTask, data["task_id"])
        self.assertEqual(task.upstream_task_id, "task_1")
        self.assertFalse(hasattr(task, "prompt"))

    def test_same_message_key_dedupes_and_charges_only_one_create(self):
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            first = self.generate(key="b" * 64).get_json()["data"]
            second = self.generate(key="b" * 64).get_json()["data"]
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(first["status"], "queued")
        self.assertEqual(len(upstream.create_calls), 1)
        self.assertEqual(IntegrationImageTask.query.count(), 1)

    def test_generate_accepts_a_private_delivery_snapshot_only(self):
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            response = self.generate(
                key="9" * 64,
                scope=self.DELIVERY_SCOPE,
                extra={
                    "recipient_key": self.DELIVERY_CHAT,
                    "account_id": "a" * 64,
                },
            )
            data = response.get_json()["data"]
            self.assertEqual(response.status_code, 200)
            self.assertTrue(data["auto_delivery"])
            self.assertEqual(data["delivery_state"], "pending")
            self.assertEqual(data["image_state"], "pending")
            task = db.session.get(IntegrationImageTask, data["task_id"])
            self.assertEqual(task.recipient_key, self.DELIVERY_CHAT)
            self.assertEqual(task.account_id, "a" * 64)
            self.assertEqual(task.chat_scope, self.DELIVERY_SCOPE)

            group_key = "wechat:group:123"
            group = self.generate(
                key="8" * 64,
                scope=sha256_text(group_key),
                extra={
                    "recipient_key": group_key,
                    "account_id": "a" * 64,
                },
            )
            missing_account = self.generate(
                key="7" * 64,
                scope=self.DELIVERY_SCOPE,
                extra={"recipient_key": self.DELIVERY_CHAT},
            )
            wrong_scope = self.generate(
                key="6" * 64,
                scope="f" * 64,
                extra={
                    "recipient_key": self.DELIVERY_CHAT,
                    "account_id": "a" * 64,
                },
            )
        self.assertEqual(group.status_code, 400)
        self.assertEqual(missing_account.status_code, 400)
        self.assertEqual(wrong_scope.status_code, 400)

    def test_image_to_image_passes_only_the_same_owned_reference_url(self):
        self.seed_reference(task_id=3)
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            response = self.generate(
                prompt="把背景换成雪地",
                key="c" * 64,
                scope=self.DELIVERY_SCOPE,
                extra={
                    "recipient_key": self.DELIVERY_CHAT,
                    "account_id": "a" * 64,
                    "reference_task_id": 3,
                },
            )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "queued")
        self.assertEqual(len(upstream.create_calls), 1)
        body = json.loads(upstream.create_calls[0][0].data.decode("utf-8"))
        self.assertEqual(body["prompt"], "把背景换成雪地")
        self.assertEqual(body["image_urls"], [
            "https://api.aicodewith.ai/v1/files/ref.png?sig=1"])
        self.assertEqual(set(body), {
            "model", "prompt", "size", "resolution", "n", "quality",
            "image_urls",
        })
        task = db.session.get(IntegrationImageTask, data["task_id"])
        self.assertFalse(hasattr(task, "reference_task_id"))
        self.assertEqual(task.result_url, "")
        self.assertEqual(IntegrationImageTask.query.count(), 2)

    def test_image_to_image_rejects_cross_chat_account_and_credential(self):
        cases = [
            ("cross-chat", {"scope": self.OTHER_SCOPE,
                            "recipient": "wechat:private:531641461"}),
            ("cross-chat-group", {
                "scope": sha256_text("wechat:group:1"),
                "recipient": "wechat:group:1"}),
            ("cross-account", {"account": "b" * 64}),
            ("cross-credential", {"client_name": "other-client"}),
            ("not-completed", {"status": IntegrationImageTask.STATUS_QUEUED}),
            ("invalid-url", {"result_url": "http://evil.example/x.png"}),
            ("empty-url", {"result_url": ""}),
        ]
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            for index, (name, values) in enumerate(cases, start=10):
                with self.subTest(name):
                    self.seed_reference(task_id=index, **values)
                    response = self.generate(
                        key=f"{index:064d}",
                        scope=self.DELIVERY_SCOPE,
                        extra={
                            "recipient_key": self.DELIVERY_CHAT,
                            "account_id": "a" * 64,
                            "reference_task_id": index,
                        },
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(
                        response.get_json()["data"]["error_code"],
                        "reference_unavailable")
        self.assertEqual(upstream.create_calls, [])

    def test_image_to_image_rejects_missing_or_invalid_reference(self):
        self.seed_reference(task_id=3)
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            missing = self.generate(
                key="d" * 64, scope=self.DELIVERY_SCOPE,
                extra={
                    "recipient_key": self.DELIVERY_CHAT,
                    "account_id": "a" * 64,
                    "reference_task_id": 999,
                })
            malformed = self.generate(
                key="e" * 64, scope=self.DELIVERY_SCOPE,
                extra={
                    "recipient_key": self.DELIVERY_CHAT,
                    "account_id": "a" * 64,
                    "reference_task_id": "abc",
                })
            no_target = self.generate(
                key="f" * 64, scope=self.DELIVERY_SCOPE,
                extra={"reference_task_id": 3})
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(missing.get_json()["data"]["error_code"],
                         "reference_unavailable")
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.get_json()["data"]["error_code"],
                         "invalid_reference")
        self.assertEqual(no_target.status_code, 400)
        self.assertEqual(no_target.get_json()["data"]["error_code"],
                         "reference_target_required")
        self.assertEqual(upstream.create_calls, [])

    def test_image_to_image_same_key_charges_only_one_create(self):
        self.seed_reference(task_id=3)
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            first = self.generate(
                prompt="把背景换成雪地", key="1" * 64,
                scope=self.DELIVERY_SCOPE,
                extra={
                    "recipient_key": self.DELIVERY_CHAT,
                    "account_id": "a" * 64,
                    "reference_task_id": 3,
                }).get_json()["data"]
            second = self.generate(
                prompt="把背景换成雪地", key="1" * 64,
                scope=self.DELIVERY_SCOPE,
                extra={
                    "recipient_key": self.DELIVERY_CHAT,
                    "account_id": "a" * 64,
                    "reference_task_id": 3,
                }).get_json()["data"]
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(len(upstream.create_calls), 1)
        self.assertEqual(IntegrationImageTask.query.count(), 2)

    def test_image_to_image_rejects_client_supplied_image_urls(self):
        self.seed_reference(task_id=3)
        response = self.generate(
            key="2" * 64, scope=self.DELIVERY_SCOPE,
            extra={
                "recipient_key": self.DELIVERY_CHAT,
                "account_id": "a" * 64,
                "reference_task_id": 3,
                "image_urls": ["https://evil.example/x.png"],
            })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["data"]["error_code"],
                         "invalid_request")

    def test_image_to_image_com_reference_is_rewritten_to_ai(self):
        self.seed_reference(
            task_id=3,
            result_url="https://api.aicodewith.com/v1/files/ref.png?sig=1")
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            response = self.generate(
                key="3" * 64, scope=self.DELIVERY_SCOPE,
                extra={
                    "recipient_key": self.DELIVERY_CHAT,
                    "account_id": "a" * 64,
                    "reference_task_id": 3,
                })
        self.assertEqual(response.status_code, 200)
        body = json.loads(upstream.create_calls[0][0].data.decode("utf-8"))
        self.assertEqual(body["image_urls"], [
            "https://api.aicodewith.ai/v1/files/ref.png?sig=1"])

    def test_status_rewrites_the_official_com_host_to_ai(self):
        upstream = FakeUpstream(polls=[FakeResponse({
            "id": "task_1",
            "status": "completed",
            "result_data": [{
                "url": "https://api.aicodewith.com/v1/files/cat.png?sig=abc",
            }],
        })])
        with patch("services.image_generation._open_upstream", upstream.open):
            task_id = self.generate().get_json()["data"]["task_id"]
            response = self.get(f"/api/integration/image/tasks/{task_id}")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "completed")
        self.assertEqual(
            data["result_url"],
            "https://api.aicodewith.ai/v1/files/cat.png?sig=abc",
        )
        self.assertEqual(len(upstream.create_calls), 1)
        self.assertEqual(len(upstream.poll_calls), 1)
        poll_request, _timeout = upstream.poll_calls[0]
        self.assertEqual(poll_request.get_method(), "GET")
        self.assertEqual(
            poll_request.full_url,
            "https://api.aicodewith.ai/v1/tasks/task_1",
        )
        headers = {key.lower(): value for key, value in poll_request.header_items()}
        self.assertEqual(headers["authorization"],
                         f"Bearer {Config.AICODEWITH_API_KEY}")
        # The signed result URL is never fetched by the backend.
        self.assertEqual(len(upstream.calls), 2)

        # A completed task is served from the database without another paid poll.
        with patch("services.image_generation._open_upstream", upstream.open):
            again = self.get(f"/api/integration/image/tasks/{task_id}")
        self.assertEqual(again.get_json()["data"]["result_url"], data["result_url"])
        self.assertEqual(len(upstream.poll_calls), 1)

    def test_result_url_allowlist_rejects_unsafe_shapes(self):
        valid = [
            ("https://api.aicodewith.ai/v1/files/cat.png",
             "https://api.aicodewith.ai/v1/files/cat.png"),
            ("https://api.aicodewith.com/v1/files/cat.png?sig=1",
             "https://api.aicodewith.ai/v1/files/cat.png?sig=1"),
            ("https://api.aicodewith.ai:443/v1/files/cat.png",
             "https://api.aicodewith.ai/v1/files/cat.png"),
        ]
        for raw, expected in valid:
            self.assertEqual(validate_result_url(raw), expected)
        for raw in [
            "",
            "http://api.aicodewith.ai/v1/files/cat.png",
            "https://user:pass@api.aicodewith.ai/v1/files/cat.png",
            "https://api.aicodewith.ai:444/v1/files/cat.png",
            "https://api.aicodewith.ai.evil.example/cat.png",
            "https://evil.example/cat.png",
            "https://api.aicodewith.ai@evil.example/cat.png",
            "https://api.aicodewith.ai",
            "ftp://api.aicodewith.ai/v1/files/cat.png",
            "//api.aicodewith.ai/v1/files/cat.png",
        ]:
            with self.assertRaises(ValueError, msg=raw):
                validate_result_url(raw)

    def test_invalid_result_url_fails_the_task_without_leaking_it(self):
        upstream = FakeUpstream(polls=[FakeResponse({
            "id": "task_1",
            "status": "completed",
            "result_data": [{"url": "https://evil.example/cat.png"}],
        })])
        with patch("services.image_generation._open_upstream", upstream.open):
            task_id = self.generate().get_json()["data"]["task_id"]
            response = self.get(f"/api/integration/image/tasks/{task_id}")
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error_code"], "invalid_result_url")
        self.assertNotIn("result_url", data)
        self.assertNotIn("evil.example", json.dumps(data))

    def test_bounded_polling_stops_at_the_configured_limit(self):
        Config.AICODEWITH_MAX_POLLS = 2
        upstream = FakeUpstream(polls=[
            FakeResponse({"id": "task_1", "status": "processing"}),
            FakeResponse({"id": "task_1", "status": "processing"}),
        ])
        with patch("services.image_generation._open_upstream", upstream.open):
            task_id = self.generate().get_json()["data"]["task_id"]
            first = self.get(f"/api/integration/image/tasks/{task_id}").get_json()["data"]
            second = self.get(f"/api/integration/image/tasks/{task_id}").get_json()["data"]
        self.assertEqual(first["status"], "processing")
        self.assertEqual(second["status"], "failed")
        self.assertEqual(second["error_code"], "poll_limit")
        self.assertEqual(len(upstream.poll_calls), 2)

    def test_deadline_marks_timeout_without_another_upstream_call(self):
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            task_id = self.generate().get_json()["data"]["task_id"]
            task = db.session.get(IntegrationImageTask, task_id)
            task.deadline_at = datetime.now() - timedelta(seconds=1)
            db.session.commit()
            response = self.get(f"/api/integration/image/tasks/{task_id}")
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error_code"], "timeout")
        self.assertEqual(len(upstream.poll_calls), 0)

    def test_restart_safe_status_resumes_from_an_existing_row(self):
        task = IntegrationImageTask(
            client_name="wechat-install-a",
            idempotency_key="c" * 64,
            chat_scope=self.CHAT_SCOPE,
            status="processing",
            upstream_task_id="task_restart",
            deadline_at=datetime.now() + timedelta(seconds=60),
        )
        db.session.add(task)
        db.session.commit()
        task_id = task.id
        db.session.remove()
        upstream = FakeUpstream(polls=[FakeResponse({
            "id": "task_restart",
            "status": "completed",
            "result_data": [{"url": "https://api.aicodewith.ai/v1/files/ok.png"}],
        })])
        with patch("services.image_generation._open_upstream", upstream.open):
            response = self.get(f"/api/integration/image/tasks/{task_id}")
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "completed")
        self.assertEqual(data["result_url"], "https://api.aicodewith.ai/v1/files/ok.png")

    def test_restored_exhausted_poll_budget_fails_closed(self):
        Config.AICODEWITH_MAX_POLLS = 2
        task = IntegrationImageTask(
            client_name="wechat-install-a",
            idempotency_key="d" * 64,
            chat_scope=self.CHAT_SCOPE,
            status="processing",
            upstream_task_id="task_exhausted",
            poll_count=2,
            deadline_at=datetime.now() + timedelta(seconds=60),
        )
        db.session.add(task)
        db.session.commit()
        task_id = task.id
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            response = self.get(f"/api/integration/image/tasks/{task_id}")
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error_code"], "poll_limit")
        self.assertEqual(len(upstream.poll_calls), 0)

    def test_create_timeout_is_uncertain_and_a_retry_does_not_create_again(self):
        upstream = FakeUpstream(create=urllib.error.URLError(
            TimeoutError("upstream timed out")))
        with patch("services.image_generation._open_upstream", upstream.open):
            first = self.generate(key="d" * 64).get_json()["data"]
            second = self.generate(key="d" * 64).get_json()["data"]
        self.assertEqual(first["status"], "uncertain")
        self.assertEqual(first["error_code"], "upstream_timeout")
        self.assertEqual(second["task_id"], first["task_id"])
        self.assertEqual(second["status"], "uncertain")
        self.assertEqual(len(upstream.create_calls), 1)

    def test_missing_backend_key_fails_closed_without_upstream(self):
        Config.AICODEWITH_API_KEY = ""
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            response = self.generate()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["data"]["error_code"],
                         "image_not_configured")
        self.assertEqual(len(upstream.calls), 0)

    def test_invalid_prompt_and_unknown_fields_are_rejected(self):
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            empty = self.post("/api/integration/image/generate", {
                "prompt": "   ", "idempotency_key": "e" * 64,
                "chat_scope": self.CHAT_SCOPE,
            })
            unknown = self.post("/api/integration/image/generate", {
                "prompt": "猫", "idempotency_key": "e" * 64,
                "chat_scope": self.CHAT_SCOPE, "model": "other",
            })
            long_prompt = self.post("/api/integration/image/generate", {
                "prompt": "猫" * (Config.AICODEWITH_MAX_PROMPT_CHARS + 1),
                "idempotency_key": "e" * 64,
                "chat_scope": self.CHAT_SCOPE,
            })
            missing_scope = self.post("/api/integration/image/generate", {
                "prompt": "猫", "idempotency_key": "e" * 64,
            })
            bad_scope = self.post("/api/integration/image/generate", {
                "prompt": "猫", "idempotency_key": "e" * 64,
                "chat_scope": "not-a-scope",
            })
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(long_prompt.status_code, 400)
        self.assertEqual(missing_scope.status_code, 400)
        self.assertEqual(bad_scope.status_code, 400)
        self.assertEqual(len(upstream.calls), 0)

    def test_another_client_or_chat_scope_cannot_read_the_task(self):
        upstream = FakeUpstream()
        with patch("services.image_generation._open_upstream", upstream.open):
            task_id = self.generate(token=self.TOKEN_A).get_json()["data"]["task_id"]
        self.write_credentials([
            self._client_entry("wechat-install-a", self.TOKEN_A, ["image"]),
            self._client_entry("wechat-install-b", self.TOKEN_B, ["image"]),
        ])
        other_client = self.get(
            f"/api/integration/image/tasks/{task_id}", token=self.TOKEN_B)
        self.assertEqual(other_client.status_code, 404)
        self.assertEqual(
            other_client.get_json()["data"]["error_code"], "not_found")
        other_chat = self.get(
            f"/api/integration/image/tasks/{task_id}",
            token=self.TOKEN_A, scope=self.OTHER_SCOPE)
        self.assertEqual(other_chat.status_code, 404)
        self.assertEqual(other_chat.get_json()["data"]["error_code"], "not_found")

    def test_redirects_are_never_followed(self):
        handler = _NoRedirectHandler()
        self.assertIsNone(handler.redirect_request(
            None, None, 302, "Found", {}, "https://evil.example/steal"))


if __name__ == "__main__":
    unittest.main()
