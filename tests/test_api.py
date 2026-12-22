from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from efficientagent.agent import AgentRuntime
from efficientagent.api import RuntimeAPI
from efficientagent.context import ContextManager
from efficientagent.interactions import InteractionManager
from efficientagent.models import ModelResponse, ToolCall, ToolDefinition, Usage
from efficientagent.scheduler import ModelScheduler
from efficientagent.storage import SessionStore
from efficientagent.tools import ToolEngine


class SequenceProvider:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("unexpected provider call")
        return self.responses.pop(0)


class RuntimeAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = SessionStore(self.root / ".efficientagent" / "sessions.sqlite3")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_agent(self, provider, *, interactions=None):
        tools = ToolEngine(self.root, interaction_manager=interactions)
        scheduler = ModelScheduler(provider, max_calls_per_task=8, max_total_calls=20)
        return AgentRuntime(
            project_root=self.root,
            scheduler=scheduler,
            tools=tools,
            store=self.store,
            context=ContextManager(max_context_chars=20000, max_tool_result_chars=2000),
            model_name="test-model",
            max_model_calls=8,
        )

    def wait_for_event(self, api, task_id, event_type, timeout=5):
        deadline = time.monotonic() + timeout
        stream = api.subscribe_events(task_id, heartbeat_seconds=0.05)
        while time.monotonic() < deadline:
            event = next(stream)
            if event is not None and event.event_type == event_type:
                return event
        self.fail(f"Timed out waiting for {event_type}")

    def test_task_events_usage_status_and_result_are_durable_and_safe(self):
        agent = self.make_agent(
            SequenceProvider([ModelResponse(content="finished", usage=Usage(8, 3, 11))])
        )
        api = RuntimeAPI(agent)
        try:
            created = api.create_task("Keep this private task text out of events")
            completed = api.wait_for_task(created["task_id"], timeout_seconds=5)
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(completed["result"]["text"], "finished")
            self.assertEqual(completed["usage"]["total_tokens"], 11)

            events = list(
                api.subscribe_events(
                    created["task_id"], after_event_id=0, heartbeat_seconds=0.05
                )
            )
            events = [event for event in events if event is not None]
            event_types = [event.event_type for event in events]
            self.assertEqual(event_types[0], "task.created")
            self.assertIn("task.started", event_types)
            self.assertIn("task.progress", event_types)
            self.assertIn("usage.updated", event_types)
            self.assertEqual(event_types[-1], "task.completed")
            self.assertTrue(
                all(event.task_id == created["task_id"] for event in events)
            )
            self.assertTrue(
                all(event.session_id == created["session_id"] for event in events)
            )
            serialized = json.dumps([event.as_dict() for event in events])
            self.assertNotIn("Keep this private", serialized)

            api.close()
            api = RuntimeAPI(agent)
            restored = api.get_task(created["task_id"])
            self.assertEqual(restored["status"], "completed")
            self.assertEqual(restored["result"]["text"], "finished")
        finally:
            api.close()

    def test_external_mcp_progress_is_published_as_bounded_task_progress(self):
        agent = self.make_agent(SequenceProvider([ModelResponse(content="done")]))
        api = RuntimeAPI(agent)
        try:
            task = api.create_task("run task")
            api.wait_for_task(task["task_id"], timeout_seconds=5)
            agent.emit_external_event(
                "mcp_progress",
                task["session_id"],
                server="local-mcp",
                tool_call_id="call-1",
                progress=1,
                total=3,
                message="working",
                progressToken="must-not-be-forwarded",
            )
            events = [
                event
                for event in api.subscribe_events(
                    task["task_id"], heartbeat_seconds=0.05
                )
                if event is not None
            ]
            progress = next(
                event
                for event in events
                if event.event_type == "task.progress"
                and event.payload.get("stage") == "mcp_progress"
            )
            self.assertEqual(progress.payload["server"], "local-mcp")
            self.assertEqual(progress.payload["tool_call_id"], "call-1")
            self.assertEqual(progress.payload["progress"], 1)
            self.assertEqual(progress.payload["total"], 3)
            self.assertEqual(progress.payload["message"], "working")
            self.assertNotIn("progressToken", progress.payload)
        finally:
            api.close()

    def test_approval_pauses_task_and_answer_resumes_it(self):
        agent = self.make_agent(
            SequenceProvider(
                [
                    ModelResponse(
                        tool_calls=(
                            ToolCall(
                                "write-call",
                                "write_file",
                                {"path": "created.txt", "content": "safe output"},
                            ),
                        )
                    ),
                    ModelResponse(content="The file was saved."),
                ]
            )
        )
        api = RuntimeAPI(agent, approval_timeout_seconds=5)
        try:
            task = api.create_task("Write a file after I approve it")
            waiting = self.wait_for_event(api, task["task_id"], "task.waiting_approval")
            pending = api.pending_approvals()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["approval_id"], waiting.payload["approval_id"])
            self.assertEqual(pending[0]["details"]["path"], "created.txt")
            self.assertNotIn("safe output", json.dumps(pending[0]["details"]))
            self.assertEqual(
                api.answer_approval(pending[0]["approval_id"], approved=True)["status"],
                "approved",
            )
            completed = api.wait_for_task(task["task_id"], timeout_seconds=5)
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(
                (self.root / "created.txt").read_text(encoding="utf-8"), "safe output"
            )
            self.assertEqual(api.pending_approvals(), [])
        finally:
            api.close()

    def test_user_question_answer_resumes_the_same_task_and_is_not_an_event_payload(
        self,
    ):
        interactions = InteractionManager(self.store)
        agent = self.make_agent(
            SequenceProvider(
                [
                    ModelResponse(
                        tool_calls=(
                            ToolCall(
                                "ask-call",
                                "ask_user",
                                {"question": "Which color should I use?"},
                            ),
                        )
                    ),
                    ModelResponse(content="I used your answer."),
                ]
            ),
            interactions=interactions,
        )
        api = RuntimeAPI(agent)
        try:
            task = api.create_task("Ask a question and wait")
            waiting = api.wait_for_task(task["task_id"], timeout_seconds=5)
            self.assertEqual(waiting["status"], "waiting_user")
            pending = interactions.list_pending(task["session_id"])
            self.assertEqual(len(pending), 1)
            interaction = api.get_interaction(pending[0]["id"])
            self.assertEqual(interaction["question"], "Which color should I use?")
            answered = api.answer_interaction(pending[0]["id"], {"text": "blue"})
            self.assertEqual(answered["task_id"], task["task_id"])
            completed = api.wait_for_task(task["task_id"], timeout_seconds=5)
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(completed["result"]["text"], "I used your answer.")
            events = [
                event
                for event in api.subscribe_events(
                    task["task_id"], heartbeat_seconds=0.05
                )
                if event is not None
            ]
            waiting_event = next(
                event for event in events if event.event_type == "task.waiting_user"
            )
            self.assertIn("interaction_id", waiting_event.payload)
            self.assertNotIn("blue", json.dumps([event.as_dict() for event in events]))
            self.assertNotIn(
                "Which color", json.dumps([event.as_dict() for event in events])
            )
        finally:
            api.close()

    def test_cancel_during_pending_approval_is_fail_closed(self):
        agent = self.make_agent(
            SequenceProvider(
                [
                    ModelResponse(
                        tool_calls=(
                            ToolCall(
                                "write-call",
                                "write_file",
                                {"path": "must-not-exist.txt", "content": "denied"},
                            ),
                        )
                    )
                ]
            )
        )
        api = RuntimeAPI(agent, approval_timeout_seconds=5)
        try:
            task = api.create_task("Create a file only after approval")
            self.wait_for_event(api, task["task_id"], "task.waiting_approval")
            api.cancel_task(task["task_id"])
            cancelled = api.wait_for_task(task["task_id"], timeout_seconds=5)
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertFalse((self.root / "must-not-exist.txt").exists())
            self.assertEqual(api.pending_approvals(), [])
            events = [
                event
                for event in api.subscribe_events(
                    task["task_id"], heartbeat_seconds=0.05
                )
                if event is not None
            ]
            self.assertEqual(events[-1].event_type, "task.cancelled")
        finally:
            api.close()

    def test_task_cancellation_reaches_active_tool_execution_context(self):
        started = threading.Event()
        tools = ToolEngine(self.root)

        def wait_for_cancel(_arguments):
            tools.permissions.require_approval("test_wait", {})
            cancellation = tools.execution_context.get("cancellation_event")
            self.assertIsNotNone(cancellation)
            started.set()
            cancellation.wait(3)
            return "stopped"

        tools.register_tool(
            ToolDefinition(
                "wait_for_cancel",
                "Wait until this task is cancelled",
                {"type": "object", "properties": {}, "additionalProperties": False},
                read_only=False,
            ),
            wait_for_cancel,
        )
        agent = AgentRuntime(
            project_root=self.root,
            scheduler=ModelScheduler(
                SequenceProvider(
                    [
                        ModelResponse(
                            tool_calls=(ToolCall("wait-call", "wait_for_cancel", {}),)
                        )
                    ]
                ),
                max_calls_per_task=8,
                max_total_calls=20,
            ),
            tools=tools,
            store=self.store,
            context=ContextManager(max_context_chars=20000, max_tool_result_chars=2000),
            model_name="test-model",
            max_model_calls=8,
        )
        api = RuntimeAPI(agent, approval_timeout_seconds=5)
        try:
            task = api.create_task("Wait for task cancellation")
            approval = self.wait_for_event(
                api, task["task_id"], "task.waiting_approval"
            )
            api.answer_approval(approval.payload["approval_id"], approved=True)
            self.assertTrue(started.wait(3))
            api.cancel_task(task["task_id"])
            cancelled = api.wait_for_task(task["task_id"], timeout_seconds=5)
            self.assertEqual(cancelled["status"], "cancelled")
        finally:
            api.close()
            tools.close()


if __name__ == "__main__":
    unittest.main()
