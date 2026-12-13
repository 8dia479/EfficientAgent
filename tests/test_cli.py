from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from nexuscode.cli import main

from efficientagent.cli import _session_store


class CLITests(unittest.TestCase):
    def test_mcp_list_shows_configured_server_without_echoing_arguments(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            state = project / ".nexuscode"
            state.mkdir()
            (state / "config.toml").write_text(
                '[mcp_servers.local]\ncommand = ["python3", "-c", "secret-argument"]\n\n'
                '[mcp_servers.remote]\ntransport = "http"\n'
                'url = "https://example.invalid/private/mcp"\n'
                'headers_env = { Authorization = "MCP_PRIVATE_AUTH" }\n',
                encoding="utf-8",
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = main(["--project", str(project), "mcp"])
            self.assertEqual(status, 0)
            self.assertIn("local\tconfigured\tpython3\t2 args", output.getvalue())
            self.assertIn(
                "remote\tconfigured\thttp\texample.invalid", output.getvalue()
            )
            self.assertNotIn("secret-argument", output.getvalue())
            self.assertNotIn("private/mcp", output.getvalue())
            self.assertNotIn("MCP_PRIVATE_AUTH", output.getvalue())

    def test_session_store_prefers_new_state_and_preserves_legacy_sessions(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            legacy = project / ".nexuscode"
            legacy.mkdir()
            store = _session_store(project)
            self.assertTrue(store.path.endswith(".nexuscode/sessions.sqlite3"))
            store.close()

            current = project / ".efficientagent"
            current.mkdir()
            store = _session_store(project)
            self.assertTrue(store.path.endswith(".efficientagent/sessions.sqlite3"))
            store.close()


if __name__ == "__main__":
    unittest.main()
