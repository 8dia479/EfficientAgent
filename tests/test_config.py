from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nexuscode.config import load_config
from nexuscode.errors import ConfigurationError


class ConfigTests(unittest.TestCase):
    def test_reads_toml_and_resolves_secret_only_from_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config_dir = root / ".nexuscode"
            config_dir.mkdir()
            (config_dir / "config.toml").write_text(
                '[provider]\nbase_url = "https://api.example/v1"\n'
                'api_key_env = "UNIT_TEST_SECRET"\nmodel = "nim-test"\n'
                "context_window = 16000\nmax_output_tokens = 2000\n"
                "[agent]\nmax_model_calls = 10\nmax_context_chars = 40000\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"UNIT_TEST_SECRET": "do-not-store"}):
                config = load_config(root)
                self.assertEqual(config.provider.model, "nim-test")
                self.assertEqual(config.provider.api_key(), "do-not-store")
                self.assertEqual(config.agent.max_model_calls, 10)
                self.assertEqual(config.config_path, config_dir / "config.toml")
                self.assertFalse(hasattr(config.provider, "api_key_value"))

    def test_prefers_efficientagent_config_and_uses_canonical_api_key_name(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            current_dir = root / ".efficientagent"
            legacy_dir = root / ".nexuscode"
            current_dir.mkdir()
            legacy_dir.mkdir()
            (current_dir / "config.toml").write_text(
                '[provider]\nmodel = "current-model"\n', encoding="utf-8"
            )
            (legacy_dir / "config.toml").write_text(
                '[provider]\nmodel = "legacy-model"\n', encoding="utf-8"
            )
            config = load_config(root)
            self.assertEqual(config.provider.model, "current-model")
            self.assertEqual(config.provider.api_key_env, "EFFICIENTAGENT_API_KEY")
            self.assertEqual(config.config_path, current_dir / "config.toml")
            with patch.dict(
                os.environ, {"NEXUSCODE_API_KEY": "legacy-secret"}, clear=True
            ):
                self.assertEqual(config.provider.api_key(), "legacy-secret")

    def test_loads_mcp_argv_and_environment_variable_references(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config_dir = root / ".nexuscode"
            config_dir.mkdir()
            (config_dir / "config.toml").write_text(
                '[mcp_servers.demo]\ncommand = ["python3", "-m", "demo_server"]\n'
                'cwd = "."\ntimeout_seconds = 12\n'
                'env_vars = { API_TOKEN = "HOST_MCP_TOKEN" }\n',
                encoding="utf-8",
            )
            config = load_config(root)
            self.assertEqual(config.mcp_servers[0].name, "demo")
            self.assertEqual(
                config.mcp_servers[0].command, ("python3", "-m", "demo_server")
            )
            self.assertEqual(
                config.mcp_servers[0].env_vars["API_TOKEN"], "HOST_MCP_TOKEN"
            )
            self.assertEqual(config.mcp_servers[0].timeout_seconds, 12.0)

    def test_loads_loopback_mcp_http_and_rejects_unencrypted_remote(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config_dir = root / ".nexuscode"
            config_dir.mkdir()
            config_file = config_dir / "config.toml"
            config_file.write_text(
                '[mcp_servers.http_demo]\ntransport = "http"\n'
                'url = "http://127.0.0.1:8080/mcp"\n'
                'headers_env = { Authorization = "MCP_HTTP_AUTH" }\n',
                encoding="utf-8",
            )
            config = load_config(root)
            self.assertEqual(config.mcp_servers[0].transport, "http")
            self.assertEqual(
                config.mcp_servers[0].headers_env["Authorization"], "MCP_HTTP_AUTH"
            )

            config_file.write_text(
                '[mcp_servers.remote]\ntransport = "http"\n'
                'url = "http://example.invalid/mcp"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigurationError):
                load_config(root)

    def test_loads_queue_aware_scheduler_configuration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config_dir = root / ".efficientagent"
            config_dir.mkdir()
            (config_dir / "config.toml").write_text(
                "[agent]\nmax_concurrency = 4\nmax_pending_requests = 8\n"
                "queue_timeout_seconds = 45\nadaptive_concurrency = false\n"
                "adaptive_success_threshold = 5\nmin_call_interval_seconds = 0.1\n",
                encoding="utf-8",
            )
            config = load_config(root)
            self.assertEqual(config.agent.max_concurrency, 4)
            self.assertEqual(config.agent.max_pending_requests, 8)
            self.assertEqual(config.agent.queue_timeout_seconds, 45.0)
            self.assertFalse(config.agent.adaptive_concurrency)
            self.assertEqual(config.agent.adaptive_success_threshold, 5)
            self.assertEqual(config.agent.min_call_interval_seconds, 0.1)

    def test_rejects_invalid_scheduler_configuration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config_dir = root / ".efficientagent"
            config_dir.mkdir()
            (config_dir / "config.toml").write_text(
                "[agent]\nmax_pending_requests = -1\n", encoding="utf-8"
            )
            with self.assertRaises(ConfigurationError):
                load_config(root)

    def test_rejects_output_budget_that_exceeds_context_window(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config_dir = root / ".nexuscode"
            config_dir.mkdir()
            (config_dir / "config.toml").write_text(
                "[provider]\ncontext_window = 1024\nmax_output_tokens = 1024\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigurationError):
                load_config(root)


if __name__ == "__main__":
    unittest.main()
