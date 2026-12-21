from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from nexuscode.config import ProviderConfig
from nexuscode.errors import ConfigurationError, ProviderError
from nexuscode.models import Message, ModelRequest, ToolDefinition
from nexuscode.providers.openai_compatible import OpenAICompatibleProvider


class ProviderTests(unittest.TestCase):
    def test_serializes_tools_and_parses_multiple_tool_calls(self):
        provider = OpenAICompatibleProvider(
            ProviderConfig(base_url="https://example.invalid/v1", model="unit-model")
        )
        request = ModelRequest(
            messages=(Message("user", "inspect"),),
            tools=(ToolDefinition("read_file", "read", {"type": "object"}),),
        )
        payload = provider._payload(request)
        self.assertEqual(payload["tools"][0]["function"]["name"], "read_file")
        result = provider._parse_response(
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "a",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": '{"path":"a.txt"}',
                                    },
                                },
                                {
                                    "id": "b",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": {"path": "b.txt"},
                                    },
                                },
                            ],
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 9,
                    "completion_tokens": 3,
                    "total_tokens": 12,
                },
            }
        )
        self.assertEqual(len(result.tool_calls), 2)
        self.assertEqual(result.tool_calls[1].arguments["path"], "b.txt")
        self.assertEqual(result.usage.total_tokens, 12)

    def test_local_http_contract_posts_request_and_reads_response(self):
        captured = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                captured["path"] = self.path
                captured["authorization"] = self.headers.get("Authorization")
                captured["payload"] = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                body = json.dumps(
                    {
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"content": "local response"},
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 2,
                            "completion_tokens": 3,
                            "total_tokens": 5,
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict("os.environ", {"UNIT_TEST_PROVIDER_KEY": "local-secret"}):
                provider = OpenAICompatibleProvider(
                    ProviderConfig(
                        base_url=f"http://127.0.0.1:{server.server_port}/v1",
                        api_key_env="UNIT_TEST_PROVIDER_KEY",
                        model="unit-model",
                    )
                )
                response = provider.complete(
                    ModelRequest(messages=(Message("user", "hello"),))
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(captured["path"], "/v1/chat/completions")
        self.assertEqual(captured["authorization"], "Bearer local-secret")
        self.assertEqual(captured["payload"]["model"], "unit-model")
        self.assertEqual(response.content, "local response")
        self.assertEqual(response.usage.total_tokens, 5)

    def test_api_key_requires_tls_for_non_loopback_endpoints(self):
        with (
            patch.dict("os.environ", {"UNIT_TEST_PROVIDER_KEY": "local-secret"}),
            self.assertRaises(ConfigurationError),
        ):
            OpenAICompatibleProvider(
                ProviderConfig(
                    base_url="http://example.invalid/v1",
                    api_key_env="UNIT_TEST_PROVIDER_KEY",
                    model="unit-model",
                )
            )

    def test_invalid_endpoint_and_response_are_rejected(self):
        with self.assertRaises(ConfigurationError):
            OpenAICompatibleProvider(ProviderConfig(base_url="not a url", model="x"))
        with self.assertRaises(ProviderError):
            OpenAICompatibleProvider._parse_response({"choices": []})

    def test_invalid_or_negative_provider_usage_is_rejected(self):
        base = {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}
        for usage in (
            {"prompt_tokens": "not-a-number"},
            {"completion_tokens": -1},
            {"total_tokens": float("inf")},
        ):
            with self.subTest(usage=usage), self.assertRaises(ProviderError):
                OpenAICompatibleProvider._parse_response({**base, "usage": usage})

    def test_retry_after_and_rate_limit_headers_are_used(self):
        captured = {"calls": 0}
        success_body = json.dumps(
            {
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 1,
                    "total_tokens": 4,
                },
            }
        ).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                captured["calls"] += 1
                if captured["calls"] == 1:
                    body = b'{"error":"try later"}'
                    self.send_response(429)
                    self.send_header("Retry-After", "0.02")
                else:
                    body = success_body
                    self.send_response(200)
                    self.send_header("X-RateLimit-Limit-Requests", "10")
                    self.send_header("X-RateLimit-Remaining-Requests", "4")
                    self.send_header("X-RateLimit-Reset-Requests", "2s")
                    self.send_header("X-Request-Id", "request-local-123")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            provider = OpenAICompatibleProvider(
                ProviderConfig(
                    base_url=f"http://127.0.0.1:{server.server_port}/v1",
                    model="unit-model",
                    max_retries=1,
                    retry_base_seconds=0,
                )
            )
            with patch(
                "efficientagent.providers.openai_compatible.random.uniform",
                return_value=0,
            ):
                response = provider.complete(
                    ModelRequest(messages=(Message("user", "retry"),))
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.assertEqual(captured["calls"], 2)
        self.assertEqual(response.content, "ok")
        self.assertEqual(response.provider_metadata["retry_count"], 1)
        self.assertEqual(response.provider_metadata["rate_limit_remaining_requests"], 4)
        self.assertEqual(response.provider_metadata["rate_limit_reset_seconds"], 2)
        self.assertEqual(response.provider_metadata["request_id"], "request-local-123")

    def test_retry_after_http_date_and_error_metadata(self):
        target = time.time() + 4
        from email.utils import formatdate

        date_header = formatdate(target, usegmt=True)
        remaining = OpenAICompatibleProvider._parse_retry_after(date_header)
        self.assertIsNotNone(remaining)
        self.assertGreaterEqual(remaining or 0, 2.5)
        self.assertLessEqual(remaining or 10, 4.1)
        self.assertEqual(OpenAICompatibleProvider._parse_reset("1500ms"), 1.5)


if __name__ == "__main__":
    unittest.main()
