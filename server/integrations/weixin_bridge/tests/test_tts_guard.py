"""Weixin TTS reply guard tests.

Run from the server directory (no gateway, WeChat, network, or real credentials):

    .\\.venv\\Scripts\\python.exe -m unittest integrations.weixin_bridge.tests.test_tts_guard -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[3]
BRIDGE_DIR = SERVER_DIR / "integrations" / "weixin_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import tts_guard  # noqa: E402


LEAK = """The error indicates that the text-to-speech (TTS) generation failed, likely due to incorrect parameters or a misconfiguration. Here are steps to resolve it:

1. **Check the `text` parameter**: Ensure the input text is not empty or malformed.
2. **Verify the `output_path`**: If provided, ensure the path is valid and writable.
3. **Confirm the `speed` parameter**: Ensure it is within the allowed range (0.25-4.0).
4. **Review the `instructions` parameter**: If using voice-design guidance, ensure the backend supports it.
5. **Check the provider configuration**: Ensure the configured provider (e.g., edge/openai) is active.

If the issue persists, share more context (e.g., your config, provider settings, or a minimal working example)."""


class TtsGuardTest(unittest.TestCase):
    def setUp(self) -> None:
        tts_guard.reset_state()

    def _remember(self, message: str, platform: str = "weixin") -> None:
        tts_guard.on_pre_llm_call(session_id="s1", platform=platform, user_message=message)


class VoiceRequestTests(TtsGuardTest):
    def test_plain_voice_message_is_not_a_voice_request(self) -> None:
        self.assertFalse(tts_guard.explicit_voice_request("能听懂我说话吗？"))

    def test_explicit_chinese_request(self) -> None:
        self.assertTrue(tts_guard.explicit_voice_request("请用语音回答我"))
        self.assertTrue(tts_guard.explicit_voice_request("读出来给我听"))

    def test_explicit_english_request(self) -> None:
        self.assertTrue(tts_guard.explicit_voice_request("Please reply with voice"))

    def test_negative_request_wins(self) -> None:
        self.assertFalse(tts_guard.explicit_voice_request("不要语音，文字就行"))
        self.assertFalse(tts_guard.explicit_voice_request("别发语音，用文字回答"))


class LeakDetectionTests(TtsGuardTest):
    def test_detects_the_incident_shape(self) -> None:
        self.assertTrue(tts_guard.looks_like_internal_tts_error(LEAK))

    def test_detects_strong_runtime_error(self) -> None:
        self.assertTrue(tts_guard.looks_like_internal_tts_error(
            '{"error": "TTS chunk 1 failed (edge): No audio was received."}'))

    def test_normal_chinese_answer_is_not_a_leak(self) -> None:
        self.assertFalse(tts_guard.looks_like_internal_tts_error("能听懂，你可以继续说。"))

    def test_unrelated_delivery_or_provider_answer_is_not_a_tts_leak(self) -> None:
        self.assertFalse(tts_guard.looks_like_internal_tts_error(
            "The delivery profile for this route is standard."))
        self.assertFalse(tts_guard.looks_like_internal_tts_error(
            "这个文件的路径和 provider 配置由运维维护。"))


class SanitizeTests(TtsGuardTest):
    def test_incident_shape_becomes_chinese_fallback(self) -> None:
        cleaned = tts_guard.sanitize_tts_reply(LEAK)
        self.assertEqual(cleaned, tts_guard.SAFE_TTS_FALLBACK)
        self.assertNotIn("output_path", cleaned)
        self.assertNotIn("TTS generation failed", cleaned)

    def test_useful_chinese_is_preserved(self) -> None:
        mixed = "能听懂你说话。\n\ntext_to_speech failed: output_path is invalid"
        cleaned = tts_guard.sanitize_tts_reply(mixed)
        self.assertEqual(cleaned, "能听懂你说话。")

    def test_normal_answer_unchanged(self) -> None:
        self.assertEqual(tts_guard.sanitize_tts_reply("你好，我在。"), "你好，我在。")


class HookTests(TtsGuardTest):
    def test_pre_llm_call_records_weixin_and_injects_chinese_rule(self) -> None:
        result = tts_guard.on_pre_llm_call(
            session_id="s1", platform="weixin", user_message="能听懂我说话吗？")
        self.assertIn("语音", result["context"])
        self.assertIn("进度句", result["context"])
        self.assertIsNotNone(tts_guard._state_for("s1"))

    def test_pre_llm_call_ignores_other_platforms(self) -> None:
        self.assertIsNone(tts_guard.on_pre_llm_call(
            session_id="s1", platform="telegram", user_message="hello"))
        self.assertIsNone(tts_guard._state_for("s1"))

    def test_pre_tool_call_blocks_spontaneous_tts(self) -> None:
        self._remember("能听懂我说话吗？")
        result = tts_guard.on_pre_tool_call(
            tool_name="text_to_speech", args={"text": "能听懂我说话吗？"}, session_id="s1")
        self.assertEqual(result["action"], "block")
        self.assertIn("用户没有要求语音回复", result["message"])

    def test_pre_tool_call_allows_explicit_voice_request(self) -> None:
        self._remember("请用语音回答我")
        self.assertIsNone(tts_guard.on_pre_tool_call(
            tool_name="text_to_speech", args={"text": "好的。"}, session_id="s1"))

    def test_pre_tool_call_ignores_other_tools_and_platforms(self) -> None:
        self._remember("能听懂我说话吗？")
        self.assertIsNone(tts_guard.on_pre_tool_call(
            tool_name="web_search", args={}, session_id="s1"))
        tts_guard.reset_state()
        self._remember("能听懂我说话吗？", platform="telegram")
        self.assertIsNone(tts_guard.on_pre_tool_call(
            tool_name="text_to_speech", args={"text": "x"}, session_id="s1"))

    def test_tool_call_wrapper_blocks_spontaneous_tts(self) -> None:
        self._remember("能听懂我说话吗？")
        result = tts_guard.on_pre_tool_call(
            tool_name="tool_call",
            args={"calls": [{"name": "text_to_speech",
                             "arguments": {"text": "能听懂我说话吗？"}}]},
            session_id="s1")
        self.assertEqual(result["action"], "block")

    def test_tool_call_wrapper_allows_explicit_voice_request(self) -> None:
        self._remember("请用语音回答我")
        self.assertIsNone(tts_guard.on_pre_tool_call(
            tool_name="tool_call",
            args={"calls": [{"name": "text_to_speech",
                             "arguments": {"text": "好的。"}}]},
            session_id="s1"))
        self.assertEqual(tts_guard._state_for("s1").tts_text, "好的。")

    def test_transform_tool_result_replaces_raw_error(self) -> None:
        self._remember("请用语音回答我")
        raw = json.dumps({"success": False, "error": "No audio was received. output_path invalid"},
                         ensure_ascii=False)
        replaced = tts_guard.on_transform_tool_result(
            tool_name="text_to_speech", result=raw, status="error", session_id="s1")
        self.assertIsNotNone(replaced)
        parsed = json.loads(replaced)
        self.assertEqual(parsed["error"], "voice_unavailable")
        self.assertIn("简体中文", parsed["instruction"])
        self.assertNotIn("No audio was received", replaced)

    def test_transform_tool_result_treats_success_without_audio_as_failure(self) -> None:
        self._remember("请用语音回答我")
        replaced = tts_guard.on_transform_tool_result(
            tool_name="text_to_speech", result='{"success": true}', status="ok", session_id="s1")
        self.assertIsNotNone(replaced)
        parsed = json.loads(replaced)
        self.assertFalse(parsed["success"])
        self.assertEqual(parsed["error"], "voice_unavailable")
        self.assertIn("简体中文", parsed["instruction"])

    def test_transform_llm_output_sanitizes_weixin_leak(self) -> None:
        self.assertIsNone(tts_guard.on_transform_llm_output(
            response_text="能听懂。", platform="weixin"))
        cleaned = tts_guard.on_transform_llm_output(response_text=LEAK, platform="weixin")
        self.assertEqual(cleaned, tts_guard.SAFE_TTS_FALLBACK)

    def test_transform_llm_output_ignores_other_platforms(self) -> None:
        self.assertIsNone(tts_guard.on_transform_llm_output(
            response_text=LEAK, platform="telegram"))

    def test_progress_only_final_without_turn_state_uses_the_text_fallback(self) -> None:
        cleaned = tts_guard.on_transform_llm_output(
            response_text=PROGRESS_TEXT, platform="weixin")
        self.assertEqual(cleaned, tts_guard.SAFE_TTS_FALLBACK)
        self.assertNotIn(PROGRESS_TEXT, cleaned)

    def test_progress_only_final_ignores_other_platforms(self) -> None:
        self.assertIsNone(tts_guard.on_transform_llm_output(
            response_text=PROGRESS_TEXT, platform="telegram"))

    def test_register_tts_guard_registers_four_hooks(self) -> None:
        calls = []

        class Ctx:
            def register_hook(self, name, callback):
                calls.append(name)

        tts_guard.register_tts_guard(Ctx())
        self.assertEqual(calls, [
            "pre_llm_call", "pre_tool_call", "transform_tool_result", "transform_llm_output"])


INCIDENT_SUCCESS_METADATA = """The audio file has been successfully generated and is ready for use. Here are the details:

