import os
import sys
import unittest
from pathlib import Path
from unittest import mock


TOOL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_ROOT))

from models.openai_model import get_response_openai  # noqa: E402


class OpenAIModelTest(unittest.TestCase):
    def test_local_overload_preserves_retry_after_and_request_id(self):
        import requests
        response = mock.Mock()
        response.status_code = 429
        response.headers = {"Retry-After": "17", "X-Request-ID": "test-request"}
        response.json.return_value = {"error": {"code": "account_interval", "type": "rate_limit_error", "message": "wait"}}
        response.raise_for_status.side_effect = requests.HTTPError("429", response=response)
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test"}), mock.patch("models.openai_model.requests.post", return_value=response):
            result = get_response_openai("test", return_usage=True)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["error"]["http_status"], 429)
        self.assertEqual(result["error"]["retry_after_seconds"], 17)
        self.assertEqual(result["error"]["request_id"], "test-request")
        self.assertTrue(result["error"]["retryable"])


    def test_get_response_openai_passes_http_timeout(self):
        fake_response = mock.Mock()
        fake_response.raise_for_status.return_value = None
        fake_response.json.return_value = {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }

        with mock.patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "test-key",
                "OPENAI_API_BASE": "https://example.test/v1",
                "OPENAI_MODEL_NAME": "test-model",
            },
            clear=False,
        ), mock.patch("models.openai_model.requests.post", return_value=fake_response) as post:
            response = get_response_openai("hello", return_usage=True, timeout_seconds=12)

        self.assertEqual(response["content"], "ok")
        self.assertEqual(post.call_args.kwargs["timeout"], 12)

    def test_get_response_openai_returns_explicit_timeout_error(self):
        with mock.patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "test-key",
                "OPENAI_API_BASE": "https://example.test/v1",
                "OPENAI_MODEL_NAME": "test-model",
            },
            clear=False,
        ), mock.patch(
            "models.openai_model.requests.post",
            side_effect=__import__("requests").exceptions.Timeout("read timed out"),
        ):
            response = get_response_openai("hello", timeout_seconds=12)

        self.assertEqual(response, "请求超时: HTTP 请求超过 12 秒未返回")

    def test_get_response_openai_reports_missing_content_shape(self):
        fake_response = mock.Mock()
        fake_response.raise_for_status.return_value = None
        fake_response.json.return_value = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [{"id": "call_1"}],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }

        with mock.patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "test-key",
                "OPENAI_API_BASE": "https://example.test/v1",
                "OPENAI_MODEL_NAME": "test-model",
            },
            clear=False,
        ), mock.patch("models.openai_model.requests.post", return_value=fake_response):
            response = get_response_openai("hello")

        self.assertIn("模型响应缺少文本 content", response)
        self.assertIn("finish_reason=tool_calls", response)
        self.assertIn("message_fields=role,tool_calls", response)


if __name__ == "__main__":
    unittest.main()
