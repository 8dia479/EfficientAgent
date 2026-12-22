"""Public task, interaction, approval, persistence, and event APIs.

The API facade is transport-neutral. Network transports should authenticate callers
before exposing it and should never serialize project task text into progress events.
"""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agent import AgentEvent, AgentResult, AgentRuntime
from .errors import EfficientAgentError, SessionError
from .interactions import InteractionError, InteractionRequest
from .models import Message, Usage
from .web import redact_url_for_display


class RuntimeAPIError(EfficientAgentError):
    """A task or interaction request could not be completed safely."""


@dataclass(frozen=True)
class RuntimeEvent:
    """A safe, durable event suitable for polling, SSE, or a host event bus."""

    id: int
    task_id: str
    session_id: str
    timestamp: float
    event_type: str
    payload: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "timestamp": self.timestamp,
            "event_type": self.event_type,
            "payload": dict(self.payload),
        }


@dataclass
class _TaskRecord:
    task_id: str
    session_id: str
    status: str
    created_at: float
    skills: tuple[str, ...] = ()
    started_at: float | None = None
    finished_at: float | None = None
    error_type: str | None = None
    model_calls: int = 0
    usage: Usage = field(default_factory=Usage)
    result: AgentResult | None = None
    cancellation_event: threading.Event = field(default_factory=threading.Event)
    future: Future[Any] | None = None
    resume_after_waiting: bool = False


@dataclass
class _PendingApproval:
    approval_id: str
    task_id: str
    session_id: str
    operation: str
    details: dict[str, Any]
    created_at: float
    signal: threading.Event = field(default_factory=threading.Event)
    approved: bool | None = None


