"""T26: bounded local chat/KB/preference intent routing for the private bridge.

No real Ollama/DeepSeek, MySQL or Chroma is touched.  The service tests replace
both provider boundaries and the lease; the endpoint tests reuse the T09 in-memory
SQLite fixtures only to exercise the normal integration credential scope.
"""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

if __package__:
    from . import test_t09_integration as fixtures
else:  # pragma: no cover - direct execution fallback
    import test_t09_integration as fixtures

from services import kb_intent


def _lease() -> SimpleNamespace:
    return SimpleNamespace(lease_id="lease-1", owner="integration:kb-intent")


class KbIntentServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        kb_intent.ResourceScheduler.reset()

    def test_local_loaded_returns_bounded_intent(self) -> None:
        model = MagicMock()
        model.invoke.return_value = SimpleNamespace(content='{"kind": "kb"}')
        with (
            patch.object(kb_intent, "_local_base_url", return_value="http://127.0.0.1:11434"),
            patch.object(kb_intent, "_local_model_loaded", return_value=True),
            patch.object(kb_intent, "ResourceScheduler") as scheduler,
            patch.object(kb_intent, "ChatOllama", return_value=model) as local,
        ):
            scheduler.status.return_value = {"busy": False}
            scheduler.acquire.return_value = _lease()
            result = kb_intent.classify("年假怎么规定？")
        self.assertEqual(result, {
            "status": "ok", "source": "local", "intent": {"kind": "kb"},
        })
        self.assertEqual(local.call_args.kwargs["model"], kb_intent.Config.LLM_MODEL)
        prompt = model.invoke.call_args.args[0][1][1]
        self.assertEqual(json.loads(prompt), {"当前消息": "年假怎么规定？"})

    def test_dedicated_lightweight_local_model_is_used_when_configured(self) -> None:
        model = MagicMock()
        model.invoke.return_value = SimpleNamespace(content='{"kind": "chat"}')
        with (
            patch.object(kb_intent, "LOCAL_MODEL", "qwen3:0.6b"),
            patch.object(kb_intent, "_local_base_url", return_value="http://127.0.0.1:11434"),
            patch.object(kb_intent, "_local_model_loaded", return_value=True) as loaded,
            patch.object(kb_intent, "ResourceScheduler") as scheduler,
            patch.object(kb_intent, "ChatOllama", return_value=model) as local,
        ):
            scheduler.status.return_value = {"busy": False}
            scheduler.acquire.return_value = _lease()
            result = kb_intent.classify("后续节奏")
        self.assertEqual(result["intent"], {"kind": "chat"})
        self.assertEqual(loaded.call_args.args[1], "qwen3:0.6b")
        self.assertEqual(local.call_args.kwargs["model"], "qwen3:0.6b")

    def test_local_timeout_does_not_fall_through_to_online(self) -> None:
        model = MagicMock()
        model.invoke.side_effect = TimeoutError("slow")
        with (
            patch.object(kb_intent, "_local_base_url", return_value="http://127.0.0.1:11434"),
            patch.object(kb_intent, "_local_model_loaded", return_value=True),
            patch.object(kb_intent, "ResourceScheduler") as scheduler,
            patch.object(kb_intent, "ChatOllama", return_value=model),
            patch.object(kb_intent, "_online_settings", return_value={"model": "deepseek-flash"}),
            patch.object(kb_intent, "_invoke_online") as online,
        ):
            scheduler.status.return_value = {"busy": False}
            scheduler.acquire.return_value = _lease()
            result = kb_intent.classify("年假怎么规定？")
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["source"], "local")
        online.assert_not_called()

    def test_local_invalid_is_reported_without_online_guess(self) -> None:
        model = MagicMock()
        model.invoke.return_value = SimpleNamespace(content='{"kind":"yes","extra":1}')
        with (
            patch.object(kb_intent, "_local_base_url", return_value="http://127.0.0.1:11434"),
            patch.object(kb_intent, "_local_model_loaded", return_value=True),
            patch.object(kb_intent, "ResourceScheduler") as scheduler,
            patch.object(kb_intent, "ChatOllama", return_value=model),
            patch.object(kb_intent, "_online_settings", return_value={"model": "deepseek-flash"}),
            patch.object(kb_intent, "_invoke_online") as online,
        ):
            scheduler.status.return_value = {"busy": False}
            scheduler.acquire.return_value = _lease()
            result = kb_intent.classify("年假怎么规定？")
        self.assertEqual(result["status"], "invalid")
        online.assert_not_called()

    def test_broken_provider_config_is_unavailable_not_an_exception(self) -> None:
        with (
            patch.object(kb_intent, "_local_base_url", side_effect=ValueError("no secret")),
            patch.object(kb_intent, "_online_settings", side_effect=ValueError("no secret")),
        ):
            result = kb_intent.classify("年假怎么规定？")
        self.assertEqual(result["status"], "unavailable")

    def test_not_loaded_and_online_disabled_is_unavailable(self) -> None:
        with (
            patch.object(kb_intent, "_local_base_url", return_value="http://127.0.0.1:11434"),
            patch.object(kb_intent, "_local_model_loaded", return_value=False),
            patch.object(kb_intent, "ONLINE_ENABLED", False),
            patch.object(kb_intent, "ChatOllama") as local,
        ):
            result = kb_intent.classify("年假怎么规定？")
        self.assertEqual(result["status"], "unavailable")
        local.assert_not_called()

    def test_online_flash_is_limited_to_ordinary_text(self) -> None:
        model = MagicMock()
        model.invoke.return_value = SimpleNamespace(content='{"kind": "chat"}')
        settings = {"provider": "openai", "model": "deepseek-flash", "base_url": "https://api.deepseek.com/v1",
                    "api_key": "synthetic"}
        with (
            patch.object(kb_intent, "_local_base_url", return_value=None),
            patch.object(kb_intent, "ONLINE_ENABLED", True),
            patch.object(kb_intent, "_online_settings", return_value=settings),
            patch.object(kb_intent, "openai_chat", return_value=model) as factory,
        ):
            result = kb_intent.classify("年假怎么规定？")
        self.assertEqual(result, {"status": "ok", "source": "online", "intent": {"kind": "chat"}})
        self.assertEqual(factory.call_args.kwargs["timeout"], kb_intent.ONLINE_TIMEOUT)
        payload = model.invoke.call_args.args[0][1][1]
        self.assertEqual(json.loads(payload), {"当前消息": "年假怎么规定？"})

    def test_personal_or_private_text_never_goes_online(self) -> None:
        with (
            patch.object(kb_intent, "_local_base_url", return_value=None),
            patch.object(kb_intent, "ONLINE_ENABLED", True),
            patch.object(kb_intent, "_online_settings", return_value={"model": "deepseek-flash"}),
            patch.object(kb_intent, "openai_chat") as factory,
        ):
            for text in ("我的项目经历", "我的简历", "刚才上传的文件是什么", "联系我 test@example.com"):
                with self.subTest(text=text):
                    result = kb_intent.classify(text)
                    self.assertEqual(result["status"], "unavailable")
        factory.assert_not_called()

    def test_parse_accepts_only_exact_kind(self) -> None:
        self.assertEqual(kb_intent._parse('{"kind":"kb"}'), {"kind": "kb"})
        self.assertEqual(kb_intent._parse('{"kind":"chat"}'), {"kind": "chat"})
        self.assertEqual(kb_intent._parse('{"kind":"preference"}'), {"kind": "preference"})
        # Compatibility with an old service during a rolling upgrade.
        self.assertEqual(kb_intent._parse('{"kb":true}'), {"kind": "kb"})
        for content in (
            '{"kind":"other"}', '{"kind":"kb","extra":false}',
            '{"kind":"kb"} trailing', '{"kb":1}', '',
        ):
            with self.subTest(content=content):
                self.assertIn(kb_intent._parse(content), ("invalid", None))

    def test_preference_kind_can_be_returned_by_online_boundary(self) -> None:
        model = MagicMock()
        model.invoke.return_value = SimpleNamespace(content='{"kind":"preference"}')
        with (
            patch.object(kb_intent, "_local_base_url", return_value=None),
            patch.object(kb_intent, "ONLINE_ENABLED", True),
            patch.object(kb_intent, "_online_settings", return_value={"model": "deepseek-flash"}),
            patch.object(kb_intent, "openai_chat", return_value=model),
        ):
            result = kb_intent.classify("以后叫我小明好吗")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "online")
        self.assertEqual(result["intent"], {"kind": "preference"})


