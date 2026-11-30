"""Weixin TTS reply guard tests.

Run from the server directory (no gateway, WeChat, network, or real credentials):

    .\\.venv\\Scripts\\python.exe -m unittest integrations.weixin_bridge.tests.test_tts_guard -v
"""
from __future__ import annotations

import json
import sys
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

    def test_transform_tool_result_keeps_success(self) -> None:
        self._remember("请用语音回答我")
        self.assertIsNone(tts_guard.on_transform_tool_result(
            tool_name="text_to_speech", result='{"success": true}', status="ok", session_id="s1"))

    def test_transform_llm_output_sanitizes_weixin_leak(self) -> None:
        self.assertIsNone(tts_guard.on_transform_llm_output(
            response_text="能听懂。", platform="weixin"))
        cleaned = tts_guard.on_transform_llm_output(response_text=LEAK, platform="weixin")
        self.assertEqual(cleaned, tts_guard.SAFE_TTS_FALLBACK)

    def test_transform_llm_output_ignores_other_platforms(self) -> None:
        self.assertIsNone(tts_guard.on_transform_llm_output(
            response_text=LEAK, platform="telegram"))

    def test_register_tts_guard_registers_four_hooks(self) -> None:
        calls = []

        class Ctx:
            def register_hook(self, name, callback):
                calls.append(name)

        tts_guard.register_tts_guard(Ctx())
        self.assertEqual(calls, [
            "pre_llm_call", "pre_tool_call", "transform_tool_result", "transform_llm_output"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
