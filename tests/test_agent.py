from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nexuscode.agent import AgentRuntime
from nexuscode.context import ContextManager
from nexuscode.models import Message, ModelResponse, ToolCall, Usage
from nexuscode.scheduler import ModelScheduler
from nexuscode.skills import SkillManager
from nexuscode.storage import SessionStore
from nexuscode.tools import ToolEngine


class SequenceProvider:
    """Test-only deterministic provider; never used by the runtime as a live backend."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("unexpected provider call")
        return self.responses.pop(0)


class AgentRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "alpha.txt").write_text("alpha contents", encoding="utf-8")
        (self.root / "beta.txt").write_text("beta contents", encoding="utf-8")
        self.store = SessionStore(self.root / ".nexuscode" / "sessions.sqlite3")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_runtime(self, provider, *, approval=None):
        tools = ToolEngine(self.root, approval_callback=approval)
        scheduler = ModelScheduler(provider, max_calls_per_task=8, max_total_calls=20)
        return AgentRuntime(
            project_root=self.root,
            scheduler=scheduler,
            tools=tools,
            store=self.store,
            context=ContextManager(max_context_chars=20000, max_tool_result_chars=2000),
            model_name="test-model",
            max_model_calls=8,
            skill_manager=SkillManager(()),
        )

    def test_one_model_response_batches_multiple_tools_before_next_call(self):
        provider = SequenceProvider(
            [
                ModelResponse(
                    tool_calls=(
                        ToolCall("call-a", "read_file", {"path": "alpha.txt"}),
                        ToolCall("call-b", "read_file", {"path": "beta.txt"}),
                    )
                ),
                ModelResponse(
                    content="Both files were inspected.", usage=Usage(10, 4, 14)
                ),
            ]
        )
        runtime = self.make_runtime(provider)

        result = runtime.run("Read both project text files")

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.model_calls, 2)
        self.assertEqual(len(provider.requests), 2)
        saved = self.store.load_session(result.session_id)
        tool_messages = [
            message for message in saved["messages"] if message.role == "tool"
        ]
        self.assertEqual(len(tool_messages), 2)
        self.assertIn("alpha contents", tool_messages[0].content)
        self.assertIn("beta contents", tool_messages[1].content)
        self.assertEqual(result.usage.total_tokens, 14)

    def test_completed_session_resume_does_not_call_provider_again(self):
        provider = SequenceProvider([ModelResponse(content="done")])
        runtime = self.make_runtime(provider)
        first = runtime.run("Say done")
        second = runtime.resume(first.session_id)
        self.assertEqual(second.status, "completed")
        self.assertEqual(second.text, "done")
        self.assertEqual(len(provider.requests), 1)

    def test_interrupted_write_is_not_replayed(self):
        call = ToolCall(
            "write-1", "write_file", {"path": "never.txt", "content": "must not happen"}
        )
        messages = [
            # This is a controlled checkpoint simulating process exit after response persistence.
            Message("system", "sys"),
            Message("user", "write something"),
            Message("assistant", tool_calls=(call,)),
        ]
        self.store.save_checkpoint(
            session_id="interrupted-session",
            project_root=self.root,
            task="write something",
            model="test-model",
            status="running",
            call_count=1,
            usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            messages=messages,
        )
        self.store.begin_tool_run(
            session_id="interrupted-session", call=call, read_only=False
        )
        provider = SequenceProvider([])
        runtime = self.make_runtime(provider, approval=lambda *_: True)

        result = runtime.resume("interrupted-session")

        self.assertEqual(result.status, "needs_review")
        self.assertFalse((self.root / "never.txt").exists())
        self.assertEqual(provider.requests, [])
        saved = self.store.load_session("interrupted-session")
        self.assertEqual(saved["status"], "needs_review")


if __name__ == "__main__":
    unittest.main()
