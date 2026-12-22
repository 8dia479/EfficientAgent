from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from efficientagent.cli import _prompt_interaction, _session_store, main
from efficientagent.interactions import (
    InteractionManager,
    InteractionPendingError,
    InteractionRequest,
)
from efficientagent.models import Message, Usage
from efficientagent.storage import SessionStore


class CLITests(unittest.TestCase):
    def _add_pending_question(self, project: Path) -> tuple[SessionStore, str]:
        store = _session_store(project)
        store.save_checkpoint(
            session_id="cli-session",
            project_root=project,
            task="wait for user",
            model="test",
            status="waiting_for_user",
            call_count=1,
            usage={},
            messages=[Message("user", "wait for user")],
        )
        manager = InteractionManager(store)
        with self.assertRaises(InteractionPendingError):
            manager.ask(
                {"question": "Continue?", "choices": ["yes", "no"]},
                {"session_id": "cli-session", "tool_call_id": "ask-1"},
            )
        interaction_id = store.list_interactions(status="pending")[0]["id"]
        return store, interaction_id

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

    def test_pending_interactions_are_listed_and_cli_prompt_returns_choices(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            store, interaction_id = self._add_pending_question(project)
            store.close()

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = main(["--project", str(project), "interactions"])
            self.assertEqual(status, 0)
            self.assertIn(interaction_id, output.getvalue())
            self.assertIn("Continue?", output.getvalue())
            self.assertIn("1. yes", output.getvalue())

            request = InteractionRequest(
                id=interaction_id,
                session_id="cli-session",
                tool_call_id="ask-1",
                kind="question",
                question="Choose",
                choices=("yes", "no"),
                selection="single",
                allow_free_text=False,
                allow_cancel=True,
                status="pending",
            )
            with patch("builtins.input", return_value="2"):
                answer = _prompt_interaction(request)
            self.assertEqual(answer, {"choices": ["no"]})

    def test_cli_managed_terminal_start_read_and_stop_are_approved(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            approvals: list[tuple[str, dict]] = []

            def approve(operation: str, details: object) -> bool:
                approvals.append((operation, dict(details)))  # type: ignore[arg-type]
                return True

            output = io.StringIO()
            with (
                patch("efficientagent.cli._approval", side_effect=approve),
                contextlib.redirect_stdout(output),
            ):
                status = main(
                    [
                        "--project",
                        str(project),
                        "terminal-start",
                        "--timeout-seconds",
                        "20",
                        "--",
                        sys.executable,
                        "-c",
                        "import time; print('CLI_READY', flush=True); time.sleep(20)",
                    ]
                )
            self.assertEqual(status, 0)
            started = json.loads(output.getvalue())
            terminal_id = started["terminal_id"]
            self.assertEqual(approvals[0][0], "terminal_start")
            self.assertNotIn("token", str(approvals[0][1]).lower())

            read_output = io.StringIO()
            with contextlib.redirect_stdout(read_output):
                status = main(["--project", str(project), "terminal-read", terminal_id])
            self.assertEqual(status, 0)
            payload = json.loads(read_output.getvalue())
            deadline = time.monotonic() + 2
            while (
                "CLI_READY" not in payload.get("stdout", {}).get("text", "")
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
                read_output = io.StringIO()
                with contextlib.redirect_stdout(read_output):
                    status = main(
                        ["--project", str(project), "terminal-read", terminal_id]
                    )
                payload = json.loads(read_output.getvalue())
            self.assertIn("UNTRUSTED TERMINAL OUTPUT", payload["trust_notice"])
            self.assertIn("CLI_READY", payload["stdout"]["text"])

            with (
                patch("efficientagent.cli._approval", side_effect=approve),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                status = main(["--project", str(project), "terminal-stop", terminal_id])
            self.assertEqual(status, 0)
            self.assertEqual(approvals[-1][0], "terminal_stop")
            time.sleep(0.3)

    def test_respond_persists_answer_then_resumes_without_live_provider(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            store, interaction_id = self._add_pending_question(project)
            store.close()
            resumed: list[str] = []

            class FakeRuntime:
                tools = SimpleNamespace(close=lambda: None)

                def resume(self, session_id: str):
                    resumed.append(session_id)
                    return SimpleNamespace(
                        text="completed from saved response",
                        status="completed",
                        session_id=session_id,
                        model_calls=2,
                        usage=Usage(),
                    )

            class FakeMCP:
                def close(self) -> None:
                    return

            def build_runtime(_project, _config, _approve):
                return (
                    FakeRuntime(),
                    SessionStore(project / ".efficientagent" / "sessions.sqlite3"),
                    FakeMCP(),
                )

            output = io.StringIO()
            with (
                patch("efficientagent.cli._build_runtime", side_effect=build_runtime),
                contextlib.redirect_stdout(output),
            ):
                status = main(
                    [
                        "--project",
                        str(project),
                        "respond",
                        interaction_id,
                        "--choice",
                        "2",
                    ]
                )
            self.assertEqual(status, 0)
            self.assertEqual(resumed, ["cli-session"])
            self.assertIn("completed from saved response", output.getvalue())
            read_store = SessionStore(project / ".efficientagent" / "sessions.sqlite3")
            self.assertEqual(
                read_store.load_interaction(interaction_id)["response"],
                {"choices": ["no"]},
            )
            read_store.close()


if __name__ == "__main__":
    unittest.main()
