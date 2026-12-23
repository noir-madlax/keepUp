import os
import unittest

# Settings is constructed at import time; tests do not use real secrets.
_TEST_ENV = {
    "log_level": "INFO",
    "SUPABASE_URL": "https://example.supabase.co",
    "SUPABASE_SERVICE_ROLE_KEY": "test-service-role",
    "WEBSHARE_API_TOKEN": "x",
    "COZE_API_TOKEN": "x",
    "COZE_WORKFLOW_ID_ZH": "x",
    "COZE_WORKFLOW_ID_EN": "x",
    "COZE_POLISH_WORKFLOW_ID_ZH": "x",
    "COZE_POLISH_WORKFLOW_ID_EN": "x",
    "COZE_DETAILED_WORKFLOW_ID_ZH": "x",
    "COZE_DETAILED_WORKFLOW_ID_EN": "x",
    "COZE_WEB_SUMMARY_ID_ZH": "x",
    "COZE_WEB_SUMMARY_ID_EN": "x",
    "COZE_FILE_SUMMARY_ID_ZH": "x",
    "COZE_FILE_SUMMARY_ID_EN": "x",
    "ASSEMBLYAI_API_KEY": "x",
    "SERPAPI_KEY": "x",
    "DEEPSEEK_API_KEY": "x",
    "OPENROUTER_API_KEY": "x",
    "DAJIALA_KEY": "x",
    "DAJIALA_VERIFYCODE": "x",
    "AWS_ACCESS_KEY_ID": "x",
    "AWS_SECRET_ACCESS_KEY": "x",
    "USE_PROXY": "false",
}
os.environ.update(_TEST_ENV)

from app.services.openrouter_service import OpenRouterService


class BedrockSummaryConfigTest(unittest.TestCase):
    def test_uses_sonnet_5_5_in_us_west_2(self):
        self.assertEqual(OpenRouterService.BEDROCK_MODEL, "us.anthropic.claude-sonnet-5-5")
        self.assertEqual(OpenRouterService.BEDROCK_REGION, "us-west-2")
        self.assertEqual(OpenRouterService.BEDROCK_EFFORT, "medium")
        self.assertEqual(OpenRouterService.BEDROCK_MAX_TOKENS, 128000)


class BuildBedrockRequestTest(unittest.TestCase):
    def setUp(self):
        self.request = OpenRouterService.build_bedrock_request("PROMPT", "CONTENT")

    def test_has_no_temperature(self):
        # Sonnet 5.5 rejects `temperature` with a ValidationException.
        self.assertNotIn("temperature", self.request)

    def test_uses_adaptive_thinking_with_medium_effort(self):
        self.assertEqual(self.request["thinking"], {"type": "adaptive"})
        self.assertEqual(self.request["output_config"], {"effort": "medium"})

    def test_contains_prompt_and_content(self):
        self.assertEqual(self.request["anthropic_version"], "bedrock-2023-05-31")
        self.assertEqual(self.request["max_tokens"], 128000)
        message = self.request["messages"][0]
        self.assertEqual(message["role"], "user")
        self.assertIn("PROMPT", message["content"])
        self.assertIn("CONTENT", message["content"])


class ExtractBedrockTextTest(unittest.TestCase):
    def test_text_only(self):
        response = {"content": [{"type": "text", "text": "hello"}]}
        self.assertEqual(OpenRouterService.extract_bedrock_text(response), "hello")

    def test_thinking_block_before_text(self):
        response = {
            "content": [
                {"type": "thinking", "thinking": "", "signature": "sig"},
                {"type": "text", "text": "answer"},
            ]
        }
        self.assertEqual(OpenRouterService.extract_bedrock_text(response), "answer")

    def test_multiple_text_blocks_are_joined_in_order(self):
        response = {
            "content": [
                {"type": "text", "text": "part1"},
                {"type": "thinking", "thinking": "", "signature": "sig"},
                {"type": "text", "text": "part2"},
            ]
        }
        self.assertEqual(OpenRouterService.extract_bedrock_text(response), "part1part2")

    def test_raises_when_no_text_block(self):
        response = {"content": [{"type": "thinking", "thinking": "", "signature": "sig"}]}
        with self.assertRaises(ValueError):
            OpenRouterService.extract_bedrock_text(response)

    def test_raises_when_content_missing_or_empty(self):
        with self.assertRaises(ValueError):
            OpenRouterService.extract_bedrock_text({})
        with self.assertRaises(ValueError):
            OpenRouterService.extract_bedrock_text({"content": []})


if __name__ == "__main__":
    unittest.main()
