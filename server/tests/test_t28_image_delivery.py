"""T28 私有生图完成后的自动官方链接投递。

只使用临时 WeChatAgent 工作区、假 token、假 reader/native HTTP 和内存 SQLite；
不读取真实配置/令牌，不启动后台线程，不向微信发送消息，不调用模型或付费接口。

Run from the server directory:
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_t28_image_delivery -v
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import uuid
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
from PIL import Image
from models import IntegrationImageTask, User  # noqa: E402
from services.auth_service import AuthService  # noqa: E402
from services.image_delivery import ImageDeliveryService  # noqa: E402
from services.image_task_worker import (  # noqa: E402
    ImageTaskWorker,
    start_worker,
    stop_worker,
)
from services.integration_auth import IntegrationAuthService  # noqa: E402


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class FakeResponse:
    def __init__(self, payload=None, status: int = 200, raw: bytes | None = None):
        self.status = status
        self._body = (raw if raw is not None
                      else json.dumps(payload).encode("utf-8")
                      if payload is not None else b"")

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


class FakeHttp:
    """Routes AICodeWith, reader and native-hook requests to synthetic data."""

    IMAGE_PNG = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAQAAAADCAIAAAA7ljmRAAAAE0lEQVR4nGMUqbjDAANM"
        "cBY6BwAz3AFu7WjpWAAAAABJRU5ErkJggg==")

    def __init__(self, *, native_send=None, health=None, sessions=None,
                 reader_status=None, receipt=True, image_send=None,
                 image_download=None, image_receipt=True, receipt_md5=None):
        self.calls = []
        self.native_send = native_send
        self.receipt = receipt
        self.native_sent = False
        self.native_text = ""
        self.image_send = image_send
        self.image_download = image_download
        self.image_receipt = image_receipt
        self.receipt_md5 = receipt_md5
        self.image_sent = False
        self.image_path = ""
        self.image_md5 = ""
        self.image_size = 0
        self.health = health if health is not None else {
            "integration": "WeChatAgent-1",
            "backend": "wechat-hook",
            "version": "4.2.0.12",
            "nativeTextSend": True,
            "databaseAccounts": ["wxid_self"],
            "startupState": "ready",
        }
        self.sessions = sessions if sessions is not None else [
            {
                "username": "wxid_self",
                "displayName": "自己",
                "conversationId": 111111111,
            },
            {
                "username": "wxid_friend",
                "displayName": "好友",
                "conversationId": 123456789,
            },
        ]
        self.reader_status = reader_status if reader_status is not None else {
            "backend": "weflow-cli-nt",
            "ownWxid": "wxid_self",
            "accountDirectory": "wxid_self",
        }

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        url = request.full_url
        if url.startswith("https://api.aicodewith.ai/v1/tasks/"):
            return FakeResponse({
                "id": "task_1",
                "status": "completed",
                "result_data": [{
                    "url": "https://api.aicodewith.ai/v1/files/cat.png?sig=1",
                }],
            })
        if url.startswith("https://api.aicodewith.ai/v1/files/"):
            if callable(self.image_download):
                return self.image_download()
            if self.image_download is not None:
                return self.image_download
            return FakeResponse(raw=self.IMAGE_PNG)
        if url == "http://127.0.0.1:5031/api/v1/reader/status":
            if callable(self.reader_status):
                return self.reader_status()
            return FakeResponse(self.reader_status)
        if url == "http://127.0.0.1:5031/api/v1/sessions?limit=500":
            return FakeResponse({"sessions": self.sessions})
        if url.startswith("http://127.0.0.1:5031/api/v1/messages?"):
            rows = [{
                "localId": 1,
                "isSend": True,
                "localType": 1,
                "createTime": int(datetime.now().timestamp()) - 3600,
                "fullText": "旧消息",
                "serverId": "1",
            }]
            if self.receipt and self.native_sent:
                rows.append({
                    "localId": 2,
                    "isSend": True,
                    "localType": 1,
                    "createTime": int(datetime.now().timestamp()),
                    "fullText": self.native_text,
                    "serverId": "2",
                })
            if self.image_receipt and self.image_sent:
                rows.append({
                    "localId": 3,
                    "isSend": True,
                    "localType": 3,
                    "createTime": int(datetime.now().timestamp()),
                    "fullText": (
                        f'<msg><img md5="{self.receipt_md5 or self.image_md5}" '
                        f'length="{self.image_size}" /></msg>'),
                    "serverId": "3",
                })
            return FakeResponse({"messages": rows})
        if url == "http://127.0.0.1:30001/WeChatAgent/health":
            if callable(self.health):
                return self.health()
            return FakeResponse(self.health)
        if url == "http://127.0.0.1:30001/SendTextMsg":
            body = json.loads(request.data.decode("utf-8"))
            self.native_text = str(body.get("msg") or "")
            if callable(self.native_send):
                result = self.native_send()
            else:
                result = FakeResponse(
                    self.native_send if self.native_send is not None
                    else {"ret": 0, "retmsg": "accepted"})
            if isinstance(result, FakeResponse) and getattr(result, "status", 0) == 200:
                self.native_sent = True
            return result
        if url == "http://127.0.0.1:30001/SendImgMsg":
            body = json.loads(request.data.decode("utf-8"))
            self.image_path = str(body.get("path") or "")
            try:
                raw = Path(self.image_path).read_bytes()
            except OSError:
                raw = b""
            self.image_md5 = hashlib.md5(raw).hexdigest()
            self.image_size = len(raw)
            if callable(self.image_send):
                result = self.image_send()
            else:
                result = FakeResponse(
                    self.image_send if self.image_send is not None
                    else {"ret": 0, "retmsg": "accepted"})
            if isinstance(result, FakeResponse) and getattr(result, "status", 0) == 200:
                payload = json.loads(result._body.decode("utf-8"))
                self.image_sent = payload.get("ret") in (0, "0")
            return result
        raise AssertionError(f"unexpected HTTP request: {url}")

    def send_calls(self):
        return [call for call in self.calls
                if call[0].full_url == "http://127.0.0.1:30001/SendTextMsg"]

    def image_calls(self):
        return [call for call in self.calls
                if call[0].full_url == "http://127.0.0.1:30001/SendImgMsg"]


class ImageAutoDeliveryTests(unittest.TestCase):
    TOKEN = "t28-token-a-0123456789abcdef"
    CHAT_ID = "123456789"
    CHAT_KEY = f"wechat:private:{CHAT_ID}"
    CHAT_SCOPE = sha256_text(CHAT_KEY)
    NATIVE_TOKEN = "a" * 64
    READER_TOKEN = "b" * 64
    RESULT_URL = "https://api.aicodewith.ai/v1/files/cat.png?sig=1"

    def setUp(self) -> None:
        runtime_root = SERVER_DIR / "tests" / ".runtime"
        runtime_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=runtime_root)
        self.tmp_path = Path(self.tmp.name)
        self.root = self.tmp_path / "workspace"
        (self.root / "config").mkdir(parents=True)
        (self.root / "state" / "hook").mkdir(parents=True)
        (self.root / "state" / "weflow").mkdir(parents=True)
        self.write_config()
        # Live-shaped identity fixture: the DSH account directory is
        # state/accounts/<sha256(full reader account directory path)>; the native
        # hook's databaseAccounts field is only the basename (wxid_self).
        self.reader_dir = self.root / "wechat-account" / "wxid_self"
        (self.reader_dir / "db_storage").mkdir(parents=True)
        real_reader_dir = Path(os.path.realpath(self.reader_dir))
        if os.name == "nt":
            real_reader_dir = Path(str(real_reader_dir).lower())
        self.ACCOUNT = sha256_text(str(real_reader_dir))
        (self.root / "state" / "accounts" / self.ACCOUNT).mkdir(parents=True)
        (self.root / "state" / "weflow" / "WeFlow-config.json").write_text(
            json.dumps({
                "dbPath": str(self.reader_dir),
                "myWxid": "wxid_self",
                "decryptKey": "userdpapi:not-a-real-key",
            }), encoding="utf-8")
        (self.root / "state" / "weflow" / "active-account.json").write_text(
            json.dumps({"id": self.ACCOUNT, "legacyId": ""}),
            encoding="utf-8")
        (self.root / "state" / "hook" / "native-token.txt").write_text(
            self.NATIVE_TOKEN, encoding="utf-8")
        (self.root / "state" / "wechat-io-config.json").write_text(json.dumps({
            "reader_base_url": "http://127.0.0.1:5031",
            "reader_token": self.READER_TOKEN,
            "self_wxid": "",
            "onebot_ws_url": "ws://127.0.0.1:11229/ws",
        }), encoding="utf-8")
        self.credentials = self.tmp_path / "credentials.json"
        self._old_config = {
            name: getattr(Config, name) for name in (
                "INTEGRATION_ENABLED", "INTEGRATION_CREDENTIALS_FILE",
                "WECHATAGENT_ROOT", "WECHATAGENT_DSH_PATCH",
                "IMAGE_AUTO_DELIVERY_ENABLED",
                "IMAGE_AUTO_IMAGE_ENABLED",
                "IMAGE_DELIVERY_TIMEOUT_SECONDS",
                "IMAGE_DELIVERY_RECEIPT_TIMEOUT_SECONDS",
                "IMAGE_DELIVERY_RECEIPT_POLL_SECONDS",
                "IMAGE_DELIVERY_MAX_RESPONSE_BYTES",
                "IMAGE_DOWNLOAD_TIMEOUT_SECONDS",
                "IMAGE_DOWNLOAD_MAX_BYTES",
                "IMAGE_PNG_MAX_BYTES",
                "IMAGE_MAX_PIXELS",
                "IMAGE_OUTGOING_KEEP",
                "IMAGE_OUTGOING_MAX_AGE_SECONDS",
                "IMAGE_TASK_WORKER_ENABLED", "IMAGE_TASK_POLL_SECONDS",
                "IMAGE_TASK_BATCH", "AICODEWITH_MAX_URL_CHARS",
            )
        }
        Config.INTEGRATION_ENABLED = True
        Config.INTEGRATION_CREDENTIALS_FILE = str(self.credentials)
        Config.WECHATAGENT_ROOT = str(self.root)
        Config.WECHATAGENT_DSH_PATCH = ""
        Config.IMAGE_AUTO_DELIVERY_ENABLED = True
        Config.IMAGE_AUTO_IMAGE_ENABLED = True
        Config.IMAGE_DELIVERY_TIMEOUT_SECONDS = 2.0
        Config.IMAGE_DELIVERY_RECEIPT_TIMEOUT_SECONDS = 0.3
        Config.IMAGE_DELIVERY_RECEIPT_POLL_SECONDS = 0.05
        Config.IMAGE_DELIVERY_MAX_RESPONSE_BYTES = 65536
        Config.IMAGE_DOWNLOAD_TIMEOUT_SECONDS = 2.0
        Config.IMAGE_DOWNLOAD_MAX_BYTES = 65536
        Config.IMAGE_PNG_MAX_BYTES = 65536
        Config.IMAGE_MAX_PIXELS = 1000000
        Config.IMAGE_OUTGOING_KEEP = 32
        Config.IMAGE_OUTGOING_MAX_AGE_SECONDS = 3600
        Config.IMAGE_TASK_WORKER_ENABLED = True
        Config.IMAGE_TASK_POLL_SECONDS = 3.0
        Config.IMAGE_TASK_BATCH = 4
        Config.AICODEWITH_MAX_URL_CHARS = 2000
        self._reset_auth_cache()
        self.write_credentials(["image"])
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
        db.session.add(self.user)
        db.session.commit()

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

    def write_config(self, **overrides) -> None:
        config = {
            "runtime": {"sender": "wechat-hook"},
            "hook": {
                "baseUrl": "http://127.0.0.1:30001",
                "expectedVersion": "4.2.0.12",
            },
            "wechat": {
                "whitelist": {"private": [self.CHAT_ID]},
                "workModes": {self.CHAT_KEY: "social"},
            },
        }
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key].update(value)
            else:
                config[key] = value
        (self.root / "config" / "wechatagent.json").write_text(
            json.dumps(config), encoding="utf-8")

    def write_credentials(self, permissions: list[str]) -> None:
        self.credentials.write_text(json.dumps({"clients": [{
            "name": "wechat-install-a",
            "token_sha256": sha256_text(self.TOKEN),
            "username": "hermes",
            "kb_ids": [1],
            "permissions": permissions,
        }]}), encoding="utf-8")
        self._reset_auth_cache()

    def write_patch(self, allowed: list[str]) -> Path:
        path = self.tmp_path / "cordis.patch.yml"
        config = json.dumps({
            "projectRoot": str(self.root),
            "allowedPrivateChats": allowed,
        })
        path.write_text(
            "# >>> wechat-kb-local-bridge (managed by EnterpriseQABase; do not edit)\n"
            "- insert:\n"
            "    - id: wechat-kb-local-bridge\n"
            '      name: "file:///plugin.mjs"\n'
            f"      config: {config}\n"
            "# <<< wechat-kb-local-bridge\n",
            encoding="utf-8",
        )
        return path

    def write_active_account(self, account_id: str) -> None:
        (self.root / "state" / "weflow" / "active-account.json").write_text(
            json.dumps({"id": account_id, "legacyId": ""}), encoding="utf-8")

    def make_task(self, **overrides) -> IntegrationImageTask:
        now = datetime.now()
        values = {
            "client_name": "wechat-install-a",
            "idempotency_key": sha256_text(f"key-{uuid.uuid4().hex}"),
            "chat_scope": self.CHAT_SCOPE,
            "recipient_key": self.CHAT_KEY,
            "account_id": self.ACCOUNT,
            "status": IntegrationImageTask.STATUS_COMPLETED,
            "upstream_task_id": "task_1",
            "result_url": self.RESULT_URL,
            "delivery_state": "pending",
            "delivery_id": "",
            "delivery_error": "",
            "image_state": "disabled",
            "image_error": "",
            "poll_count": 1,
            "deadline_at": now + timedelta(seconds=60),
            "next_poll_at": now,
        }
        values.update(overrides)
        task = IntegrationImageTask(**values)
        db.session.add(task)
        db.session.commit()
        return task

    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.TOKEN}"}

    def test_completed_private_task_delivers_official_link_once(self):
        http = FakeHttp()
        task = self.make_task()
        with patch("services.image_delivery._open_upstream", http.open):
            first = ImageDeliveryService.deliver(task)
            second = ImageDeliveryService.deliver(task)
        self.assertEqual(first["delivery_state"], "confirmed")
        self.assertEqual(second["delivery_state"], "confirmed")
        self.assertTrue(task.delivery_id.startswith("img-"))
        self.assertEqual(task.account_id, self.ACCOUNT)
        self.assertRegex(self.ACCOUNT, r"^[a-f0-9]{64}$")
        self.assertEqual(len(http.send_calls()), 1)
        request, _timeout = http.send_calls()[0]
        headers = {key.lower(): value for key, value in request.header_items()}
        self.assertEqual(headers["authorization"], f"Bearer {self.NATIVE_TOKEN}")
        self.assertEqual(headers["x-wechatagent-account"], "wxid_self")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["wxidorgid"], "wxid_friend")
        self.assertIn("生图完成：https://api.aicodewith.ai/v1/files/cat.png?sig=1",
                      body["msg"])
        self.assertIn("本机生图任务", body["msg"])
        self.assertNotIn("prompt", body)
        self.assertNotIn("123456789", body["msg"])

    def test_native_image_is_preferred_and_confirmed_by_type3_md5(self):
        http = FakeHttp()
        task = self.make_task(image_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver_image(task)
            link = ImageDeliveryService.deliver(task)
        self.assertEqual(view["image_state"], "confirmed")
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertTrue(view["result_url"])
        self.assertEqual(link["image_state"], "confirmed")
        self.assertEqual(http.image_calls().__len__(), 1)
        self.assertEqual(http.send_calls(), [])
        request, _timeout = http.image_calls()[0]
        headers = {key.lower(): value for key, value in request.header_items()}
        self.assertEqual(headers["authorization"], f"Bearer {self.NATIVE_TOKEN}")
        self.assertEqual(headers["x-wechatagent-account"], "wxid_self")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(set(body), {"wxidorgid", "path"})
        self.assertEqual(body["wxidorgid"], "wxid_friend")
        path = Path(body["path"])
        self.assertTrue(path.is_absolute())
        self.assertEqual(
            path.parent.resolve(),
            (self.root / "state" / "hook" / "outgoing-images").resolve())
        self.assertTrue(path.name.startswith("eqa-"))
        self.assertTrue(path.name.endswith(".png"))
        self.assertTrue(path.is_file())
        raw = path.read_bytes()
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(hashlib.md5(raw).hexdigest(), task.image_md5)
        self.assertEqual(len(raw), task.image_size)
        self.assertNotIn("prompt", body)

    def test_definitive_download_failure_falls_back_to_link(self):
        http = FakeHttp(image_download=FakeResponse({"error": "x"}, status=404))
        task = self.make_task(image_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            image = ImageDeliveryService.deliver_image(task)
            link = ImageDeliveryService.deliver(task)
        self.assertEqual(image["image_state"], "failed")
        self.assertEqual(image["image_error"], "image_http_404")
        self.assertEqual(link["delivery_state"], "confirmed")
        self.assertEqual(link["image_state"], "failed")
        self.assertEqual(http.image_calls(), [])
        self.assertEqual(len(http.send_calls()), 1)

    def test_definitive_image_send_rejection_falls_back_to_link(self):
        http = FakeHttp(image_send=lambda: FakeResponse({"ret": 1}))
        task = self.make_task(image_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            image = ImageDeliveryService.deliver_image(task)
            link = ImageDeliveryService.deliver(task)
        self.assertEqual(image["image_state"], "failed")
        self.assertEqual(image["image_error"], "image_native_rejected")
        self.assertEqual(link["delivery_state"], "confirmed")
        self.assertEqual(len(http.image_calls()), 1)
        self.assertEqual(len(http.send_calls()), 1)

    def test_ambiguous_image_send_only_receipts_and_never_links(self):
        def timeout():
            raise urllib.error.URLError(TimeoutError("timed out"))
        http = FakeHttp(image_send=timeout)
        task = self.make_task(image_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            image = ImageDeliveryService.deliver_image(task)
            link = ImageDeliveryService.deliver(task)
            again = ImageDeliveryService.deliver_image(task)
        self.assertEqual(image["image_state"], "unconfirmed")
        self.assertEqual(image["image_error"], "delivery_result_unknown")
        self.assertEqual(image["delivery_state"], "skipped")
        self.assertEqual(link["delivery_state"], "skipped")
        self.assertEqual(again["image_state"], "unconfirmed")
        self.assertEqual(len(http.image_calls()), 1)
        self.assertEqual(http.send_calls(), [])

    def test_image_receipt_missing_or_wrong_type3_is_unconfirmed(self):
        for http in (
            FakeHttp(image_receipt=False),
            FakeHttp(receipt_md5="0" * 32),
        ):
            task = self.make_task(image_state="pending")
            with patch("services.image_delivery._open_upstream", http.open):
                image = ImageDeliveryService.deliver_image(task)
                link = ImageDeliveryService.deliver(task)
            self.assertEqual(image["image_state"], "unconfirmed")
            self.assertEqual(image["delivery_state"], "skipped")
            self.assertEqual(link["delivery_state"], "skipped")
            self.assertEqual(len(http.image_calls()), 1)
            self.assertEqual(http.send_calls(), [])

    def test_restart_image_sending_only_checks_type3_without_resend(self):
        with Image.open(io.BytesIO(FakeHttp.IMAGE_PNG)) as image:
            image.load()
            output = io.BytesIO()
            image.save(output, format="PNG")
            png = output.getvalue()
        http = FakeHttp()
        http.image_sent = True
        http.image_md5 = hashlib.md5(png).hexdigest()
        http.image_size = len(png)
        task = self.make_task(
            image_state="sending",
            image_md5=http.image_md5,
            image_size=http.image_size,
            image_attempted_at=datetime.now() - timedelta(seconds=1),
        )
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver_image(task)
        self.assertEqual(view["image_state"], "confirmed")
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(http.image_calls(), [])
        self.assertEqual(http.send_calls(), [])

    def test_non_png_or_oversized_download_falls_back_to_link(self):
        for http, limit in (
            (FakeHttp(image_download=FakeResponse(raw=b"not a png")), 65536),
            (FakeHttp(image_download=FakeResponse(raw=b"x" * 1024)), 100),
        ):
            Config.IMAGE_DOWNLOAD_MAX_BYTES = limit
            task = self.make_task(image_state="pending")
            with patch("services.image_delivery._open_upstream", http.open):
                image = ImageDeliveryService.deliver_image(task)
                link = ImageDeliveryService.deliver(task)
            self.assertEqual(image["image_state"], "failed")
            self.assertIn(image["image_error"], (
                "image_invalid", "image_download_too_large"))
            self.assertEqual(link["delivery_state"], "confirmed")
            self.assertEqual(http.image_calls(), [])
            self.assertEqual(len(http.send_calls()), 1)

    def test_ambiguous_image_500_confirms_only_by_type3_receipt(self):
        http = FakeHttp()

        def ambiguous():
            http.image_sent = True
            raise urllib.error.HTTPError(
                "http://127.0.0.1:30001/SendImgMsg", 500, "err", {}, None)

        http.image_send = ambiguous
        task = self.make_task(image_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver_image(task)
            link = ImageDeliveryService.deliver(task)
        self.assertEqual(view["image_state"], "confirmed")
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(link["delivery_state"], "skipped")
        self.assertEqual(len(http.image_calls()), 1)
        self.assertEqual(http.send_calls(), [])

    def test_worker_settles_confirmed_image_without_sending_link(self):
        http = FakeHttp()
        task = self.make_task(image_state="confirmed", delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            worker = ImageTaskWorker(self.app, interval=1)
            worker.run_once()
        db.session.expire_all()
        task = db.session.get(IntegrationImageTask, task.id)
        self.assertEqual(task.image_state, "confirmed")
        self.assertEqual(task.delivery_state, "skipped")
        self.assertEqual(task.delivery_error, "")
        self.assertEqual(http.image_calls(), [])
        self.assertEqual(http.send_calls(), [])

    def test_disabling_image_after_submit_still_receipt_only(self):
        with Image.open(io.BytesIO(FakeHttp.IMAGE_PNG)) as image:
            image.load()
            output = io.BytesIO()
            image.save(output, format="PNG")
            png = output.getvalue()
        http = FakeHttp()
        http.image_sent = True
        http.image_md5 = hashlib.md5(png).hexdigest()
        http.image_size = len(png)
        task = self.make_task(
            image_state="sending",
            image_md5=http.image_md5,
            image_size=http.image_size,
            image_attempted_at=datetime.now() - timedelta(seconds=1),
        )
        Config.IMAGE_AUTO_IMAGE_ENABLED = False
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver_image(task)
            link = ImageDeliveryService.deliver(task)
        self.assertEqual(view["image_state"], "confirmed")
        self.assertEqual(link["delivery_state"], "skipped")
        self.assertEqual(http.image_calls(), [])
        self.assertEqual(http.send_calls(), [])

    def test_restart_image_preparing_retries_only_before_submit(self):
        http = FakeHttp()
        task = self.make_task(image_state="preparing")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver_image(task)
        self.assertEqual(view["image_state"], "confirmed")
        self.assertEqual(len(http.image_calls()), 1)
        self.assertEqual(http.send_calls(), [])

    def test_disabled_image_feature_uses_the_existing_link_path(self):
        Config.IMAGE_AUTO_IMAGE_ENABLED = False
        http = FakeHttp()
        task = self.make_task(image_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            image = ImageDeliveryService.deliver_image(task)
            link = ImageDeliveryService.deliver(task)
        self.assertEqual(image["image_state"], "disabled")
        self.assertEqual(image["image_error"], "image_disabled")
        self.assertEqual(link["delivery_state"], "confirmed")
        self.assertEqual(http.image_calls(), [])
        self.assertEqual(len(http.send_calls()), 1)

    def test_worker_prefers_image_then_links_on_definitive_failure(self):
        http = FakeHttp(image_download=FakeResponse({"error": "x"}, status=404))
        task = self.make_task(image_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            worker = ImageTaskWorker(self.app, interval=1)
            worker.run_once()
        db.session.expire_all()
        task = db.session.get(IntegrationImageTask, task.id)
        self.assertEqual(task.image_state, "failed")
        self.assertEqual(task.delivery_state, "confirmed")
        self.assertEqual(http.image_calls(), [])
        self.assertEqual(len(http.send_calls()), 1)

    def test_image_account_switch_and_group_are_skipped_without_send(self):
        self.write_active_account("f" * 64)
        http = FakeHttp()
        task = self.make_task(image_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver_image(task)
        self.assertEqual(view["image_state"], "skipped")
        self.assertEqual(view["image_error"], "account_changed")
        self.assertEqual(http.image_calls(), [])
        self.assertEqual(http.send_calls(), [])

        group_key = "wechat:group:1489822319"
        group = self.make_task(
            image_state="pending",
            recipient_key=group_key,
            chat_scope=sha256_text(group_key),
        )
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver_image(group)
        self.assertEqual(view["image_state"], "skipped")
        self.assertEqual(view["image_error"], "not_private")
        self.assertEqual(http.image_calls(), [])
        self.assertEqual(http.send_calls(), [])

    def test_revoked_whitelist_or_work_mode_or_account_skips_without_sending(self):
        cases = [
            ({"wechat": {"whitelist": {"private": []}}}, "whitelist_revoked"),
            ({"wechat": {"workModes": {self.CHAT_KEY: "assistant"}}},
             "work_mode_changed"),
        ]
        for overrides, reason in cases:
            self.write_config(**overrides)
            http = FakeHttp()
            task = self.make_task(status=IntegrationImageTask.STATUS_COMPLETED,
                                  delivery_state="pending")
            with patch("services.image_delivery._open_upstream", http.open):
                view = ImageDeliveryService.deliver(task)
            self.assertEqual(view["delivery_state"], "skipped", overrides)
            self.assertEqual(view["delivery_error"], reason, overrides)
            self.assertEqual(http.send_calls(), [])

        self.write_config()
        http = FakeHttp(health={
            "integration": "WeChatAgent-1",
            "backend": "wechat-hook",
            "version": "4.2.0.12",
            "nativeTextSend": True,
            "databaseAccounts": ["different-account"],
            "startupState": "ready",
        })
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(task)
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(view["delivery_error"], "account_changed")
        self.assertEqual(http.send_calls(), [])

    def test_group_target_is_never_sent(self):
        group_key = "wechat:group:1489822319"
        http = FakeHttp()
        task = self.make_task(
            recipient_key=group_key,
            chat_scope=sha256_text(group_key),
            delivery_state="pending",
        )
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(task)
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(view["delivery_error"], "not_private")
        self.assertEqual(http.send_calls(), [])

    def test_revoked_image_permission_skips_without_sending(self):
        self.write_credentials(["search"])
        http = FakeHttp()
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(task)
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(view["delivery_error"], "permission_revoked")
        self.assertEqual(http.send_calls(), [])

    def test_native_timeout_is_unconfirmed_and_never_retried(self):
        def timeout():
            raise urllib.error.URLError(TimeoutError("timed out"))
        http = FakeHttp(native_send=timeout)
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            first = ImageDeliveryService.deliver(task)
            second = ImageDeliveryService.deliver(task)
        self.assertEqual(first["delivery_state"], "unconfirmed")
        self.assertEqual(first["delivery_error"], "delivery_result_unknown")
        self.assertEqual(second["delivery_state"], "unconfirmed")
        self.assertEqual(len(http.send_calls()), 1)

    def test_accepted_without_database_receipt_is_unconfirmed(self):
        http = FakeHttp(receipt=False)
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            first = ImageDeliveryService.deliver(task)
            second = ImageDeliveryService.deliver(task)
        self.assertEqual(first["delivery_state"], "unconfirmed")
        self.assertEqual(first["delivery_error"], "delivery_result_unknown")
        self.assertEqual(second["delivery_state"], "unconfirmed")
        self.assertEqual(len(http.send_calls()), 1)

    def test_native_rejection_is_terminal_and_never_retried(self):
        http = FakeHttp(native_send=lambda: FakeResponse({"ret": 1}))
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            first = ImageDeliveryService.deliver(task)
            second = ImageDeliveryService.deliver(task)
        self.assertEqual(first["delivery_state"], "rejected")
        self.assertEqual(second["delivery_state"], "rejected")
        self.assertEqual(len(http.send_calls()), 1)

    def test_restart_sending_is_ambiguous_and_checking_is_safe_to_retry(self):
        http = FakeHttp()
        sending = self.make_task(delivery_state="sending",
                                 delivery_id="img-existing")
        ImageDeliveryService.recover_stale(sending)
        self.assertEqual(sending.delivery_state, "unconfirmed")
        self.assertEqual(http.send_calls(), [])

        checking = self.make_task(delivery_state="checking")
        ImageDeliveryService.recover_stale(checking)
        self.assertEqual(checking.delivery_state, "pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(checking)
        self.assertEqual(view["delivery_state"], "confirmed")
        self.assertEqual(len(http.send_calls()), 1)

    def test_plugin_allowlist_is_rechecked_when_configured(self):
        http = FakeHttp()
        Config.WECHATAGENT_DSH_PATCH = str(self.write_patch([self.CHAT_KEY]))
        first = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(first)
        self.assertEqual(view["delivery_state"], "confirmed")
        self.assertEqual(len(http.send_calls()), 1)

        Config.WECHATAGENT_DSH_PATCH = str(self.write_patch([]))
        second = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(second)
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(view["delivery_error"], "plugin_allowlist_revoked")
        self.assertEqual(len(http.send_calls()), 1)

    def test_manual_status_still_returns_the_url_after_skip(self):
        http = FakeHttp()
        task = self.make_task(delivery_state="pending")
        self.write_config(wechat={"whitelist": {"private": []}})
        with patch("services.image_delivery._open_upstream", http.open):
            ImageDeliveryService.deliver(task)
        response = self.client.get(
            f"/api/integration/image/tasks/{task.id}?chat_scope={self.CHAT_SCOPE}",
            headers=self.headers())
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "completed")
        self.assertEqual(data["result_url"], self.RESULT_URL)
        self.assertEqual(data["delivery_state"], "skipped")
        self.assertNotIn("recipient_key", data)
        self.assertNotIn("account_id", data)

    def test_worker_polls_completed_task_then_delivers_without_duplicates(self):
        http = FakeHttp()
        task = self.make_task(
            status=IntegrationImageTask.STATUS_QUEUED,
            result_url="",
            delivery_state="pending",
            poll_count=0,
            next_poll_at=datetime.now() - timedelta(seconds=1),
        )
        with patch("services.image_generation._open_upstream", http.open), \
                patch("services.image_delivery._open_upstream", http.open):
            worker = ImageTaskWorker(self.app, interval=1)
            worker.run_once()
            self.assertEqual(task.status, IntegrationImageTask.STATUS_COMPLETED)
            self.assertEqual(task.delivery_state, "confirmed")
            self.assertEqual(task.poll_count, 1)
            self.assertEqual(len(http.send_calls()), 1)
            worker.run_once()
        self.assertEqual(task.poll_count, 1)
        self.assertEqual(len(http.send_calls()), 1)

    def test_auto_delivery_disabled_skips_but_keeps_manual_url(self):
        Config.IMAGE_AUTO_DELIVERY_ENABLED = False
        http = FakeHttp()
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(task)
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(view["delivery_error"], "auto_delivery_disabled")
        self.assertEqual(http.send_calls(), [])
        self.assertEqual(view["result_url"], self.RESULT_URL)

    def test_missing_root_leaves_task_pending_for_manual_fallback(self):
        Config.WECHATAGENT_ROOT = ""
        http = FakeHttp()
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(task)
        self.assertEqual(view["delivery_state"], "pending")
        self.assertEqual(view["result_url"], self.RESULT_URL)
        self.assertEqual(http.send_calls(), [])

    def test_active_account_store_switch_is_rejected(self):
        self.write_active_account("f" * 64)
        http = FakeHttp()
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(task)
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(view["delivery_error"], "account_changed")
        self.assertEqual(http.send_calls(), [])

    def test_reader_account_directory_must_match_the_stored_hash(self):
        http = FakeHttp(reader_status={
            "backend": "weflow-cli-nt",
            "ownWxid": "wxid_self",
            "accountDirectory": "wxid_other",
        })
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(task)
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(view["delivery_error"], "account_changed")
        self.assertEqual(http.send_calls(), [])

    def test_hook_database_account_must_match_reader_basename(self):
        http = FakeHttp(health={
            "integration": "WeChatAgent-1",
            "backend": "wechat-hook",
            "version": "4.2.0.12",
            "nativeTextSend": True,
            "databaseAccounts": ["wxid_other"],
            "startupState": "ready",
        })
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            view = ImageDeliveryService.deliver(task)
        self.assertEqual(view["delivery_state"], "skipped")
        self.assertEqual(view["delivery_error"], "account_changed")
        self.assertEqual(http.send_calls(), [])

    def test_transient_hook_failure_stays_pending_for_retry(self):
        calls = {"health": 0}

        def health():
            calls["health"] += 1
            if calls["health"] == 1:
                raise urllib.error.URLError(TimeoutError("timed out"))
            return FakeResponse({
                "integration": "WeChatAgent-1",
                "backend": "wechat-hook",
                "version": "4.2.0.12",
                "nativeTextSend": True,
                "databaseAccounts": ["wxid_self"],
                "startupState": "ready",
            })

        http = FakeHttp(health=health)
        task = self.make_task(delivery_state="pending")
        with patch("services.image_delivery._open_upstream", http.open):
            first = ImageDeliveryService.deliver(task)
            second = ImageDeliveryService.deliver(task)
        self.assertEqual(first["delivery_state"], "pending")
        self.assertEqual(first["delivery_error"], "hook_unavailable")
        self.assertEqual(second["delivery_state"], "confirmed")
        self.assertEqual(len(http.send_calls()), 1)

    def test_worker_marks_legacy_task_without_recipient_as_skipped(self):
        task = self.make_task(
            recipient_key="", account_id="", delivery_state="pending")
        worker = ImageTaskWorker(self.app, interval=1)
        worker.run_once()
        self.assertEqual(task.delivery_state, "skipped")
        self.assertEqual(task.delivery_error, "missing_recipient")
        self.assertEqual(task.result_url, self.RESULT_URL)

    def test_worker_thread_starts_and_stops_without_tasks(self):
        Config.IMAGE_TASK_POLL_SECONDS = 1
        self.addCleanup(stop_worker, True)
        self.assertTrue(start_worker(self.app))
        stop_worker(wait=True)


if __name__ == "__main__":
    unittest.main()
