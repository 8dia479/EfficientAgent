from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from efficientagent.errors import ToolExecutionError
from efficientagent.models import ToolCall
from efficientagent.storage import SessionStore
from efficientagent.terminal import (
    ManagedTerminalManager,
    redact_argv_for_approval,
    safe_command_environment,
    validate_argv,
)
from efficientagent.tools import ToolEngine


class TerminalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = SessionStore(":memory:")
        self.session_id = "terminal-test-session"
        self.store.save_checkpoint(
            session_id=self.session_id,
            project_root=self.root,
            task="managed terminal tests",
            model="test",
            status="running",
            call_count=0,
            usage={},
            messages=[],
        )
        self.manager = ManagedTerminalManager(self.root, store=self.store)

    def tearDown(self) -> None:
        for item in self.store.list_terminal_sessions(
            agent_session_id=self.session_id, status="running", limit=100
        ):
            try:
                self.manager.stop(item["terminal_id"], grace_seconds=0.1)
            except ToolExecutionError:
                pass
        self.store.close()
        self.temporary.cleanup()

    def _read_until(
        self,
        terminal_id: str,
        expected: str,
        *,
        timeout: float = 4.0,
        stdout_offset: int = 0,
        stderr_offset: int = 0,
    ) -> tuple[dict, str, str]:
        stdout = ""
        stderr = ""
        state: dict = {}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.manager.read(
                terminal_id,
                owner_session_id=self.session_id,
                stdout_offset=stdout_offset,
                stderr_offset=stderr_offset,
                max_bytes=3000,
            )
            stdout += state["stdout"]["text"]
            stderr += state["stderr"]["text"]
            stdout_offset = state["stdout"]["next_offset"]
            stderr_offset = state["stderr"]["next_offset"]
            if expected in stdout or expected in stderr:
                return state, stdout, stderr
            time.sleep(0.03)
        self.fail(f"did not receive {expected!r}; stdout={stdout!r}, stderr={stderr!r}")

    def test_environment_scrubs_bare_and_prefixed_credentials(self):
        result = safe_command_environment(
            {
                "HOME": "/home/test",
                "PATH": "/usr/bin",
                "TOKEN": "bare-secret",
                "GITHUB_TOKEN": "prefixed-secret",
                "AWS_ACCESS_KEY_ID": "key-secret",
                "PASSWORD": "password-secret",
                "NORMAL_VALUE": "okay",
                "BAD\0NAME": "ignored",
                "NON_STRING": 2,  # type: ignore[dict-item]
            }
        )
        self.assertEqual(
            result, {"HOME": "/home/test", "PATH": "/usr/bin", "NORMAL_VALUE": "okay"}
        )

    def test_approval_argv_redacts_environment_headers_and_url_secrets(self):
        result = redact_argv_for_approval(
            [
                "curl",
                "--header",
                "Authorization: Bearer header-secret",
                "TOKEN=environment-secret",
                "https://user:password@example.org/callback?code=oauth-secret&item=1",
            ]
        )
        rendered = " ".join(result)
        for secret in (
            "header-secret",
            "environment-secret",
            "password",
            "oauth-secret",
            "user:",
        ):
            self.assertNotIn(secret, rendered)
        self.assertIn("item=1", rendered)

    def test_argv_validation_rejects_shell_strings_and_unbounded_input(self):
        with self.assertRaises(ToolExecutionError):
            validate_argv("echo hello")  # type: ignore[arg-type]
        with self.assertRaises(ToolExecutionError):
            validate_argv(["echo", "x" * 5000])
        self.assertEqual(validate_argv(["printf", "a b"]), ("printf", "a b"))

    def test_command_runs_without_shell_and_bounds_output(self):
        output = self.manager.run_command(
            [
                sys.executable,
                "-c",
                "print('stdout'); print('stderr', file=__import__('sys').stderr)",
            ],
            timeout_seconds=3,
        )
        self.assertIn("exit_code=0", output)
        self.assertIn("stdout", output)
        self.assertIn("stderr", output)
        bounded = ManagedTerminalManager(
            self.root, store=self.store, max_command_output_bytes=1024
        ).run_command([sys.executable, "-c", "print('x' * 20000)"], timeout_seconds=3)
        self.assertIn("command output truncated", bounded)
        self.assertLess(len(bounded), 5000)

    def test_command_timeout_terminates_process_group(self):
        output = self.manager.run_command(
            [
                sys.executable,
                "-c",
                "import time; print('started', flush=True); time.sleep(10)",
            ],
            timeout_seconds=0.2,
        )
        self.assertIn("Command timed out after 0.2s", output)
        self.assertIn("started", output)

    def test_pipe_session_separates_streams_writes_and_persists_status(self):
        command = [
            sys.executable,
            "-c",
            (
                "import sys; print('READY', flush=True); value=sys.stdin.readline().strip(); "
                "print('received:'+value, flush=True); print('problem', file=sys.stderr, flush=True)"
            ),
        ]
        started = self.manager.start(
            command,
            owner_session_id=self.session_id,
            tool_call_id="call-pipe",
            use_pty=False,
            timeout_seconds=20,
        )
        terminal_id = started["terminal_id"]
        state, stdout, _ = self._read_until(terminal_id, "READY")
        self.assertIn("READY", stdout)
        self.assertFalse(state["streams_merged"])
        self.manager.write(
            terminal_id,
            "safe-input",
            owner_session_id=self.session_id,
            append_newline=True,
        )
        state, stdout, stderr = self._read_until(
            terminal_id,
            "received:safe-input",
            stdout_offset=state["stdout"]["next_offset"],
            stderr_offset=state["stderr"]["next_offset"],
        )
        self.assertIn("received:safe-input", stdout)
        self.assertIn("problem", stderr)
        self.assertEqual(state["stderr"]["text"], "problem\n")
        deadline = time.monotonic() + 3
        status = self.manager.status(terminal_id, owner_session_id=self.session_id)
        while status["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.03)
            status = self.manager.status(terminal_id, owner_session_id=self.session_id)
        self.assertEqual(status["status"], "exited")
        record = self.store.load_terminal_session(terminal_id)
        self.assertEqual(record["status"], "exited")
        self.assertEqual(record["exit_code"], 0)
        self.assertNotIn("safe-input", record["command_name"])
        self.assertEqual(
            self.manager.session_info(terminal_id, owner_session_id=self.session_id)[
                "status"
            ],
            "exited",
        )

    def test_pty_session_resizes_and_merges_output(self):
        command = [
            sys.executable,
            "-c",
            (
                "import sys; print('TTY='+str(sys.stdout.isatty()), flush=True); "
                "print('INPUT='+input(), flush=True)"
            ),
        ]
        started = self.manager.start(
            command,
            owner_session_id=self.session_id,
            tool_call_id="call-pty",
            use_pty=True,
            timeout_seconds=20,
        )
        terminal_id = started["terminal_id"]
        resized = self.manager.resize(
            terminal_id, owner_session_id=self.session_id, rows=40, columns=120
        )
        self.assertEqual((resized["rows"], resized["columns"]), (40, 120))
        state, stdout, _ = self._read_until(terminal_id, "TTY=True")
        self.assertTrue(state["streams_merged"])
        self.assertIn("TTY=True", stdout)
        self.manager.write(
            terminal_id,
            "pty-input",
            owner_session_id=self.session_id,
            append_newline=True,
        )
        _, remainder, _ = self._read_until(
            terminal_id,
            "INPUT=pty-input",
            stdout_offset=state["stdout"]["next_offset"],
        )
        self.assertIn("pty-input", remainder)
        self.assertIn("INPUT=pty-input", remainder)

    def test_stop_and_session_ownership(self):
        started = self.manager.start(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            owner_session_id=self.session_id,
            tool_call_id="call-stop",
            use_pty=False,
            timeout_seconds=30,
        )
        terminal_id = started["terminal_id"]
        with self.assertRaises(ToolExecutionError):
            self.manager.status(terminal_id, owner_session_id="another-session")
        stopped = self.manager.stop(
            terminal_id, owner_session_id=self.session_id, grace_seconds=0.1
        )
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(
            self.store.load_terminal_session(terminal_id)["status"], "stopped"
        )

    def test_tool_registration_requires_explicit_approval_and_redacts_arguments(self):
        no_approval = ToolEngine(self.root, session_store=self.store)
        denied = no_approval.execute_one(
            ToolCall(
                "terminal-denied",
                "terminal_start",
                {"command": [sys.executable, "-c", "print('x')"]},
            ),
            execution_context={"session_id": self.session_id},
        )
        self.assertTrue(denied.is_error)
        self.assertIn("requires explicit approval", denied.content)

        seen: list[dict] = []
        approved = ToolEngine(
            self.root,
            session_store=self.store,
            approval_callback=lambda _operation, details: (
                seen.append(dict(details)) or True
            ),
        )
        result = approved.execute_one(
            ToolCall(
                "terminal-approved",
                "terminal_start",
                {
                    "command": [
                        sys.executable,
                        "-c",
                        "print('approved')",
                        "--api-key=do-not-log",
                    ],
                    "timeout_seconds": 10,
                },
            ),
            execution_context={
                "session_id": self.session_id,
                "tool_call_id": "terminal-approved",
            },
        )
        self.assertFalse(result.is_error, result.content)
        self.assertIn("[redacted]", str(seen[0]))
        self.assertNotIn("do-not-log", str(seen[0]))
        terminal_id = json.loads(result.content)["terminal_id"]
        self.manager.stop(
            terminal_id, owner_session_id=self.session_id, grace_seconds=0.1
        )


if __name__ == "__main__":
    unittest.main()