class KbIntentEndpointTests(fixtures.T09AppBase):
    def setUp(self) -> None:
        super().setUp()
        # The deployed private bridge credential has search only.  The dedicated
        # permission adds classifier access without granting full ask.
        self.write_credentials([{
            "name": "private-bridge", "token_sha256": fixtures.sha256_text(self.TOKEN_A),
            "username": self.user.username, "kb_ids": [self.kb1.id],
            "permissions": ["search", "kb:intent"],
        }])

    def post(self, body: dict, **kwargs):
        return self.client.post(
            "/api/integration/kb-intent", json=body, headers=self.int_headers(),
            **kwargs,
        )

    def test_endpoint_calls_classifier_with_text_only(self) -> None:
        result = {"status": "ok", "source": "local", "intent": {"kind": "kb"}}
        with (
            patch("api.integration.classify_kb_intent", return_value=result) as classify,
            patch("api.integration.IntegrationService.search") as search,
        ):
            response = self.post({"text": "年假怎么规定？"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], result)
        classify.assert_called_once_with("年假怎么规定？")
        search.assert_not_called()

    def test_endpoint_rejects_attachment_history_or_kb_fields(self) -> None:
        with patch("api.integration.classify_kb_intent") as classify:
            for body in (
                {"text": "年假怎么规定？", "has_recent_upload": False},
                {"text": "年假怎么规定？", "history": []},
                {"text": "年假怎么规定？", "kb_id": 1},
                {"text": "年假怎么规定？", "doc_id": 1},
            ):
                with self.subTest(body=body):
                    response = self.post(body)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.get_json()["data"]["error_code"],
                                     "invalid_request")
        classify.assert_not_called()

    def test_endpoint_requires_kb_intent_scope(self) -> None:
        for permissions in (["search"], ["ask"]):
            with self.subTest(permissions=permissions):
                self.write_credentials([{
                    "name": "not-intent", "token_sha256": fixtures.sha256_text(self.TOKEN_A),
                    "username": self.user.username, "kb_ids": [self.kb1.id],
                    "permissions": permissions,
                }])
                response = self.post({"text": "年假怎么规定？"})
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.get_json()["data"]["error_code"], "scope_denied")

    def test_search_plus_kb_intent_allows_classifier_but_not_ask(self) -> None:
        with (
            patch("api.integration.classify_kb_intent",
                  return_value={"status": "ok", "source": "local", "intent": {"kind": "chat"}}),
            patch("api.integration.IntegrationService.search") as search,
            patch("api.integration.IntegrationService.ask") as ask,
        ):
            classifier = self.post({"text": "这个怎么弄"})
            denied = self.client.post(
                "/api/integration/ask", json={"question": "年假怎么规定？"},
                headers=self.int_headers(),
            )
        self.assertEqual(classifier.status_code, 200)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.get_json()["data"]["error_code"], "scope_denied")
        search.assert_not_called()
        ask.assert_not_called()

    def test_kb_intent_only_credential_is_classifier_only(self) -> None:
        # The dedicated permission is enough for classification; it is not a
        # knowledge-base/search/document permission and does not grant ask.
        self.write_credentials([{
            "name": "intent-only", "token_sha256": fixtures.sha256_text(self.TOKEN_A),
            "username": self.user.username, "kb_ids": [self.kb1.id],
            "permissions": ["kb:intent"],
        }])
        with (
            patch("api.integration.classify_kb_intent",
                  return_value={"status": "ok", "source": "local", "intent": {"kind": "chat"}}),
            patch("api.integration.IntegrationService.search") as search,
            patch("api.integration.IntegrationService.ask") as ask,
        ):
            classifier = self.post({"text": "这个怎么弄"})
            denied = self.client.post(
                "/api/integration/ask", json={"question": "年假怎么规定？"},
                headers=self.int_headers(),
            )
        self.assertEqual(classifier.status_code, 200)
        self.assertEqual(denied.status_code, 403)
        search.assert_not_called()
        ask.assert_not_called()

    def test_endpoint_rejects_empty_and_oversized_text(self) -> None:
        for text in ("", " " * 2, "x" * 501):
            with self.subTest(length=len(text)):
                response = self.post({"text": text})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["data"]["error_code"],
                                 "invalid_request")
