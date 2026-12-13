from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nexuscode.models import ToolCall
from nexuscode.tools import ToolEngine


class ToolEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "one.txt").write_text("hello world", encoding="utf-8")
        (self.root / "two.txt").write_text("another file", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_rejects_paths_outside_workspace(self):
        engine = ToolEngine(self.root)
        outside = self.root.parent / "outside-secret.txt"
        outside.write_text("secret", encoding="utf-8")
        try:
            result = engine.execute_one(
                ToolCall("read", "read_file", {"path": str(outside)})
            )
            self.assertTrue(result.is_error)
            self.assertIn("outside", result.content)
        finally:
            outside.unlink(missing_ok=True)

    def test_blocks_git_private_agent_state_and_secret_files(self):
        engine = ToolEngine(self.root)
        (self.root / ".env").write_text("NEXUSCODE_API_KEY=secret", encoding="utf-8")
        (self.root / ".env.example").write_text("KEY=placeholder", encoding="utf-8")
        for name, path in (
            ("git", ".git/config"),
            ("state", ".nexuscode/config.toml"),
            ("env", ".env"),
        ):
            result = engine.execute_one(ToolCall(name, "read_file", {"path": path}))
            self.assertTrue(result.is_error)
        listed = engine.execute_one(ToolCall("list", "list_files", {}))
        self.assertNotIn(".env\n", listed.content)
        self.assertIn(".env.example", listed.content)

    def test_write_requires_approval_and_writes_atomically_when_allowed(self):
        denied = ToolEngine(self.root)
        result = denied.execute_one(
            ToolCall("write-denied", "write_file", {"path": "new.txt", "content": "x"})
        )
        self.assertTrue(result.is_error)
        self.assertFalse((self.root / "new.txt").exists())

        allowed = ToolEngine(
            self.root,
            approval_callback=lambda operation, details: operation == "write_file",
        )
        result = allowed.execute_one(
            ToolCall("write-allowed", "write_file", {"path": "new.txt", "content": "x"})
        )
        self.assertFalse(result.is_error)
        self.assertEqual((self.root / "new.txt").read_text(encoding="utf-8"), "x")

    def test_exact_duplicate_read_calls_execute_once_and_keep_order(self):
        engine = ToolEngine(self.root)
        calls = (
            ToolCall("a", "read_file", {"path": "one.txt"}),
            ToolCall("b", "read_file", {"path": "two.txt"}),
            ToolCall("c", "read_file", {"path": "one.txt"}),
        )
        results = engine.execute_batch(calls)
        self.assertEqual([item.call_id for item in results], ["a", "b", "c"])
        self.assertIn("hello world", results[0].content)
        self.assertIn("another file", results[1].content)
        self.assertIn("Duplicate of tool call a", results[2].content)

    def test_command_requires_approval_and_uses_argv(self):
        denied = ToolEngine(self.root)
        result = denied.execute_one(
            ToolCall(
                "cmd-denied",
                "run_command",
                {"command": ["python3", "-c", "print('x')"]},
            )
        )
        self.assertTrue(result.is_error)
        allowed = ToolEngine(self.root, approval_callback=lambda *_: True)
        result = allowed.execute_one(
            ToolCall(
                "cmd-allowed",
                "run_command",
                {"command": ["python3", "-c", "print('safe')"]},
            )
        )
        self.assertFalse(result.is_error)
        self.assertIn("exit_code=0", result.content)
        self.assertIn("safe", result.content)

    def test_command_timeout_terminates_process(self):
        engine = ToolEngine(
            self.root,
            approval_callback=lambda *_: True,
            command_timeout_seconds=1,
        )
        result = engine.execute_one(
            ToolCall(
                "cmd-timeout",
                "run_command",
                {
                    "command": ["python3", "-c", "import time; time.sleep(5)"],
                    "timeout": 1,
                },
            )
        )
        self.assertFalse(result.is_error)
        self.assertIn("Command timed out after 1s", result.content)

    def test_command_output_is_bounded(self):
        engine = ToolEngine(
            self.root,
            approval_callback=lambda *_: True,
            max_command_output_bytes=1024,
            max_tool_result_chars=4000,
        )
        result = engine.execute_one(
            ToolCall(
                "cmd-large",
                "run_command",
                {"command": ["python3", "-c", "print('x' * 50000)"]},
            )
        )
        self.assertFalse(result.is_error)
        self.assertIn("command output truncated", result.content)
        self.assertLess(len(result.content), 5000)


if __name__ == "__main__":
    unittest.main()