class RuntimeAPI:
    """Manage asynchronous tasks around an existing :class:`AgentRuntime`.

    Mutations and other permission-gated operations pause until ``answer_approval``
    explicitly approves them. Without a live API client, approval times out and is
    denied. User questions remain durable in the session store and can be answered
    and resumed through this facade.
    """

    _TERMINAL_STATUSES = frozenset(
        {
            "completed",
            "failed",
            "cancelled",
            "needs_review",
            "call_budget_exhausted",
            "interrupted",
        }
    )
    _SAFE_APPROVAL_FIELDS = frozenset(
        {
            "command",
            "cwd",
            "timeout",
            "timeout_seconds",
            "pty",
            "path",
            "source",
            "destination",
            "bytes",
            "sha256",
            "url",
            "method",
            "reason",
            "selector",
            "element",
            "label",
            "form_method",
            "state_change_possible",
            "server",
            "transport",
            "endpoint",
            "tool",
            "resource",
            "prompt",
            "terminal_id",
            "agent_session_id",
            "input_bytes",
            "append_newline",
            "text_characters",
            "text_content",
            "content_type",
        }
    )

    def __init__(
        self,
        agent: AgentRuntime,
        *,
        max_workers: int = 4,
        max_tasks: int = 32,
        approval_timeout_seconds: float = 600.0,
    ) -> None:
        if not isinstance(agent, AgentRuntime):
            raise TypeError("agent must be an AgentRuntime")
        if (
            not isinstance(max_workers, int)
            or isinstance(max_workers, bool)
            or max_workers <= 0
        ):
            raise ValueError("max_workers must be a positive integer")
        if (
            not isinstance(max_tasks, int)
            or isinstance(max_tasks, bool)
            or max_tasks <= 0
        ):
            raise ValueError("max_tasks must be a positive integer")
        if (
            isinstance(approval_timeout_seconds, bool)
            or not isinstance(approval_timeout_seconds, (int, float))
            or approval_timeout_seconds <= 0
            or approval_timeout_seconds > 3600
        ):
            raise ValueError("approval_timeout_seconds must be between 0 and 3600")
        if agent.project_root != agent.tools.root:
            raise RuntimeAPIError("Agent and ToolEngine workspace roots do not match")

        self.agent = agent
        self.store = agent.store
        self.max_tasks = max_tasks
        self.approval_timeout_seconds = float(approval_timeout_seconds)
        self._condition = threading.Condition(threading.RLock())
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="efficientagent-task"
        )
        self._records: dict[str, _TaskRecord] = {}
        self._session_to_task: dict[str, str] = {}
        self._active_sessions: set[str] = set()
        self._pending_approvals: dict[str, _PendingApproval] = {}
        self._closed = False
        self._previous_approval_callback = agent.tools.permissions.approval_callback
        agent.tools.permissions.approval_callback = self._approval_gate
        self.agent.add_event_listener(self._on_agent_event)
        self._restore_task_records()

    @staticmethod
    def _usage_dict(usage: Usage) -> dict[str, int]:
        return {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "total_tokens": usage.total_tokens,
        }

    @staticmethod
    def _usage_from_record(value: Mapping[str, Any]) -> Usage:
        fields: dict[str, int] = {}
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            item = value.get(key, 0)
            if not isinstance(item, int) or isinstance(item, bool) or item < 0:
                raise RuntimeAPIError("Stored task usage is malformed")
            fields[key] = item
        return Usage(**fields)

    def _restore_task_records(self) -> None:
        for saved in self.store.list_task_records(limit=500):
            status = str(saved["status"])
            if status in {"running", "waiting_approval", "cancelling", "queued"}:
                # A process-local approval/cancellation signal cannot survive a restart.
                # AgentRuntime's model/tool journals decide whether resumption is safe.
                status = "interrupted"
                saved["finished_at"] = time.time()
                saved["error_type"] = "RuntimeInterrupted"
                self.store.save_task_record(
                    task_id=saved["task_id"],
                    session_id=saved["session_id"],
                    status=status,
                    created_at=saved["created_at"],
                    started_at=saved.get("started_at"),
                    finished_at=saved["finished_at"],
                    error_type=saved["error_type"],
                    model_calls=saved["model_calls"],
                    usage=saved["usage"],
                )
            record = _TaskRecord(
                task_id=saved["task_id"],
                session_id=saved["session_id"],
                status=status,
                created_at=float(saved["created_at"]),
                started_at=saved.get("started_at"),
                finished_at=saved.get("finished_at"),
                error_type=saved.get("error_type"),
                model_calls=int(saved.get("model_calls", 0)),
                usage=self._usage_from_record(saved.get("usage", {})),
            )
            self._records[record.task_id] = record
            self._session_to_task[record.session_id] = record.task_id

    @staticmethod
    def _validate_task_text(task: str) -> str:
        if not isinstance(task, str) or not task.strip() or len(task) > 100_000:
            raise RuntimeAPIError("task must contain 1 to 100000 characters")
        if "\0" in task:
            raise RuntimeAPIError("task may not contain a null character")
        return task.strip()

    @staticmethod
    def _validate_skills(skills: Iterable[str]) -> tuple[str, ...]:
        if isinstance(skills, (str, bytes)):
            raise RuntimeAPIError("skills must be an array of skill names")
        try:
            values = tuple(skills)
        except TypeError as exc:
            raise RuntimeAPIError("skills must be an iterable of skill names") from exc
        if len(values) > 16 or any(
            not isinstance(item, str) or not item or len(item) > 80 for item in values
        ):
            raise RuntimeAPIError("skills must contain at most 16 bounded names")
        return tuple(dict.fromkeys(values))

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeAPIError("RuntimeAPI has been closed")

    def _active_task_count(self) -> int:
        return sum(
            1
            for record in self._records.values()
            if record.status in {"queued", "running", "waiting_approval", "cancelling"}
        )

    def _save_record(self, record: _TaskRecord) -> None:
        self.store.save_task_record(
            task_id=record.task_id,
            session_id=record.session_id,
            status=record.status,
            created_at=record.created_at,
            started_at=record.started_at,
            finished_at=record.finished_at,
            error_type=record.error_type,
            model_calls=record.model_calls,
            usage=self._usage_dict(record.usage),
        )

    def _publish_locked(
        self,
        record: _TaskRecord,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> RuntimeEvent:
        timestamp = time.time()
        safe_payload = dict(payload)
        detail = {
            "task_id": record.task_id,
            "session_id": record.session_id,
            "timestamp": timestamp,
            "payload": safe_payload,
        }
        event_id = self.store.add_event(
            record.session_id,
            event_type,
            detail,
            created_at=timestamp,
        )
        event = RuntimeEvent(
            id=event_id,
            task_id=record.task_id,
            session_id=record.session_id,
            timestamp=timestamp,
            event_type=event_type,
            payload=safe_payload,
        )
        self._condition.notify_all()
        return event

    def _publish(
        self, record: _TaskRecord, event_type: str, payload: Mapping[str, Any]
    ) -> RuntimeEvent:
        with self._condition:
            return self._publish_locked(record, event_type, payload)

    def _schedule_locked(
        self,
        record: _TaskRecord,
        *,
        task_text: str | None,
        resume: bool,
    ) -> None:
        if record.session_id in self._active_sessions:
            raise RuntimeAPIError("A task is already active for this session")
        self._active_sessions.add(record.session_id)
        record.future = self._executor.submit(
            self._run_task, record.task_id, task_text, resume
        )

    def create_task(self, task: str, *, skills: Iterable[str] = ()) -> dict[str, Any]:
        """Create and asynchronously execute a new task and saved session."""
        task_text = self._validate_task_text(task)
        skill_names = self._validate_skills(skills)
        task_id = str(uuid.uuid4())
        session_id = str(uuid.uuid4())
        created_at = time.time()
        try:
            initial_messages = [
                self.agent._system_message(skill_names),
                Message(role="user", content=task_text),
            ]
            with self._condition:
                self._require_open()
                if self._active_task_count() >= self.max_tasks:
                    raise RuntimeAPIError("Runtime task capacity has been reached")
                self.store.save_checkpoint(
                    session_id=session_id,
                    project_root=self.agent.project_root,
                    task=task_text,
                    model=self.agent.model_name,
                    status="queued",
                    call_count=0,
                    usage=self._usage_dict(Usage()),
                    messages=initial_messages,
                )
                record = _TaskRecord(
                    task_id=task_id,
                    session_id=session_id,
                    status="queued",
                    created_at=created_at,
                    skills=skill_names,
                )
                self._records[task_id] = record
                self._session_to_task[session_id] = task_id
                self._save_record(record)
                self._publish_locked(record, "task.created", {"status": "queued"})
                self._schedule_locked(record, task_text=task_text, resume=False)
        except RuntimeAPIError:
            raise
        except Exception as exc:
            raise RuntimeAPIError(
                f"Could not create task ({exc.__class__.__name__})"
            ) from exc
        return self.get_task(task_id)

    def resume_session(
        self, session_id: str, *, skills: Iterable[str] = ()
    ) -> dict[str, Any]:
        """Create a new task ID that safely resumes one saved session."""
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            raise RuntimeAPIError("session_id is invalid")
        skill_names = self._validate_skills(skills)
        saved = self.store.load_session(session_id)
        if saved is None:
            raise SessionError("Session not found")
        if saved["project_root"] != str(self.agent.project_root):
            raise SessionError(
                "Session project root does not match the selected workspace"
            )
        record = _TaskRecord(
            task_id=str(uuid.uuid4()),
            session_id=session_id,
            status="queued",
            created_at=time.time(),
            skills=skill_names,
            model_calls=int(saved["call_count"]),
            usage=self._usage_from_record(saved.get("usage", {})),
        )
        with self._condition:
            self._require_open()
            if self._active_task_count() >= self.max_tasks:
                raise RuntimeAPIError("Runtime task capacity has been reached")
            self._records[record.task_id] = record
            self._session_to_task[session_id] = record.task_id
            self._save_record(record)
            self._publish_locked(
                record,
                "task.created",
                {"status": "queued", "resumed": True},
            )
            self._schedule_locked(record, task_text=None, resume=True)
        return self.get_task(record.task_id)

    def _get_record(self, task_id: str) -> _TaskRecord:
        if not isinstance(task_id, str) or not task_id or len(task_id) > 128:
            raise RuntimeAPIError("task_id is invalid")
        with self._condition:
            record = self._records.get(task_id)
            if record is not None:
                return record
        saved = self.store.load_task_record(task_id)
        if saved is None:
            raise RuntimeAPIError("Task not found")
        record = _TaskRecord(
            task_id=saved["task_id"],
            session_id=saved["session_id"],
            status=saved["status"],
            created_at=float(saved["created_at"]),
            started_at=saved.get("started_at"),
            finished_at=saved.get("finished_at"),
            error_type=saved.get("error_type"),
            model_calls=int(saved.get("model_calls", 0)),
            usage=self._usage_from_record(saved.get("usage", {})),
        )
        with self._condition:
            return self._records.setdefault(record.task_id, record)

    def get_task(self, task_id: str, *, include_result: bool = True) -> dict[str, Any]:
        record = self._get_record(task_id)
        with self._condition:
            result = record.result
            snapshot: dict[str, Any] = {
                "task_id": record.task_id,
                "session_id": record.session_id,
                "status": record.status,
                "created_at": record.created_at,
                "started_at": record.started_at,
                "finished_at": record.finished_at,
                "model_calls": record.model_calls,
                "usage": self._usage_dict(record.usage),
                "error": {"type": record.error_type} if record.error_type else None,
            }
            if include_result:
                if result is not None:
                    snapshot["result"] = {
                        "status": result.status,
                        "text": result.text,
                    }
                elif record.status == "completed":
                    saved = self.store.load_session(record.session_id)
                    final_text = ""
                    if saved is not None:
                        final_text = next(
                            (
                                item.content or ""
                                for item in reversed(saved["messages"])
                                if item.role == "assistant" and not item.tool_calls
                            ),
                            "",
                        )
                    snapshot["result"] = {"status": "completed", "text": final_text}
            return snapshot

    def list_tasks(
        self, *, session_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise RuntimeAPIError("limit must be an integer")
        rows = self.store.list_task_records(session_id=session_id, limit=limit)
        return [
            {
                key: row[key]
                for key in (
                    "task_id",
                    "session_id",
                    "status",
                    "created_at",
                    "started_at",
                    "finished_at",
                    "error_type",
                    "model_calls",
                    "usage",
                )
            }
            for row in rows
        ]

    def list_sessions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise RuntimeAPIError("limit must be an integer")
        sessions = self.store.list_sessions(limit=max(1, min(limit, 500)))
        return [
            {
                "session_id": row["id"],
                "status": row["status"],
                "model": row["model"],
                "model_calls": row["call_count"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in sessions
        ]

    def provider_info(self) -> dict[str, Any]:
        provider = self.agent.scheduler.provider
        return {
            "provider_type": type(provider).__name__,
            "model": self.agent.model_name,
            "scheduler": self.agent.scheduler.metrics_snapshot(),
        }

    def wait_for_task(
        self, task_id: str, *, timeout_seconds: float = 30.0
    ) -> dict[str, Any]:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds < 0
            or timeout_seconds > 3600
        ):
            raise RuntimeAPIError("timeout_seconds must be between 0 and 3600")
        record = self._get_record(task_id)
        deadline = time.monotonic() + float(timeout_seconds)
        with self._condition:
            while record.status not in self._TERMINAL_STATUSES | {"waiting_user"}:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(remaining)
            return self.get_task(task_id)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        record = self._get_record(task_id)
        with self._condition:
            if record.status in self._TERMINAL_STATUSES:
                return self.get_task(task_id)
            if (
                record.status == "waiting_user"
                and record.session_id not in self._active_sessions
            ):
                manager = self.agent.tools.interaction_manager
                pending = (
                    manager.list_pending(record.session_id, limit=100)
                    if manager
                    else []
                )
                if manager is not None:
                    for item in pending:
                        request = manager.request(item["id"])
                        if not request.allow_cancel:
                            raise RuntimeAPIError(
                                "The pending user interaction does not allow cancellation"
                            )
                        manager.answer(request.id, {"cancelled": True})
                saved = self.store.load_session(record.session_id)
                if saved is not None:
                    self.store.save_checkpoint(
                        session_id=record.session_id,
                        project_root=Path(saved["project_root"]),
                        task=saved["task"],
                        model=saved["model"],
                        status="cancelled",
                        call_count=saved["call_count"],
                        usage=saved["usage"],
                        messages=saved["messages"],
                    )
                record.status = "cancelled"
                record.finished_at = time.time()
                record.result = AgentResult(
                    record.session_id,
                    "cancelled",
                    "Task cancelled while waiting for a user response.",
                    record.model_calls,
                    record.usage,
                )
                self._save_record(record)
                self._publish_locked(
                    record,
                    "task.cancelled",
                    {
                        "model_calls": record.model_calls,
                        "usage": self._usage_dict(record.usage),
                    },
                )
                return self.get_task(task_id)
            record.cancellation_event.set()
            record.status = "cancelling"
            self._save_record(record)
            self._publish_locked(
                record, "task.progress", {"stage": "cancellation_requested"}
            )
            return self.get_task(task_id)

    def _safe_approval_details(self, details: Mapping[str, Any]) -> dict[str, Any]:
        safe: dict[str, Any] = {}
        for key, value in details.items():
            if key not in self._SAFE_APPROVAL_FIELDS:
                continue
            if isinstance(value, str):
                clean = value[:1000]
                if key in {
                    "url",
                    "endpoint",
                    "source",
                    "destination",
                } and clean.startswith(("http://", "https://")):
                    clean = redact_url_for_display(clean)
                safe[key] = clean
            elif (
                isinstance(value, (bool, int))
                or isinstance(value, float)
                and math.isfinite(value)
            ):
                safe[key] = value
            elif (
                isinstance(value, (tuple, list))
                and len(value) <= 32
                and all(isinstance(item, str) for item in value)
            ):
                safe[key] = [item[:1000] for item in value]
        return safe

    def _approval_gate(self, operation: str, details: Mapping[str, Any]) -> bool:
        context = self.agent.tools.execution_context
        session_id = context.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return False
        with self._condition:
            task_id = self._session_to_task.get(session_id)
            record = self._records.get(task_id) if task_id else None
            if record is None or record.cancellation_event.is_set() or self._closed:
                return False
            approval_id = str(uuid.uuid4())
            pending = _PendingApproval(
                approval_id=approval_id,
                task_id=record.task_id,
                session_id=session_id,
                operation=str(operation)[:100],
                details=self._safe_approval_details(details),
                created_at=time.time(),
            )
            self._pending_approvals[approval_id] = pending
            record.status = "waiting_approval"
            self._save_record(record)
            self._publish_locked(
                record,
                "task.waiting_approval",
                {"approval_id": approval_id, "operation": pending.operation},
            )

        deadline = time.monotonic() + self.approval_timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or pending.signal.wait(min(0.2, remaining)):
                break
            if record.cancellation_event.is_set() or self._closed:
                break

        approved = pending.approved is True and not record.cancellation_event.is_set()
        with self._condition:
            self._pending_approvals.pop(approval_id, None)
            if record.status == "waiting_approval":
                record.status = (
                    "cancelling" if record.cancellation_event.is_set() else "running"
                )
                self._save_record(record)
            self._publish_locked(
                record,
                "task.progress",
                {
                    "stage": "approval_resolved",
                    "approval_id": approval_id,
                    "approved": approved,
                },
            )
        return approved

    def pending_approvals(self) -> list[dict[str, Any]]:
        with self._condition:
            return [
                {
                    "approval_id": item.approval_id,
                    "task_id": item.task_id,
                    "session_id": item.session_id,
                    "operation": item.operation,
                    "details": dict(item.details),
                    "created_at": item.created_at,
                }
                for item in sorted(
                    self._pending_approvals.values(),
                    key=lambda request: request.created_at,
                )
            ]

    def answer_approval(self, approval_id: str, *, approved: bool) -> dict[str, Any]:
        if not isinstance(approved, bool):
            raise RuntimeAPIError("approved must be a boolean")
        with self._condition:
            request = self._pending_approvals.get(approval_id)
            if request is None:
                raise RuntimeAPIError("Approval request not found or already resolved")
            if request.approved is not None:
                if request.approved != approved:
                    raise RuntimeAPIError("Approval request has already been resolved")
            else:
                request.approved = approved
                request.signal.set()
                self._condition.notify_all()
            return {
                "approval_id": request.approval_id,
                "task_id": request.task_id,
                "session_id": request.session_id,
                "status": "approved" if approved else "denied",
            }

    def get_interaction(self, interaction_id: str) -> dict[str, Any]:
        manager = self.agent.tools.interaction_manager
        if manager is None:
            raise RuntimeAPIError("User interactions are not configured")
        try:
            request = manager.request(interaction_id)
        except InteractionError as exc:
            raise RuntimeAPIError(str(exc)) from exc
        return self._interaction_dict(request)

    @staticmethod
    def _interaction_dict(request: InteractionRequest) -> dict[str, Any]:
        return {
            "interaction_id": request.id,
            "session_id": request.session_id,
            "tool_call_id": request.tool_call_id,
            "kind": request.kind,
            "question": request.question,
            "choices": list(request.choices),
            "selection": request.selection,
            "allow_free_text": request.allow_free_text,
            "allow_cancel": request.allow_cancel,
            "status": request.status,
        }

    def answer_interaction(
        self, interaction_id: str, response: Mapping[str, Any]
    ) -> dict[str, Any]:
        manager = self.agent.tools.interaction_manager
        if manager is None:
            raise RuntimeAPIError("User interactions are not configured")
        try:
            saved = manager.answer(interaction_id, response)
            request = manager.request(interaction_id)
        except InteractionError as exc:
            raise RuntimeAPIError(str(exc)) from exc

        resumed_task_id: str | None = None
        if saved.get("status") == "cancelled":
            with self._condition:
                record = next(
                    (
                        item
                        for item in self._records.values()
                        if item.session_id == request.session_id
                        and item.status == "waiting_user"
                    ),
                    None,
                )
                if record is not None and request.session_id in self._active_sessions:
                    record.cancellation_event.set()
                    record.status = "cancelling"
                    record.resume_after_waiting = False
                    self._save_record(record)
                elif record is not None:
                    record.status = "cancelled"
                    record.finished_at = time.time()
                    record.result = AgentResult(
                        record.session_id,
                        "cancelled",
                        "Task cancelled while waiting for a user response.",
                        record.model_calls,
                        record.usage,
                    )
                    self._save_record(record)
                    self._publish_locked(
                        record,
                        "task.cancelled",
                        {
                            "model_calls": record.model_calls,
                            "usage": self._usage_dict(record.usage),
                        },
                    )
            return {"interaction": saved, "task_id": record.task_id if record else None}

        with self._condition:
            record = next(
                (
                    item
                    for item in self._records.values()
                    if item.session_id == request.session_id
                    and item.status in {"waiting_user", "running"}
                ),
                None,
            )
            if record is not None and request.session_id in self._active_sessions:
                record.resume_after_waiting = True
                resumed_task_id = record.task_id
            elif record is not None:
                if self._active_task_count() >= self.max_tasks:
                    raise RuntimeAPIError("Runtime task capacity has been reached")
                record.status = "queued"
                record.finished_at = None
                record.error_type = None
                record.result = None
                record.cancellation_event.clear()
                self._save_record(record)
                self._schedule_locked(record, task_text=None, resume=True)
                resumed_task_id = record.task_id
        if resumed_task_id is None:
            resumed = self.resume_session(request.session_id)
            resumed_task_id = resumed["task_id"]
        return {
            "interaction": saved,
            "task_id": resumed_task_id,
            "status": "resuming",
        }

    def _on_agent_event(self, event: AgentEvent) -> None:
        with self._condition:
            task_id = self._session_to_task.get(event.session_id)
            record = self._records.get(task_id) if task_id else None
            if record is None:
                return
            details = event.detail
            if event.type == "model_request":
                self._publish_locked(
                    record,
                    "task.progress",
                    {
                        "stage": "model_request",
                        "request_id": str(details.get("request_id", ""))[:64],
                        "approximate_input_tokens": max(
                            0, int(details.get("approximate_input_tokens", 0))
                        ),
                    },
                )
            elif event.type == "model_response":
                usage = details.get("usage", {})
                if isinstance(usage, Mapping):
                    safe_usage = {
                        key: value
                        for key, value in usage.items()
                        if key in {"input_tokens", "output_tokens", "total_tokens"}
                        and isinstance(value, int)
                        and not isinstance(value, bool)
                        and value >= 0
                    }
                    self._publish_locked(
                        record,
                        "usage.updated",
                        {
                            "model_calls": max(0, int(details.get("model_calls", 0))),
                            "usage": safe_usage,
                        },
                    )
                self._publish_locked(
                    record,
                    "task.progress",
                    {
                        "stage": "model_response",
                        "tool_calls": max(0, int(details.get("tool_calls", 0))),
                    },
                )
            elif event.type == "tool_started":
                self._publish_locked(
                    record,
                    "task.tool.started",
                    {
                        "tool_name": str(details.get("tool", ""))[:100],
                        "tool_call_id": str(details.get("call_id", ""))[:128],
                    },
                )
            elif event.type == "tool_result":
                self._publish_locked(
                    record,
                    "task.tool.completed",
                    {
                        "tool_name": str(details.get("tool", ""))[:100],
                        "tool_call_id": str(details.get("call_id", ""))[:128],
                        "is_error": bool(details.get("is_error", False)),
                    },
                )
            elif event.type == "interaction_pending":
                record.status = "waiting_user"
                self._save_record(record)
                self._publish_locked(
                    record,
                    "task.waiting_user",
                    {"interaction_id": str(details.get("interaction_id", ""))[:64]},
                )
            elif event.type == "tool_batch_completed":
                self._publish_locked(
                    record,
                    "task.progress",
                    {
                        "stage": "tools_completed",
                        "tool_count": max(0, int(details.get("count", 0))),
                        "interrupted": bool(details.get("interrupted", False)),
                    },
                )
            elif event.type == "mcp_progress":
                progress = {
                    key: value
                    for key, value in details.items()
                    if key in {"progress", "total"}
                    and isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and (isinstance(value, int) or math.isfinite(value))
                    and value >= 0
                }
                payload: dict[str, Any] = {
                    "stage": "mcp_progress",
                    "server": str(details.get("server", ""))[:64],
                    "tool_call_id": str(details.get("tool_call_id", ""))[:128],
                    **progress,
                }
                message = details.get("message")
                if isinstance(message, str):
                    payload["message"] = message[:256]
                self._publish_locked(record, "task.progress", payload)
            elif event.type in {
                "budget_exhausted",
                "model_request_recovered",
                "model_request_needs_review",
            }:
                self._publish_locked(
                    record,
                    "task.progress",
                    {"stage": event.type[:80]},
                )

    def _run_task(self, task_id: str, task_text: str | None, resume: bool) -> None:
        record = self._get_record(task_id)
        rescheduled = False
        with self._condition:
            record.status = "running"
            record.started_at = record.started_at or time.time()
            record.finished_at = None
            self._save_record(record)
            self._publish_locked(
                record,
                "task.started",
                {"resumed": resume},
            )
        try:
            result = self.agent.run(
                task_text,
                session_id=record.session_id if resume else None,
                new_session_id=None if resume else record.session_id,
                skills=record.skills,
                cancellation_event=record.cancellation_event,
            )
            with self._condition:
                record.result = result
                record.model_calls = result.model_calls
                record.usage = result.usage
                record.error_type = None
                if result.status == "waiting_for_user" and record.resume_after_waiting:
                    record.resume_after_waiting = False
                    record.status = "queued"
                    self._save_record(record)
                    self._active_sessions.discard(record.session_id)
                    self._schedule_locked(record, task_text=None, resume=True)
                    rescheduled = True
                    return
                record.status = (
                    "waiting_user"
                    if result.status == "waiting_for_user"
                    else result.status
                )
                if record.status != "waiting_user":
                    record.finished_at = time.time()
                self._save_record(record)
                self._condition.notify_all()
                if record.status == "completed":
                    self._publish_locked(
                        record,
                        "task.completed",
                        {
                            "model_calls": result.model_calls,
                            "usage": self._usage_dict(result.usage),
                        },
                    )
                elif record.status == "cancelled":
                    self._publish_locked(
                        record,
                        "task.cancelled",
                        {
                            "model_calls": result.model_calls,
                            "usage": self._usage_dict(result.usage),
                        },
                    )
                elif record.status != "waiting_user":
                    record.error_type = record.status
                    self._save_record(record)
                    self._publish_locked(
                        record,
                        "task.failed",
                        {"status": record.status, "error_type": record.error_type},
                    )
        except Exception as exc:  # noqa: BLE001 - isolate task failures without leaking messages.
            with self._condition:
                cancelled = record.cancellation_event.is_set()
                record.status = "cancelled" if cancelled else "failed"
                record.finished_at = time.time()
                record.error_type = None if cancelled else type(exc).__name__[:128]
                record.result = None
                try:
                    self._save_record(record)
                    if cancelled:
                        self._publish_locked(
                            record,
                            "task.cancelled",
                            {
                                "model_calls": record.model_calls,
                                "usage": self._usage_dict(record.usage),
                            },
                        )
                    else:
                        self._publish_locked(
                            record,
                            "task.failed",
                            {"status": "failed", "error_type": record.error_type},
                        )
                except Exception:  # noqa: BLE001, S110 - persistence failure must not leak a raw error.
                    pass
        finally:
            with self._condition:
                if not rescheduled:
                    self._active_sessions.discard(record.session_id)
                self._condition.notify_all()

    def subscribe_events(
        self,
        task_id: str,
        *,
        after_event_id: int = 0,
        heartbeat_seconds: float = 15.0,
    ) -> Iterator[RuntimeEvent | None]:
        """Replay persisted events then yield new events; ``None`` is a heartbeat."""
        if (
            not isinstance(after_event_id, int)
            or isinstance(after_event_id, bool)
            or after_event_id < 0
        ):
            raise RuntimeAPIError("after_event_id must be a non-negative integer")
        if (
            isinstance(heartbeat_seconds, bool)
            or not isinstance(heartbeat_seconds, (int, float))
            or heartbeat_seconds <= 0
            or heartbeat_seconds > 60
        ):
            raise RuntimeAPIError("heartbeat_seconds must be between 0 and 60")
        record = self._get_record(task_id)
        cursor = after_event_id
        while True:
            rows = self.store.list_events(record.session_id, after_id=cursor, limit=500)
            if rows:
                for row in rows:
                    cursor = row["id"]
                    detail = row.get("detail", {})
                    if (
                        not isinstance(detail, Mapping)
                        or detail.get("task_id") != task_id
                    ):
                        continue
                    payload = detail.get("payload", {})
                    if not isinstance(payload, Mapping):
                        payload = {}
                    yield RuntimeEvent(
                        id=int(row["id"]),
                        task_id=task_id,
                        session_id=record.session_id,
                        timestamp=float(detail.get("timestamp", row["created_at"])),
                        event_type=str(row["event_type"]),
                        payload=dict(payload),
                    )
                continue
            with self._condition:
                latest = self._records.get(task_id, record)
                if latest.status in self._TERMINAL_STATUSES:
                    return
                self._condition.wait(float(heartbeat_seconds))
                if self._closed:
                    return
            yield None

    def close(self, *, wait: bool = True) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            for record in self._records.values():
                if record.status in {
                    "queued",
                    "running",
                    "waiting_approval",
                    "cancelling",
                }:
                    record.cancellation_event.set()
            for request in self._pending_approvals.values():
                request.approved = False
                request.signal.set()
            self._condition.notify_all()
        self.agent.remove_event_listener(self._on_agent_event)
        self.agent.tools.permissions.approval_callback = (
            self._previous_approval_callback
        )
        self._executor.shutdown(wait=wait, cancel_futures=True)
