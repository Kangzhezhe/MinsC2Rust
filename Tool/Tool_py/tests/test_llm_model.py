import sys
import unittest
from pathlib import Path


TOOL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_ROOT))

from models.llm_model import (  # noqa: E402
    CONTEXT_LENGTH_EXCEEDED,
    DEFAULT_MAX_PROMPT_LENGTH,
    context_length_error_comment,
    generate_response,
)


class LlmModelTest(unittest.TestCase):
    def test_default_prompt_length_limit_is_large_deepseek_window(self):
        self.assertEqual(DEFAULT_MAX_PROMPT_LENGTH, 512000)

    def test_generate_response_context_limit_return_usage_includes_lengths(self):
        response = generate_response(
            "abcdef",
            llm_model="openai",
            max_prompt_length=5,
            return_usage=True,
        )

        self.assertEqual(response["content"], CONTEXT_LENGTH_EXCEEDED)
        self.assertEqual(
            response["error"],
            {
                "type": "context_length_exceeded",
                "prompt_chars": 6,
                "max_prompt_chars": 5,
                "over_by_chars": 1,
            },
        )

    def test_context_length_error_comment_includes_prompt_limit_and_over_by(self):
        comment = context_length_error_comment(
            prompt_chars=30007,
            max_prompt_chars=30000,
            stage="initial",
        )

        self.assertIn("// 上下文长度超过限制", comment)
        self.assertIn("stage=initial", comment)
        self.assertIn("prompt_chars=30007", comment)
        self.assertIn("max_prompt_chars=30000", comment)
        self.assertIn("over_by_chars=7", comment)
        self.assertIn("建议", comment)
        self.assertIn("[Params] max_prompt_chars", comment)
        self.assertIn("更换支持更长上下文的模型", comment)


if __name__ == "__main__":
    unittest.main()
