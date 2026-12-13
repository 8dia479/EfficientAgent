from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nexuscode.context import ContextManager
from nexuscode.models import Message, ToolCall, ToolDefinition
from nexuscode.storage import SessionStore


class ContextAndStorageTests(unittest.TestCase):
    def test_root_project_guidance_is_loaded_and_duplicate_content_is_deduplicated(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "AGENTS.md").write_text("Use focused tests.", encoding="utf-8")
            (root / "CLAUDE.md").write_text("Use focused tests.", encoding="utf-8")
            guidance = ContextManager.load_project_guidance(root)
            self.assertIn("AGENTS.md", guidance)
            self.assertNotIn("CLAUDE.md", guidance)
            self.assertEqual(guidance.count("Use focused tests."), 1)

    def test_unicode_token_estimate_and_token_budget_compaction(self):
        english = ContextManager.estimate_tokens([Message("user", "a" * 20)])
        korean = ContextManager.estimate_tokens([Message("user", "한글" * 10)])
        self.assertGreater(korean, english)

        manager = ContextManager(
            max_context_chars=1000,
            max_tool_result_chars=100,
            max_context_tokens=100,
        )
        compacted = manager.prepare(
            [Message("system", "system"), Message("user", "한글" * 100)]
        )
        self.assertLessEqual(ContextManager.estimate_tokens(compacted), 100)

    def test_tool_schemas_are_included_in_context_token_budget(self):
        manager = ContextManager(
            max_context_chars=1000,
            max_tool_result_chars=100,
            max_context_tokens=60,
        )
        tools = (
            ToolDefinition(
                "lookup",
                "Use this tool to look up a project value.",
                {"type": "object", "properties": {"key": {"type": "string"}}},
            ),
        )
        messages = [Message("system", "sys"), Message("user", "x" * 300)]
        prepared = manager.prepare(messages, tools)
        total = manager.estimate_tokens(prepared) + manager.estimate_tool_tokens(tools)
        self.assertLessEqual(total, 60)

    def test_context_compaction_preserves_message_roles_and_latest_turn(self):
        manager = ContextManager(max_context_chars=500, max_tool_result_chars=100)
        messages = [
            Message("system", "system"),
            Message("user", "task"),
            Message(
                "assistant", tool_calls=(ToolCall("t", "read_file", {"path": "a"}),)
            ),
            Message("tool", "x" * 2000, name="read_file", tool_call_id="t"),
            Message("assistant", "latest answer"),
        ]
        result = manager.prepare(messages)
        self.assertEqual(
            [item.role for item in result], [item.role for item in messages]
        )
        self.assertEqual(result[-1].content, "latest answer")
        self.assertLess(len(result[3].content), 2000)
        self.assertGreater(ContextManager.estimate_tokens(result), 0)

    def test_checkpoint_round_trip_and_tool_id_integrity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = SessionStore(root / "sessions.sqlite3")
            try:
                call = ToolCall("id-1", "read_file", {"path": "a.txt"})
                messages = [
                    Message("user", "read"),
                    Message("assistant", tool_calls=(call,)),
                ]
                store.save_checkpoint(
                    session_id="s1",
                    project_root=root,
                    task="read",
                    model="m",
                    status="running",
                    call_count=1,
                    usage={"total_tokens": 2},
                    messages=messages,
                )
                loaded = store.load_session("s1")
                self.assertEqual(loaded["messages"][1].tool_calls[0].id, "id-1")
                self.assertIsNone(
                    store.begin_tool_run(session_id="s1", call=call, read_only=True)
                )
                with self.assertRaises(ValueError):
                    store.begin_tool_run(
                        session_id="s1",
                        call=ToolCall("id-1", "read_file", {"path": "other.txt"}),
                        read_only=True,
                    )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
