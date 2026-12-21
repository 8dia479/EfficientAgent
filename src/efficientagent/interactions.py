"""Persisted, UI-neutral user questions and approval responses."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .errors import ToolExecutionError
from .storage import SessionStore

_MAX_QUESTION_CHARS = 2000
_MAX_CHOICE_CHARS = 300
_MAX_CHOICES = 20
_MAX_ANSWER_CHARS = 4000


class InteractionError(ToolExecutionError):
    """A persisted user interaction could not be created or answered."""


class InteractionPendingError(Exception):
    """Control-flow signal: the runtime must pause until this interaction is answered."""

    def __init__(self, interaction_id: str, session_id: str, question: str) -> None:
        super().__init__("user response is pending")
        self.interaction_id = interaction_id
        self.session_id = session_id
        self.question = question


@dataclass(frozen=True)
class InteractionRequest:
    id: str
    session_id: str
    tool_call_id: str
    kind: str
    question: str
    choices: tuple[str, ...]
    selection: str
    allow_free_text: bool
    allow_cancel: bool
    status: str


InteractionPresenter = Callable[[InteractionRequest], Mapping[str, Any] | None]
InteractionEventCallback = Callable[[str, Mapping[str, Any]], None]


class InteractionManager:
    """Common store/API for CLI prompts and future authenticated Web UI clients."""

    def __init__(
        self,
        store: SessionStore,
        *,
        presenter: InteractionPresenter | None = None,
        event_callback: InteractionEventCallback | None = None,
    ) -> None:
        self.store = store
        self.presenter = presenter
        self.event_callback = event_callback

    @staticmethod
    def normalize_request(args: Mapping[str, Any]) -> dict[str, Any]:
        question = args.get("question")
        if (
            not isinstance(question, str)
            or not question.strip()
            or len(question) > _MAX_QUESTION_CHARS
        ):
            raise ToolExecutionError(
                "ask_user question must contain 1 to 2000 characters"
            )
        if any(ord(char) == 0 for char in question):
            raise ToolExecutionError("ask_user question contains a null character")
        kind = args.get("kind", "question")
        if kind not in {"question", "approval"}:
            raise ToolExecutionError("ask_user kind must be question or approval")
        choices = args.get("choices", [])
        if not isinstance(choices, list) or len(choices) > _MAX_CHOICES:
            raise ToolExecutionError("ask_user choices must contain at most 20 entries")
        normalized_choices: list[str] = []
        for choice in choices:
            if (
                not isinstance(choice, str)
                or not choice.strip()
                or len(choice) > _MAX_CHOICE_CHARS
            ):
                raise ToolExecutionError(
                    "each ask_user choice must contain 1 to 300 characters"
                )
            clean = choice.strip()
            if clean in normalized_choices:
                raise ToolExecutionError("ask_user choices must be unique")
            normalized_choices.append(clean)
        if kind == "approval":
            if normalized_choices:
                raise ToolExecutionError(
                    "approval questions use the built-in approve/deny response"
                )
            selection = "single"
            allow_free_text = False
        else:
            selection = args.get("selection", "single")
            if selection not in {"single", "multiple"}:
                raise ToolExecutionError(
                    "ask_user selection must be single or multiple"
                )
            if selection == "multiple" and len(normalized_choices) < 2:
                raise ToolExecutionError(
                    "multiple selection requires at least two choices"
                )
            allow_free_text = args.get("allow_free_text", not bool(normalized_choices))
            if not isinstance(allow_free_text, bool):
                raise ToolExecutionError("allow_free_text must be a boolean")
            if (
                normalized_choices
                and len(normalized_choices) == 1
                and selection == "multiple"
            ):
                raise ToolExecutionError(
                    "multiple selection requires at least two choices"
                )
        allow_cancel = args.get("allow_cancel", True)
        if not isinstance(allow_cancel, bool):
            raise ToolExecutionError("allow_cancel must be a boolean")
        return {
            "kind": kind,
            "question": question.strip(),
            "choices": normalized_choices,
            "selection": selection,
            "allow_free_text": allow_free_text,
            "allow_cancel": allow_cancel,
        }

    @staticmethod
    def _request_from_record(record: Mapping[str, Any]) -> InteractionRequest:
        payload = record.get("request")
        if not isinstance(payload, Mapping):
            raise InteractionError("stored interaction request is malformed")
        choices = payload.get("choices", [])
        if not isinstance(choices, list) or not all(
            isinstance(item, str) for item in choices
        ):
            raise InteractionError("stored interaction choices are malformed")
        return InteractionRequest(
            id=str(record["id"]),
            session_id=str(record["session_id"]),
            tool_call_id=str(record["tool_call_id"]),
            kind=str(payload.get("kind", "question")),
            question=str(payload.get("question", "")),
            choices=tuple(choices),
            selection=str(payload.get("selection", "single")),
            allow_free_text=bool(payload.get("allow_free_text", False)),
            allow_cancel=bool(payload.get("allow_cancel", True)),
            status=str(record.get("status", "pending")),
        )

    @staticmethod
    def normalize_answer(
        request: InteractionRequest, response: Mapping[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(response, Mapping):
            raise InteractionError("interaction response must be an object")
        if response.get("cancelled") is True:
            if not request.allow_cancel:
                raise InteractionError("this interaction does not allow cancellation")
            return {"cancelled": True}
        if request.kind == "approval":
            approved = response.get("approved")
            if not isinstance(approved, bool):
                raise InteractionError("approval response must be approve or deny")
            return {"approved": approved}
        if request.choices:
            raw_choices = response.get("choices")
            if raw_choices is None and "choice" in response:
                raw_choices = [response["choice"]]
            if raw_choices is not None:
                if not isinstance(raw_choices, list) or not all(
                    isinstance(item, str) for item in raw_choices
                ):
                    raise InteractionError(
                        "choice response must be an array of strings"
                    )
                if request.selection == "single" and len(raw_choices) != 1:
                    raise InteractionError("select exactly one choice")
                if request.selection == "multiple" and not raw_choices:
                    raise InteractionError("select at least one choice")
                if len(raw_choices) > len(request.choices):
                    raise InteractionError("too many choices were selected")
                selected: list[str] = []
                for item in raw_choices:
                    value = item.strip()
                    if value not in request.choices:
                        if not request.allow_free_text:
                            raise InteractionError(
                                "response contains a choice not offered"
                            )
                        if not value or len(value) > _MAX_ANSWER_CHARS:
                            raise InteractionError(
                                "free-text choice is empty or too long"
                            )
                    if value in selected:
                        raise InteractionError("duplicate choices are not allowed")
                    selected.append(value)
                return {"choices": selected}
        text = response.get("text")
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text) > _MAX_ANSWER_CHARS
        ):
            raise InteractionError("text response must contain 1 to 4000 characters")
        if request.choices and not request.allow_free_text:
            raise InteractionError(
                "free-text response is not allowed for this interaction"
            )
        return {"text": text.strip()}

    def request(self, interaction_id: str) -> InteractionRequest:
        record = self.store.load_interaction(interaction_id)
        if record is None:
            raise InteractionError("interaction not found")
        return self._request_from_record(record)

    def answer(
        self, interaction_id: str, response: Mapping[str, Any]
    ) -> dict[str, Any]:
        record = self.store.load_interaction(interaction_id)
        if record is None:
            raise InteractionError("interaction not found")
        request = self._request_from_record(record)
        normalized = self.normalize_answer(request, response)
        try:
            saved = self.store.answer_interaction(interaction_id, normalized)
        except ValueError as exc:
            raise InteractionError(str(exc)) from exc
        if self.event_callback:
            self.event_callback(
                "interaction_answered",
                {
                    "interaction_id": interaction_id,
                    "session_id": request.session_id,
                    "status": saved["status"],
                },
            )
        return saved

    def list_pending(
        self, session_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        return self.store.list_interactions(
            session_id=session_id, status="pending", limit=limit
        )

    def _create_or_load(
        self, session_id: str, tool_call_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.store.create_or_load_interaction(
            interaction_id=str(uuid.uuid4()),
            session_id=session_id,
            tool_call_id=tool_call_id,
            request=dict(payload),
        )

    def ask(self, args: Mapping[str, Any], execution_context: Mapping[str, Any]) -> str:
        session_id = execution_context.get("session_id")
        tool_call_id = execution_context.get("tool_call_id")
        if not isinstance(session_id, str) or not isinstance(tool_call_id, str):
            raise ToolExecutionError("ask_user requires an active AgentRuntime session")
        payload = self.normalize_request(args)
        record = self._create_or_load(session_id, tool_call_id, payload)
        request = self._request_from_record(record)
        if record["status"] == "pending" and self.presenter is not None:
            submitted = self.presenter(request)
            if submitted is not None:
                self.answer(request.id, submitted)
                record = self.store.load_interaction(request.id) or record
        if record["status"] == "pending":
            if self.event_callback:
                self.event_callback(
                    "interaction_pending",
                    {
                        "interaction_id": request.id,
                        "session_id": session_id,
                        "kind": request.kind,
                        "question": request.question,
                        "choices": list(request.choices),
                        "selection": request.selection,
                        "allow_free_text": request.allow_free_text,
                        "allow_cancel": request.allow_cancel,
                    },
                )
            raise InteractionPendingError(request.id, session_id, request.question)
        response = record.get("response")
        if not isinstance(response, Mapping):
            raise InteractionError("stored interaction response is malformed")
        return json.dumps(
            {
                "interaction_id": request.id,
                "status": record["status"],
                "kind": request.kind,
                "question": request.question,
                "user_response": dict(response),
                "notice": "This is an explicit response from the user for the current task.",
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @staticmethod
    def cli_response(
        request: InteractionRequest,
        *,
        text: str | None = None,
        choices: list[str] | None = None,
        approved: bool | None = None,
        cancelled: bool = False,
    ) -> dict[str, Any]:
        if cancelled:
            return {"cancelled": True}
        if request.kind == "approval":
            if approved is None:
                raise InteractionError("approval requires --approve or --deny")
            return {"approved": approved}
        if choices:
            selected: list[str] = []
            for item in choices:
                value = item
                if re.fullmatch(r"[1-9][0-9]*", item):
                    index = int(item) - 1
                    if index >= len(request.choices):
                        raise InteractionError("choice number is out of range")
                    value = request.choices[index]
                selected.append(value)
            return {"choices": selected}
        if text is not None:
            return {"text": text}
        raise InteractionError("supply --text, --choice, --approve/--deny, or --cancel")
