from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from efficientagent.context import ContextManager
from efficientagent.models import Message, ToolCall, ToolDefinition
from efficientagent.tools import ToolEngine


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

    def test_task_focused_tool_schemas_and_extension_discovery_reduce_input(self):
        engine = ToolEngine(self.root)
        engine.register_tool(
            ToolDefinition(
                "mcp__weather__forecast",
                "Retrieve a weather forecast for a named location from the weather MCP server.",
                {"type": "object", "properties": {"location": {"type": "string"}}},
            ),
            lambda _args: "forecast",
        )
        all_tools = engine.definitions()
        initial = engine.select_definitions("Read the project files", ())
        all_schema_tokens = ContextManager.estimate_tool_tokens(all_tools)
        selected_schema_tokens = ContextManager.estimate_tool_tokens(initial)
        initial_names = {tool.name for tool in initial}
        self.assertNotIn("browser_open", initial_names)
        self.assertNotIn("web_search", initial_names)
        self.assertNotIn("mcp__weather__forecast", initial_names)
        self.assertIn("read_file", initial_names)
        self.assertLess(selected_schema_tokens, all_schema_tokens)

        discovered = engine.execute_one(
            ToolCall(
                "discover-weather",
                "discover_tools",
                {"query": "weather forecast named location"},
            )
        )
        self.assertFalse(discovered.is_error, discovered.content)
        next_tools = engine.select_definitions(
            "Read the project files",
            [Message("tool", discovered.content, name="discover_tools")],
        )
        self.assertIn("mcp__weather__forecast", {tool.name for tool in next_tools})

    def test_tool_arguments_are_schema_validated_before_handler_runs(self):
        engine = ToolEngine(self.root)
        calls = []
        engine.register_tool(
            ToolDefinition(
                "typed_test",
                "typed test tool",
                {
                    "type": "object",
                    "properties": {"count": {"type": "integer", "minimum": 1}},
                    "required": ["count"],
                    "additionalProperties": False,
                },
            ),
            lambda args: calls.append(dict(args)) or "ran",
        )
        result = engine.execute_one(
            ToolCall("bad-schema", "typed_test", {"count": "3", "extra": True})
        )
        self.assertTrue(result.is_error)
        self.assertIn("expected integer", result.content)
        self.assertIn("additional property", result.content)
        self.assertEqual(calls, [])
        good = engine.execute_one(ToolCall("good-schema", "typed_test", {"count": 3}))
        self.assertFalse(good.is_error)
        self.assertEqual(calls, [{"count": 3}])

    def test_schema_refs_const_array_items_and_invalid_batch_arguments(self):
        engine = ToolEngine(self.root)
        calls = []
        engine.register_tool(
            ToolDefinition(
                "schema_refs",
                "schema reference test",
                {
                    "type": "object",
                    "properties": {
                        "mode": {"$ref": "#/$defs/mode"},
                        "items": {
                            "type": "array",
                            "items": {"type": "string"},
                            "uniqueItems": True,
                        },
                        "enabled": {"type": "boolean", "const": True},
                    },
                    "required": ["mode", "items", "enabled"],
                    "additionalProperties": False,
                    "$defs": {"mode": {"type": "string", "enum": ["fast", "safe"]}},
                },
            ),
            lambda args: calls.append(dict(args)) or "ok",
        )
        invalid = engine.execute_one(
            ToolCall(
                "bad-schema-ref",
                "schema_refs",
                {"mode": "fast", "items": ["same", "same"], "enabled": True},
            )
        )
        self.assertTrue(invalid.is_error)
        self.assertIn("unique", invalid.content)
        self.assertEqual(calls, [])
        bad_boolean = engine.execute_one(
            ToolCall(
                "bad-schema-const",
                "schema_refs",
                {"mode": "fast", "items": [], "enabled": 1},
            )
        )
        self.assertTrue(bad_boolean.is_error)
        self.assertEqual(calls, [])
        good = engine.execute_one(
            ToolCall(
                "good-schema-ref",
                "schema_refs",
                {"mode": "safe", "items": ["one", "two"], "enabled": True},
            )
        )
        self.assertFalse(good.is_error, good.content)
        self.assertEqual(len(calls), 1)

        malformed = engine.execute_batch(
            [ToolCall("not-an-object", "list_files", None)]  # type: ignore[arg-type]
        )
        self.assertEqual(len(malformed), 1)
        self.assertTrue(malformed[0].is_error)
        self.assertIn("JSON object", malformed[0].content)

    def test_edit_file_requires_hash_and_can_be_rolled_back(self):
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        original = (self.root / "one.txt").read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        read = engine.execute_one(
            ToolCall("read-before-edit", "read_file", {"path": "one.txt"})
        )
        self.assertIn(f"sha256={digest}", read.content)
        result = engine.execute_one(
            ToolCall(
                "edit-one",
                "edit_file",
                {
                    "path": "one.txt",
                    "old_text": "hello",
                    "new_text": "goodbye",
                    "expected_sha256": digest,
                },
            )
        )
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(
            (self.root / "one.txt").read_text(encoding="utf-8"), "goodbye world"
        )
        change_id = result.content.split("change_id=", 1)[1].split()[0]
        listed = engine.execute_one(ToolCall("history", "list_changes", {}))
        self.assertIn(change_id, listed.content)
        rollback = engine.execute_one(
            ToolCall("undo-edit", "rollback_change", {"change_id": change_id})
        )
        self.assertFalse(rollback.is_error, rollback.content)
        self.assertEqual((self.root / "one.txt").read_bytes(), original)

    def test_apply_patch_validates_hunk_context_and_records_change(self):
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        before = (self.root / "one.txt").read_bytes()
        result = engine.execute_one(
            ToolCall(
                "patch-one",
                "apply_patch",
                {
                    "path": "one.txt",
                    "expected_sha256": hashlib.sha256(before).hexdigest(),
                    "patch": (
                        "--- a/one.txt\n+++ b/one.txt\n"
                        "@@ -1 +1 @@\n-hello world\n\\ No newline at end of file\n+patched text\n\\ No newline at end of file\n"
                    ),
                },
            )
        )
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(
            (self.root / "one.txt").read_text(encoding="utf-8"), "patched text"
        )
        wrong_context = engine.execute_one(
            ToolCall(
                "patch-conflict",
                "apply_patch",
                {
                    "path": "one.txt",
                    "expected_sha256": hashlib.sha256(b"patched text").hexdigest(),
                    "patch": "@@ -1 +1 @@\n-not the file\n+bad\n",
                },
            )
        )
        self.assertTrue(wrong_context.is_error)
        self.assertIn("context does not match", wrong_context.content)
        wrong_output_range = engine.execute_one(
            ToolCall(
                "patch-output-range",
                "apply_patch",
                {
                    "path": "one.txt",
                    "expected_sha256": hashlib.sha256(b"patched text").hexdigest(),
                    "patch": "@@ -1 +9 @@\n-patched text\n+incorrect range\n",
                },
            )
        )
        self.assertTrue(wrong_output_range.is_error)
        self.assertIn("output line number", wrong_output_range.content)

    def test_search_move_delete_directory_and_rollback_tools(self):
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        created = engine.execute_one(
            ToolCall("mkdir", "create_directory", {"path": "nested"})
        )
        self.assertFalse(created.is_error, created.content)
        mkdir_id = created.content.split("change_id=", 1)[1]
        search = engine.execute_one(
            ToolCall("find-text-files", "search_files", {"pattern": "*.txt"})
        )
        self.assertFalse(search.is_error)
        self.assertIn("one.txt", search.content)
        expected = hashlib.sha256((self.root / "one.txt").read_bytes()).hexdigest()
        moved = engine.execute_one(
            ToolCall(
                "move-one",
                "move_file",
                {
                    "source": "one.txt",
                    "destination": "nested/moved.txt",
                    "expected_sha256": expected,
                },
            )
        )
        self.assertFalse(moved.is_error, moved.content)
        move_id = moved.content.split("change_id=", 1)[1].split()[0]
        self.assertFalse((self.root / "one.txt").exists())
        undone_move = engine.execute_one(
            ToolCall("undo-move", "rollback_change", {"change_id": move_id})
        )
        self.assertFalse(undone_move.is_error, undone_move.content)
        self.assertTrue((self.root / "one.txt").exists())

        deleted_hash = hashlib.sha256((self.root / "two.txt").read_bytes()).hexdigest()
        deleted = engine.execute_one(
            ToolCall(
                "delete-two",
                "delete_file",
                {"path": "two.txt", "expected_sha256": deleted_hash},
            )
        )
        self.assertFalse(deleted.is_error, deleted.content)
        delete_id = deleted.content.split("change_id=", 1)[1].split()[0]
        self.assertFalse((self.root / "two.txt").exists())
        restored = engine.execute_one(
            ToolCall("undo-delete", "rollback_change", {"change_id": delete_id})
        )
        self.assertFalse(restored.is_error, restored.content)
        self.assertEqual(
            (self.root / "two.txt").read_text(encoding="utf-8"), "another file"
        )
        undone_dir = engine.execute_one(
            ToolCall("undo-mkdir", "rollback_change", {"change_id": mkdir_id})
        )
        self.assertFalse(undone_dir.is_error, undone_dir.content)
        self.assertFalse((self.root / "nested").exists())

    def test_text_search_skips_non_regular_files_without_blocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("named pipes are not supported on this platform")
        os.mkfifo(self.root / "waiting.pipe")
        engine = ToolEngine(self.root)
        result = engine.execute_one(
            ToolCall("search-pipe", "search_text", {"query": "not present"})
        )
        self.assertFalse(result.is_error, result.content)
        self.assertIn("(no matches)", result.content)

    def test_mutation_refuses_symlinks_stale_hashes_and_rollback_conflicts(self):
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        link = self.root / "inside-link.txt"
        link.symlink_to(self.root / "one.txt")
        linked = engine.execute_one(
            ToolCall(
                "write-link", "write_file", {"path": "inside-link.txt", "content": "x"}
            )
        )
        self.assertTrue(linked.is_error)
        self.assertIn("symlinks", linked.content)
        stale = engine.execute_one(
            ToolCall(
                "edit-stale",
                "edit_file",
                {
                    "path": "one.txt",
                    "old_text": "hello",
                    "new_text": "bad",
                    "expected_sha256": "0" * 64,
                },
            )
        )
        self.assertTrue(stale.is_error)
        self.assertIn("SHA-256", stale.content)

        created = engine.execute_one(
            ToolCall("write-new", "write_file", {"path": "new.txt", "content": "first"})
        )
        self.assertFalse(created.is_error, created.content)
        change_id = created.content.split("change_id=", 1)[1].split()[0]
        (self.root / "new.txt").write_text("external edit", encoding="utf-8")
        rollback = engine.execute_one(
            ToolCall("undo-conflicted", "rollback_change", {"change_id": change_id})
        )
        self.assertTrue(rollback.is_error)
        self.assertIn("rollback conflict", rollback.content)
        self.assertEqual(
            (self.root / "new.txt").read_text(encoding="utf-8"), "external edit"
        )

    def test_mutations_refuse_parent_symlinks_and_duplicate_call_ids(self):
        engine = ToolEngine(
            self.root, approval_callback=lambda *_: self.fail("not approved")
        )
        outside = self.root.parent / f"{self.root.name}-outside"
        outside.mkdir()
        link = self.root / "linked-directory"
        try:
            link.symlink_to(outside, target_is_directory=True)
            result = engine.execute_one(
                ToolCall(
                    "parent-link",
                    "write_file",
                    {"path": "linked-directory/escaped.txt", "content": "x"},
                )
            )
            self.assertTrue(result.is_error)
            self.assertIn("symlinks", result.content)
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            link.unlink(missing_ok=True)
            outside.rmdir()

        duplicate = engine.execute_batch(
            [
                ToolCall(
                    "same-id", "write_file", {"path": "never.txt", "content": "a"}
                ),
                ToolCall(
                    "same-id", "write_file", {"path": "never.txt", "content": "b"}
                ),
            ]
        )
        self.assertEqual(len(duplicate), 2)
        self.assertTrue(all(result.is_error for result in duplicate))
        self.assertFalse((self.root / "never.txt").exists())

    def test_mutations_block_private_paths_and_secret_files(self):
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        blocked_paths = (
            ".git/config",
            ".efficientagent/changes/fake",
            ".nexuscode/config.toml",
            ".env",
            "id_rsa",
            ".ssh/known_hosts",
        )
        for index, path in enumerate(blocked_paths):
            with self.subTest(path=path):
                result = engine.execute_one(
                    ToolCall(
                        f"write-protected-{index}",
                        "write_file",
                        {"path": path, "content": "must not be written"},
                    )
                )
                self.assertTrue(result.is_error)
                self.assertFalse((self.root / path).exists())

    def test_write_file_requires_hash_and_detects_approval_time_conflicts(self):
        denied_overwrite = ToolEngine(
            self.root, approval_callback=lambda *_: self.fail("approval not expected")
        )
        missing_hash = denied_overwrite.execute_one(
            ToolCall(
                "overwrite-without-hash",
                "write_file",
                {"path": "one.txt", "content": "new content"},
            )
        )
        self.assertTrue(missing_hash.is_error)
        self.assertIn("expected_sha256 is required", missing_hash.content)
        self.assertEqual(
            (self.root / "one.txt").read_text(encoding="utf-8"), "hello world"
        )

        original_hash = hashlib.sha256((self.root / "one.txt").read_bytes()).hexdigest()

        def edit_during_approval(operation, _details):
            self.assertEqual(operation, "write_file")
            (self.root / "one.txt").write_text("external update", encoding="utf-8")
            return True

        conflicting = ToolEngine(self.root, approval_callback=edit_during_approval)
        result = conflicting.execute_one(
            ToolCall(
                "overwrite-stale",
                "write_file",
                {
                    "path": "one.txt",
                    "content": "agent update",
                    "expected_sha256": original_hash,
                },
            )
        )
        self.assertTrue(result.is_error)
        self.assertIn("changed during approval", result.content)
        self.assertEqual(
            (self.root / "one.txt").read_text(encoding="utf-8"), "external update"
        )

        def create_during_approval(operation, _details):
            self.assertEqual(operation, "write_file")
            (self.root / "race.txt").write_text("external creator", encoding="utf-8")
            return True

        create_race = ToolEngine(self.root, approval_callback=create_during_approval)
        result = create_race.execute_one(
            ToolCall(
                "create-race",
                "write_file",
                {"path": "race.txt", "content": "agent creator"},
            )
        )
        self.assertTrue(result.is_error)
        self.assertIn("changed during approval", result.content)
        self.assertEqual(
            (self.root / "race.txt").read_text(encoding="utf-8"), "external creator"
        )

    def test_rollback_of_prepared_but_unapplied_change_is_idempotent(self):
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        original = (self.root / "one.txt").read_bytes()
        entry = engine._change_journal.prepare(
            operation="edit_file",
            path="one.txt",
            before_exists=True,
            before_data=original,
            after_exists=True,
            after_data=b"not applied",
            before_identity=engine._path_identity(self.root / "one.txt"),
        )
        result = engine.execute_one(
            ToolCall(
                "recover-prepared",
                "rollback_change",
                {"change_id": entry["id"]},
            )
        )
        self.assertFalse(result.is_error, result.content)
        self.assertEqual((self.root / "one.txt").read_bytes(), original)
        saved = engine._change_journal.get(entry["id"])
        self.assertEqual(saved["status"], "rolled_back")

    def test_binary_file_read_is_rejected(self):
        engine = ToolEngine(self.root)
        (self.root / "image.bin").write_bytes(b"\x89PNG\r\n\x1a\n\0binary")
        result = engine.execute_one(
            ToolCall("read-binary", "read_file", {"path": "image.bin"})
        )
        self.assertTrue(result.is_error)
        self.assertIn("binary", result.content)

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
