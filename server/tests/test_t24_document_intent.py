"""T24 离线契约检查：微信文档意图的本地模型边界。

只使用内存 SQLite、合成消息和 mock 的本地 Ollama；不连接 MySQL、Chroma、真实
Ollama、真实微信或真实上传目录。验证模型只收到当前消息和有界布尔值、输出被严格
校验、共享 GPU 租约被释放，以及不可用/非法输出不会被当成内容/摘录路由。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from . import test_t09_integration as fixtures
else:
    import test_t09_integration as fixtures

from services import document_intent as intent_module


def _model_intent(**flags) -> dict:
    values = {"identity": False, "status": False, "overview": False,
              "content": False, "ambiguous": False}
    values.update(flags)
    return values


class DocumentIntentApiTests(fixtures.T09AppBase):
    def post_intent(self, payload, token=None):
        return self.client.post(
            "/api/integration/document-intent", json=payload,
            headers=self.int_headers(token))

    @contextmanager
    def patched_model(self):
        """Patch the local-model boundary; yields (factory, acquire, release)."""
        lease = SimpleNamespace(
            lease_id="synthetic-lease", owner="integration:document-intent")
        with (
            patch.object(intent_module, "ChatOllama") as factory,
            patch.object(intent_module, "load_settings",
                         return_value={"provider": "ollama"}),
            patch.object(intent_module.Config, "OLLAMA_BASE_URL",
                         "http://127.0.0.1:11434"),
            patch.object(intent_module.Config, "LLM_MODEL", "qwen3:8b"),
            patch.object(intent_module.ResourceScheduler, "acquire",
                         return_value=lease) as acquire,
            patch.object(intent_module.ResourceScheduler, "release") as release,
        ):
            yield factory, acquire, release

    def test_reported_phrase_is_identity_and_skips_the_model(self):
        with (
            patch.object(intent_module, "ChatOllama") as factory,
            patch.object(intent_module.ResourceScheduler, "acquire") as acquire,
        ):
            response = self.post_intent(
                {"text": "刚刚上传了什么", "has_recent_upload": True})
        data = response.get_json()["data"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(data), {"status", "source", "intent"})
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["source"], "rule")
        self.assertTrue(data["intent"]["identity"])
        self.assertFalse(data["intent"]["content"])
        self.assertFalse(data["intent"]["overview"])
        factory.assert_not_called()
        acquire.assert_not_called()
        for text in ("我刚才上传了啥", "刚才上传了哪些文件",
                     "刚刚上传的是哪个文件"):
            with self.subTest(text=text):
                with patch.object(intent_module, "ChatOllama") as variant_factory:
                    variant = self.post_intent({
                        "text": text, "has_recent_upload": True,
                    }).get_json()["data"]
                self.assertTrue(variant["intent"]["identity"], text)
                self.assertFalse(variant["intent"]["content"], text)
                variant_factory.assert_not_called()

    def test_model_sees_only_utterance_and_boolean(self):
        long_text = "帮我看下我刚才发的文件 " + "合成填充" * 200
        with (
            patch.object(intent_module, "ChatOllama") as factory,
            patch.object(intent_module, "load_settings",
                         return_value={"provider": "ollama"}),
            patch.object(intent_module.Config, "OLLAMA_BASE_URL",
                         "http://127.0.0.1:11434"),
            patch.object(intent_module.Config, "LLM_MODEL", "qwen3:8b"),
            patch.object(intent_module.ResourceScheduler, "acquire",
                         return_value=SimpleNamespace(
                             lease_id="synthetic-lease",
                             owner="integration:document-intent")),
            patch.object(intent_module.ResourceScheduler, "release"),
        ):
            factory.return_value.invoke.return_value.content = json.dumps(
                _model_intent(identity=True), ensure_ascii=False)
            response = self.post_intent(
                {"text": long_text, "has_recent_upload": True})
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["intent"]["identity"])
        messages = factory.return_value.invoke.call_args.args[0]
        self.assertEqual(messages[0][0], "system")
        self.assertEqual(messages[1][0], "human")
        body = json.loads(messages[1][1])
        self.assertEqual(set(body), {"当前消息", "本聊天最近有可确认的上传"})
        self.assertIs(body["本聊天最近有可确认的上传"], True)
        self.assertLessEqual(len(body["当前消息"]), intent_module.MAX_UTTERANCE_CHARS)
        self.assertNotIn("示例简历.pdf", messages[1][1])
        self.assertNotIn("doc_id", messages[1][1])
        kwargs = factory.call_args.kwargs
        self.assertEqual(kwargs["format"], "json")
        self.assertEqual(kwargs["num_predict"], 64)
        self.assertFalse(kwargs["client_kwargs"]["trust_env"])

    def test_valid_model_flags_are_returned_unchanged(self):
        cases = {
            "summary": (_model_intent(overview=True), "overview"),
            "fact": (_model_intent(content=True), "content"),
            "ambiguous": (_model_intent(ambiguous=True), "ambiguous"),
            "status": (_model_intent(status=True), "status"),
            "ordinary": (_model_intent(), None),
        }
        for name, (intent, expected) in cases.items():
            with self.subTest(name=name):
                with self.patched_model() as (factory, _acquire, _release):
                    factory.return_value.invoke.return_value.content = json.dumps(
                        intent, ensure_ascii=False)
                    data = self.post_intent({
                        "text": "总结一下这份简历", "has_recent_upload": True,
                    }).get_json()["data"]
                self.assertEqual(data["status"], "ok")
                self.assertEqual(data["intent"], intent)
                if expected:
                    self.assertTrue(data["intent"][expected])

    def test_malformed_or_contradictory_output_is_invalid(self):
        invalid = (
            "not json",
            '{"identity": true}',
            json.dumps({**_model_intent(overview=True), "content": True}),
            json.dumps(_model_intent(ambiguous=True, status=True)),
            '{"identity":"yes","status":false,"overview":false,'
            '"content":false,"ambiguous":false}',
            json.dumps({**_model_intent(identity=True), "doc_id": 1}),
        )
        for content in invalid:
            with self.subTest(content=content):
                with self.patched_model() as (factory, _acquire, _release):
                    factory.return_value.invoke.return_value.content = content
                    data = self.post_intent({
                        "text": "总结一下这份简历", "has_recent_upload": True,
                    }).get_json()["data"]
                self.assertEqual(data["status"], "invalid")
                self.assertIsNone(data["intent"])

    def test_model_outage_is_unavailable_and_releases_the_lease(self):
        with self.patched_model() as (factory, acquire, release):
            factory.return_value.invoke.side_effect = TimeoutError("down")
            data = self.post_intent({
                "text": "这份简历里有没有 Kubernetes 经验？",
                "has_recent_upload": True,
            }).get_json()["data"]
        self.assertEqual(data["status"], "unavailable")
        self.assertIsNone(data["intent"])
        acquire.assert_called_once()
        release.assert_called_once()

    def test_non_local_provider_or_cloud_model_is_unavailable(self):
        cases = (
            ({"provider": "openai"}, "qwen3:8b", "http://127.0.0.1:11434"),
            ({"provider": "ollama"}, "qwen3:8b-cloud", "http://127.0.0.1:11434"),
            ({"provider": "ollama"}, "qwen3:8b", "https://example.com"),
        )
        for settings, model_name, base_url in cases:
            with self.subTest(settings=settings, model=model_name, url=base_url):
                with (
                    patch.object(intent_module, "ChatOllama") as factory,
                    patch.object(intent_module, "load_settings",
                                 return_value=settings),
                    patch.object(intent_module.Config, "OLLAMA_BASE_URL", base_url),
                    patch.object(intent_module.Config, "LLM_MODEL", model_name),
                    patch.object(intent_module.ResourceScheduler, "acquire",
                                 return_value=SimpleNamespace(
                                     lease_id="synthetic-lease",
                                     owner="integration:document-intent")),
                    patch.object(intent_module.ResourceScheduler, "release"),
                ):
                    data = self.post_intent({
                        "text": "总结一下这份简历", "has_recent_upload": True,
                    }).get_json()["data"]
                self.assertEqual(data["status"], "unavailable")
                self.assertIsNone(data["intent"])
                factory.assert_not_called()

    def test_extra_metadata_fields_are_rejected_before_the_model(self):
        with patch.object(intent_module, "ChatOllama") as factory:
            response = self.post_intent({
                "text": "总结一下这份简历",
                "has_recent_upload": True,
                "file_name": "示例简历.pdf",
                "doc_id": 5001,
            })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["data"]["error_code"], "invalid_request")
        factory.assert_not_called()

    def test_invalid_boolean_and_blank_text_are_rejected(self):
        for payload in (
            {"text": "总结一下这份简历", "has_recent_upload": "true"},
            {"text": "总结一下这份简历", "has_recent_upload": 1},
            {"text": "", "has_recent_upload": True},
            {"text": "   ", "has_recent_upload": False},
        ):
            with self.subTest(payload=payload):
                response = self.post_intent(payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.get_json()["data"]["error_code"], "invalid_request")

    def test_endpoint_requires_the_existing_ask_permission(self):
        self.write_credentials([{
            "name": "read-only",
            "token_sha256": fixtures.sha256_text(self.TOKEN_A),
            "username": self.user.username,
            "kb_ids": [self.kb1.id],
            "permissions": ["kb:read"],
        }])
        response = self.post_intent({
            "text": "总结一下这份简历", "has_recent_upload": True})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.get_json()["data"]["error_code"], "scope_denied")

    def test_exact_phrase_stays_identity_without_a_recent_upload(self):
        with patch.object(intent_module, "ChatOllama") as factory:
            data = self.post_intent({
                "text": "我刚才上传了啥", "has_recent_upload": False,
            }).get_json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["source"], "rule")
        self.assertTrue(data["intent"]["identity"])
        factory.assert_not_called()
