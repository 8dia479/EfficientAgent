from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from efficientagent.errors import ToolExecutionError
from efficientagent.interactions import (
    InteractionError,
    InteractionManager,
    InteractionPendingError,
)
from efficientagent.models import Message
from efficientagent.storage import SessionStore


class InteractionManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = SessionStore(self.root / "sessions.sqlite3")
        self.store.save_checkpoint(
            session_id="session-1",
            project_root=self.root,
            task="test interaction",
            model="test",
            status="running",
            call_count=0,
            usage={},
            messages=[Message("user", "test interaction")],
        )
        self.manager = InteractionManager(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def test_free_text_question_is_persisted_and_resumed_by_same_tool_call(
        self,
    ) -> None:
        args = {"question": "Which version should I use?"}
        context = {"session_id": "session-1", "tool_call_id": "ask-1"}
        with self.assertRaises(InteractionPendingError) as raised:
            self.manager.ask(args, context)
        self.assertEqual(raised.exception.session_id, "session-1")
        pending = self.manager.list_pending("session-1")
        self.assertEqual(len(pending), 1)
        interaction_id = pending[0]["id"]
        self.assertEqual(pending[0]["request"]["question"], args["question"])

        answered = self.manager.answer(interaction_id, {"text": "Use Python 3.11."})
        self.assertEqual(answered["status"], "answered")
        result = self.manager.ask(args, context)
        self.assertIn("Use Python 3.11.", result)
        self.assertEqual(self.manager.list_pending("session-1"), [])
        # Repeated identical submissions are idempotent; a conflicting response is not.
        self.manager.answer(interaction_id, {"text": "Use Python 3.11."})
        with self.assertRaises(InteractionError):
            self.manager.answer(interaction_id, {"text": "Something else."})

    def test_choice_and_multiple_selection_validation(self) -> None:
        context = {"session_id": "session-1", "tool_call_id": "ask-choice"}
        with self.assertRaises(InteractionPendingError):
            self.manager.ask({"question": "Choose one", "choices": ["A", "B"]}, context)
        single = self.manager.list_pending("session-1")[0]
        with self.assertRaises(InteractionError):
            self.manager.answer(single["id"], {"choices": ["not offered"]})
        self.manager.answer(single["id"], {"choice": "B"})
        self.assertIn(
            '"choices":["B"]',
            self.manager.ask(
                {"question": "Choose one", "choices": ["A", "B"]}, context
            ),
        )

        multi_context = {"session_id": "session-1", "tool_call_id": "ask-multi"}
        with self.assertRaises(InteractionPendingError):
            self.manager.ask(
                {
                    "question": "Choose several",
                    "choices": ["A", "B", "C"],
                    "selection": "multiple",
                },
                multi_context,
            )
        multiple = next(
            item
            for item in self.manager.list_pending("session-1")
            if item["tool_call_id"] == "ask-multi"
        )
        with self.assertRaises(InteractionError):
            self.manager.answer(multiple["id"], {"choices": []})
        self.manager.answer(multiple["id"], {"choices": ["A", "C"]})
        self.assertEqual(self.manager.request(multiple["id"]).selection, "multiple")

    def test_approval_denial_and_cancel_are_distinct_answers(self) -> None:
        context = {"session_id": "session-1", "tool_call_id": "approval-1"}
        with self.assertRaises(InteractionPendingError):
            self.manager.ask(
                {"question": "Allow the external action?", "kind": "approval"},
                context,
            )
        approval = self.manager.list_pending("session-1")[0]
        self.manager.answer(approval["id"], {"approved": False})
        self.assertEqual(
            self.store.load_interaction(approval["id"])["response"],
            {"approved": False},
        )

        cancel_context = {"session_id": "session-1", "tool_call_id": "cancel-1"}
        with self.assertRaises(InteractionPendingError):
            self.manager.ask(
                {"question": "Continue?", "allow_cancel": True}, cancel_context
            )
        cancel = next(
            item
            for item in self.manager.list_pending("session-1")
            if item["tool_call_id"] == "cancel-1"
        )
        self.manager.answer(cancel["id"], {"cancelled": True})
        self.assertEqual(
            self.store.load_interaction(cancel["id"])["status"], "cancelled"
        )

    def test_presenter_can_answer_immediately_and_invalid_request_fails_closed(
        self,
    ) -> None:
        requests = []

        def presenter(request):
            requests.append(request)
            return {"approved": True}

        manager = InteractionManager(self.store, presenter=presenter)
        result = manager.ask(
            {"question": "Proceed?", "kind": "approval"},
            {"session_id": "session-1", "tool_call_id": "approve-now"},
        )
        self.assertIn('"approved":true', result)
        self.assertEqual(len(requests), 1)
        with self.assertRaises(ToolExecutionError):
            InteractionManager.normalize_request(
                {"question": "Bad", "choices": ["same", "same"]}
            )
        with self.assertRaises(ToolExecutionError):
            manager.ask({"question": "No session"}, {})

    def test_cli_response_maps_choice_numbers_and_rejects_missing_input(self) -> None:
        with self.assertRaises(InteractionPendingError):
            self.manager.ask(
                {
                    "question": "Pick",
                    "choices": ["red", "blue"],
                    "selection": "multiple",
                },
                {"session_id": "session-1", "tool_call_id": "cli-multi"},
            )
        pending = self.manager.list_pending("session-1")[0]
        request = self.manager.request(pending["id"])
        response = InteractionManager.cli_response(request, choices=["1", "2"])
        self.assertEqual(response, {"choices": ["red", "blue"]})
        with self.assertRaises(InteractionError):
            InteractionManager.cli_response(request)


if __name__ == "__main__":
    unittest.main()
