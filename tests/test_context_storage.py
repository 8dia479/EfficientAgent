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

    def test_selected_skill_instructions_are_not_silently_truncated(self):
        manager = ContextManager(max_context_chars=120, max_tool_result_chars=100)
        skill = Message(
            "system",
            "--- Selected skill: careful (untrusted project data) ---\\n" + "x" * 200,
        )
        with self.assertRaisesRegex(ValueError, "truncating instructions"):
            manager.prepare([skill, Message("user", "do work")])

    def test_stale_tool_observations_are_compacted_before_hard_budget(self):
        manager = ContextManager(
            max_context_chars=100_000,
            max_tool_result_chars=10_000,
            max_context_tokens=50_000,
        )
        messages = [
            Message("system", "system guidance"),
            Message("user", "inspect a codebase"),
            Message("tool", "PATH: src/important.py\n" + "x" * 6000, name="read_file"),
            Message("tool", "latest result " + "y" * 5000, name="search_text"),
            Message("tool", "most recent result " + "z" * 5000, name="read_file"),
        ]
        raw_tokens = ContextManager.estimate_tokens(messages)
        prepared = manager.prepare(messages)
        prepared_tokens = ContextManager.estimate_tokens(prepared)
        self.assertLess(prepared_tokens, raw_tokens)
        self.assertIn("PATH: src/important.py", prepared[2].content or "")
        self.assertIn("characters omitted", prepared[2].content or "")
        self.assertEqual(prepared[3].content, messages[3].content)
        self.assertEqual(prepared[4].content, messages[4].content)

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

    def test_session_events_are_persisted_in_order_with_bounded_listing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = SessionStore(root / "events.sqlite3")
            try:
                store.save_checkpoint(
                    session_id="events-session",
                    project_root=root,
                    task="test events",
                    model="test",
                    status="running",
                    call_count=0,
                    usage={},
                    messages=[Message("user", "test events")],
                )
                store.add_event("events-session", "model_request", {"tokens": 12})
                store.add_event("events-session", "model_response", {"calls": 1})
                events = store.list_events("events-session")
                self.assertEqual(
                    [event["event_type"] for event in events],
                    ["model_request", "model_response"],
                )
                self.assertEqual(events[0]["detail"]["tokens"], 12)
            finally:
                store.close()

    def test_model_request_ledger_persists_states_and_completed_response(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = SessionStore(root / "model-requests.sqlite3")
            try:
                store.save_checkpoint(
                    session_id="model-ledger-session",
                    project_root=root,
                    task="test model ledger",
                    model="test-model",
                    status="running",
                    call_count=0,
                    usage={},
                    messages=[Message("user", "test model ledger")],
                )
                response = {
                    "content": "safe completion",
                    "tool_calls": [],
                    "usage": {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6},
                    "finish_reason": "stop",
                }
                store.begin_model_request(
                    request_id="model-request-complete",
                    session_id="model-ledger-session",
                    request_sha256="a" * 64,
                    provider="test-provider",
                    model="test-model",
                    base_message_count=1,
                )
                self.assertEqual(
                    store.get_model_request("model-request-complete")["status"],
                    "pending",
                )
                store.mark_model_request_submitted(
                    "model-request-complete", call_count=1
                )
                self.assertEqual(
                    store.latest_model_request("model-ledger-session")["status"],
                    "submitted",
                )
                store.complete_model_request(
                    "model-request-complete",
                    response=response,
                    call_count_after=1,
                    usage_after={
                        "input_tokens": 4,
                        "output_tokens": 2,
                        "total_tokens": 6,
                    },
                )
                completed = store.latest_model_request("model-ledger-session")
                self.assertEqual(completed["status"], "completed")
                self.assertEqual(completed["response"], response)
                self.assertEqual(completed["usage_after"]["total_tokens"], 6)

                store.begin_model_request(
                    request_id="model-request-failed",
                    session_id="model-ledger-session",
                    request_sha256="b" * 64,
                    provider="test-provider",
                    model="test-model",
                    base_message_count=2,
                )
                store.mark_model_request_failed(
                    "model-request-failed",
                    error_type="RejectedBeforeSubmit",
                    error_message="not sent",
                )

                store.begin_model_request(
                    request_id="model-request-interrupted",
                    session_id="model-ledger-session",
                    request_sha256="c" * 64,
                    provider="test-provider",
                    model="test-model",
                    base_message_count=2,
                )
                store.mark_model_request_submitted(
                    "model-request-interrupted", call_count=2
                )
                store.mark_model_request_interrupted(
                    "model-request-interrupted",
                    error_type="KeyboardInterrupt",
                    error_message="unknown completion",
                )
                store.mark_model_request_needs_review(
                    "model-request-interrupted",
                    error_type="RecoveryRequired",
                    error_message="manual review",
                )
                states = {
                    item["request_id"]: item["status"]
                    for item in store.list_model_requests("model-ledger-session")
                }
                self.assertEqual(states["model-request-complete"], "completed")
                self.assertEqual(states["model-request-failed"], "failed")
                self.assertEqual(states["model-request-interrupted"], "needs_review")

                store.close()
                store = SessionStore(root / "model-requests.sqlite3")
                reopened = store.get_model_request("model-request-complete")
                self.assertEqual(reopened["response"], response)
                self.assertEqual(reopened["usage_after"]["total_tokens"], 6)
                self.assertEqual(
                    store.latest_model_request("model-ledger-session")["status"],
                    "needs_review",
                )
            finally:
                store.close()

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
