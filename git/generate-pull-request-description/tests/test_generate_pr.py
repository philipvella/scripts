import contextlib
import importlib.util
import io
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from openai import AuthenticationError, BadRequestError, NotFoundError, RateLimitError


class GenerateDescriptionErrorTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "generate_pr.py"
        spec = importlib.util.spec_from_file_location("generate_pr", path)
        self.module = importlib.util.module_from_spec(spec)
        with patch("sys.argv", [str(path), "test-key"]):
            spec.loader.exec_module(self.module)
        self.addCleanup(self.module.client.close)

    def test_title_requests_ai_generated_summary_from_diff(self):
        diff = (
            "diff --git a/checkout.py b/checkout.py\n"
            "--- a/checkout.py\n"
            "+++ b/checkout.py\n"
            "@@ -1 +1 @@\n"
            "-timeout = 5\n"
            "+timeout = 30\n"
        )
        description = (
            "chore(mlit-7): enhance market configuration\n"
            "- [x] Allow more time for checkout requests"
        )
        response = Mock(choices=[Mock(message=Mock(content=description))])
        stdout = io.StringIO()
        with patch.object(self.module, "ticket", "mlit-7"), \
                patch.object(self.module.client.chat.completions, "create", return_value=response) as create, \
                contextlib.redirect_stdout(stdout):
            self.module.generate_description(diff)

        prompt = create.call_args.kwargs["messages"][0]["content"]
        self.assertIn("PR title starting with 'chore(mlit-7): '", prompt)
        self.assertIn("summary you generate from the actual diff", prompt)
        self.assertIn("not a placeholder", prompt)
        self.assertNotIn("chore(mlit-7): DYNAMIC SUMMARY", prompt)
        self.assertIn("'- [x] '", prompt)
        self.assertTrue(prompt.endswith(diff))
        self.assertEqual(
            stdout.getvalue(),
            "# [chore(mlit-7): enhance market configuration]"
            "(https://kingmakers.atlassian.net/browse/MLIT-7)\n"
            "- [x] Allow more time for checkout requests\n",
        )

    def test_api_errors_include_diagnostics_and_recovery_guidance(self):
        cases = [
            (NotFoundError, 404, {"code": "model_not_found"},
             "not found or not accessible", "--model <enabled-model>"),
            (NotFoundError, 404, {"error": {"code": "model_not_found"}},
             "not found or not accessible", "--model <enabled-model>"),
            (BadRequestError, 400, {"code": "model_not_found"},
             "not found or not accessible", "--model <enabled-model>"),
            (NotFoundError, 404, None,
             "OpenAI API error", "verify OPENAI_BASE_URL"),
            (RateLimitError, 429, {"code": "insufficient_quota"},
             "quota exceeded", "Check billing/credits"),
            (RateLimitError, 429, {"code": "rate_limit_exceeded"},
             "Rate limited", "Retry shortly"),
            (AuthenticationError, 401, {"code": "invalid_api_key"},
             "authentication failed", "Verify OPENAI_API_KEY"),
            (BadRequestError, 400, {"code": "invalid_request"},
             "Invalid request", "Check the provider message"),
        ]
        for error_type, status, body, summary, guidance in cases:
            with self.subTest(status=status, body=body):
                request = httpx.Request("POST", "https://custom.example/v1/chat/completions")
                response = httpx.Response(
                    status, request=request, headers={"x-request-id": "req-test"}
                )
                error = error_type("Provider explanation", response=response, body=body)
                stderr = io.StringIO()
                stdout = io.StringIO()
                with patch.dict("os.environ", {"OPENAI_MODEL": "test-model"}), \
                        patch.object(self.module.client.chat.completions, "create", side_effect=error), \
                        contextlib.redirect_stderr(stderr), \
                        contextlib.redirect_stdout(stdout):
                    with self.assertRaises(SystemExit) as raised:
                        self.module.generate_description("example diff")
                self.assertEqual(raised.exception.code, 1)
                self.assertEqual(stdout.getvalue(), "")
                output = stderr.getvalue()
                for expected in (
                    summary, guidance, f"Status: {status}",
                    f"URL: {request.url}", "Model: test-model",
                    "Provider message: Provider explanation", "Request ID: req-test",
                ):
                    self.assertIn(expected, output)
                code = self.module._error_code_from_exception(error)
                if code:
                    self.assertIn(f"Error code: {code}", output)


if __name__ == "__main__":
    unittest.main()