- **File Path**: `{path}`
- **Provider**: `edge`
- **Delivery Profile**:
  - Platform: `weixin`
  - Max File Size: 10,485,760 bytes
  - Target File Size: 8,912,896 bytes

You can now use this audio file in your project or share it as needed."""

NAME_AND_POEM_INTENT = "我叫杨元鸿。请以梅花为题，作一首诗，并用语音朗读出来。"
POEM = "墙角数枝梅，凌寒独自开。遥知不是雪，为有暗香来。"
PROGRESS_TEXT = "好的，我为您合成语音。请稍等片刻。"


class ProgressDetectionTests(TtsGuardTest):
    """A progress-only final is not an answer; a real answer is never filtered."""

    def test_exact_incident_progress_text_is_detected(self) -> None:
        self.assertTrue(tts_guard.looks_like_tts_progress(PROGRESS_TEXT))

    def test_common_progress_variants_are_detected(self) -> None:
        variants = (
            "好的，我马上为您合成语音，请稍等。",
            "正在为您合成语音，请稍候…",
            "请稍等，我这就为您合成语音。",
            "语音已生成，请稍等。",
            "我马上合成语音，请稍等。",
        )
        for text in variants:
            with self.subTest(text=text):
                self.assertTrue(tts_guard.looks_like_tts_progress(text))

    def test_useful_answers_are_not_progress(self) -> None:
        variants = (
            POEM,
            "我正在学习语音合成，请稍等。",
            "语音合成正在改变人机交互。",
            "我为您合成语音，请稍等片刻。这首诗表达的是思乡之情。",
            "这首诗的语音合成需要稍等片刻。",
            "语音合成需要一点时间，请稍等。",
        )
        for text in variants:
            with self.subTest(text=text):
                self.assertFalse(tts_guard.looks_like_tts_progress(text))

    def test_empty_or_normal_answer_is_not_progress(self) -> None:
        self.assertFalse(tts_guard.looks_like_tts_progress(""))
        self.assertFalse(tts_guard.looks_like_tts_progress("你好，我在。"))


class SyntheticVoiceAttachmentTests(TtsGuardTest):
    """The 2026-11-30 10:43 and 2026-12-01 22:53 incidents, replayed without I/O.

    The first turn copied the TTS success JSON into the reply; the second ended
    with only a progress promise and no audio.  No gateway, network, Edge TTS
    call, or real WeChat send: the TTS result is the observed success shape,
    with a temporary MP3 for the attachment path.
    """

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.audio = Path(self._tmp.name) / "tts_synthetic_104329.mp3"
        self.audio.write_bytes(b"ID3 synthetic tts bytes")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _success_result(self) -> str:
        path = str(self.audio)
        return json.dumps({
            "success": True,
            "file_path": path,
            "file_paths": [path],
            "media_tag": f"MEDIA:{path}",
            "provider": "edge",
            "voice_compatible": False,
            "chunk_count": 1,
            "delivery_file_count": 1,
            "combined_chunks": False,
            "delivery_profile": {
                "platform": "weixin",
                "max_file_bytes": 10485760,
                "target_file_bytes": 8912896,
            },
        }, ensure_ascii=False)

    def _prepare_success(self, *, turn_id: str = "") -> None:
        self._remember(NAME_AND_POEM_INTENT)
        tts_guard.on_pre_tool_call(
            tool_name="text_to_speech", args={"text": POEM}, session_id="s1", turn_id=turn_id)
        sanitized = tts_guard.on_transform_tool_result(
            tool_name="text_to_speech", result=self._success_result(), status="ok",
            session_id="s1", turn_id=turn_id)
        self.assertIsNotNone(sanitized)

    def test_success_tool_result_is_sanitized_before_the_model_sees_it(self) -> None:
        self._prepare_success()
        sanitized = tts_guard.on_transform_tool_result(
            tool_name="text_to_speech", result=self._success_result(), status="ok", session_id="s1")
        self.assertIsNotNone(sanitized)
        self.assertNotIn("file_path", sanitized)
        self.assertNotIn("provider", sanitized)
        self.assertNotIn("delivery_profile", sanitized)
        parsed = json.loads(sanitized)
        self.assertTrue(parsed["success"])
        self.assertEqual(parsed["media_tag"], f"MEDIA:{self.audio}")
        self.assertIn("不要提及文件路径", parsed["instruction"])

    def test_metadata_reply_becomes_poem_plus_one_attachment(self) -> None:
        self._prepare_success()
        cleaned = tts_guard.on_transform_llm_output(
            response_text=INCIDENT_SUCCESS_METADATA.format(path=self.audio),
            platform="weixin", session_id="s1")
        self.assertIsNotNone(cleaned)
        self.assertIn(POEM, cleaned)
        self.assertEqual(cleaned.count(f"MEDIA:{self.audio}"), 1)
        self.assertTrue(self.audio.is_file())
        lowered = cleaned.lower()
        for leaked in ("file_path", "file path", "provider", "delivery profile",
                       "max file size", "target file size"):
            self.assertNotIn(leaked, lowered)

    def test_spoken_text_is_recovered_from_tool_args_when_pre_tool_hook_missed(self) -> None:
        self._remember(NAME_AND_POEM_INTENT)
        tts_guard.on_transform_tool_result(
            tool_name="text_to_speech", result=self._success_result(), status="ok",
            session_id="s1", args={"text": POEM})
        cleaned = tts_guard.on_transform_llm_output(
            response_text=INCIDENT_SUCCESS_METADATA.format(path=self.audio),
            platform="weixin", session_id="s1")
        self.assertIn(POEM, cleaned)
        self.assertEqual(cleaned.count(f"MEDIA:{self.audio}"), 1)

    def test_empty_model_reply_still_emits_the_attachment(self) -> None:
        self._prepare_success()
        cleaned = tts_guard.on_transform_llm_output(
            response_text="", platform="weixin", session_id="s1")
        self.assertIsNotNone(cleaned)
        self.assertIn(POEM, cleaned)
        self.assertEqual(cleaned.count(f"MEDIA:{self.audio}"), 1)

    def test_attachment_is_emitted_only_once_per_turn(self) -> None:
        self._prepare_success()
        first = tts_guard.on_transform_llm_output(
            response_text=INCIDENT_SUCCESS_METADATA.format(path=self.audio),
            platform="weixin", session_id="s1")
        second = tts_guard.on_transform_llm_output(
            response_text=INCIDENT_SUCCESS_METADATA.format(path=self.audio),
            platform="weixin", session_id="s1")
        self.assertEqual(first.count(f"MEDIA:{self.audio}"), 1)
        self.assertNotIn("MEDIA:", second)
        self.assertIn(POEM, second)

    def test_empty_internal_call_preserves_the_latest_explicit_intent(self) -> None:
        self._remember(NAME_AND_POEM_INTENT)
        tts_guard.on_pre_llm_call(session_id="s1", platform="weixin", user_message="")
        state = tts_guard._state_for("s1")
        self.assertIsNotNone(state)
        self.assertTrue(state.explicit_voice)
        self.assertIn("杨元鸿", state.user_message)
        self.assertIn("梅花", state.user_message)
        self.assertIsNone(tts_guard.on_pre_tool_call(
            tool_name="text_to_speech", args={"text": POEM}, session_id="s1"))

    def test_a_newer_text_only_request_replaces_the_voice_intent(self) -> None:
        self._remember(NAME_AND_POEM_INTENT)
        tts_guard.on_pre_llm_call(
            session_id="s1", platform="weixin", user_message="现在请只用文字回答")
        state = tts_guard._state_for("s1")
        self.assertFalse(state.explicit_voice)
        blocked = tts_guard.on_pre_tool_call(
            tool_name="text_to_speech", args={"text": POEM}, session_id="s1")
        self.assertEqual(blocked["action"], "block")

    def test_missing_audio_file_degrades_to_chinese_text_not_a_fake_attachment(self) -> None:
        self._prepare_success()
        self.audio.unlink()
        cleaned = tts_guard.on_transform_llm_output(
            response_text=INCIDENT_SUCCESS_METADATA.format(path=self.audio),
            platform="weixin", session_id="s1")
        self.assertIsNotNone(cleaned)
        self.assertIn("语音附件暂时不可用", cleaned)
        self.assertIn(POEM, cleaned)
        self.assertNotIn("MEDIA:", cleaned)
        self.assertNotIn(str(self.audio), cleaned)
        self.assertNotIn("file_path", cleaned.lower())

    def test_failed_tts_never_echoes_the_metadata_or_a_media_tag(self) -> None:
        self._remember(NAME_AND_POEM_INTENT)
        tts_guard.on_pre_tool_call(
            tool_name="text_to_speech", args={"text": POEM}, session_id="s1")
        replaced = tts_guard.on_transform_tool_result(
            tool_name="text_to_speech",
            result=json.dumps({"success": False, "error": "No audio was received"}),
            status="error", session_id="s1")
        self.assertIsNotNone(replaced)
        cleaned = tts_guard.on_transform_llm_output(
            response_text=INCIDENT_SUCCESS_METADATA.format(path=self.audio),
            platform="weixin", session_id="s1")
        self.assertIn("语音附件暂时不可用", cleaned)
        self.assertIn(POEM, cleaned)
        self.assertNotIn("MEDIA:", cleaned)
        self.assertNotIn("No audio was received", cleaned)
        self.assertNotIn("file_path", cleaned.lower())

    def test_progress_only_final_becomes_confirmation_plus_one_attachment(self) -> None:
        self._prepare_success()
        cleaned = tts_guard.on_transform_llm_output(
            response_text=PROGRESS_TEXT, platform="weixin", session_id="s1")
        self.assertIsNotNone(cleaned)
        self.assertNotIn(PROGRESS_TEXT, cleaned)
        self.assertIn("已按你的要求生成语音", cleaned)
        self.assertIn(POEM, cleaned)
        self.assertEqual(cleaned.count(f"MEDIA:{self.audio}"), 1)

    def test_progress_only_final_without_tts_call_becomes_text_fallback(self) -> None:
        self._remember(NAME_AND_POEM_INTENT)
        cleaned = tts_guard.on_transform_llm_output(
            response_text=PROGRESS_TEXT, platform="weixin", session_id="s1")
        self.assertIsNotNone(cleaned)
        self.assertEqual(cleaned, tts_guard.SAFE_TTS_FALLBACK)
        self.assertNotIn(PROGRESS_TEXT, cleaned)
        self.assertNotIn("MEDIA:", cleaned)

    def test_progress_only_final_after_tts_failure_keeps_the_spoken_text(self) -> None:
        self._remember(NAME_AND_POEM_INTENT)
        tts_guard.on_pre_tool_call(
            tool_name="text_to_speech", args={"text": POEM}, session_id="s1")
        tts_guard.on_transform_tool_result(
            tool_name="text_to_speech",
            result=json.dumps({"success": False, "error": "No audio was received"}),
            status="error", session_id="s1")
        cleaned = tts_guard.on_transform_llm_output(
            response_text=PROGRESS_TEXT, platform="weixin", session_id="s1")
        self.assertIn("语音附件暂时不可用", cleaned)
        self.assertIn(POEM, cleaned)
        self.assertNotIn(PROGRESS_TEXT, cleaned)
        self.assertNotIn("MEDIA:", cleaned)

    def test_a_real_answer_is_not_replaced_by_the_progress_guard(self) -> None:
        self._remember(NAME_AND_POEM_INTENT)
        self.assertIsNone(tts_guard.on_transform_llm_output(
            response_text=POEM, platform="weixin", session_id="s1"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
