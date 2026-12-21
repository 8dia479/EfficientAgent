"""Multi-step coding-agent runtime with batched tools and resumable checkpoints."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .context import BASE_SYSTEM_PROMPT, ContextManager
from .errors import ModelCallLimitExceeded, ProviderError, SessionError
from .models import Message, ModelRequest, ModelResponse, ToolCall, Usage
from .scheduler import ModelScheduler
from .skills import SkillManager
from .storage import SessionStore
from .tools import ToolEngine, ToolResult


@dataclass(frozen=True)
class AgentEvent:
    type: str
    session_id: str
    detail: dict[str, Any]


@dataclass(frozen=True)
class AgentResult:
    session_id: str
    status: str
    text: str
    model_calls: int
    usage: Usage


class AgentRuntime:
    """Shared execution core; UIs should call this API instead of reimplementing it."""

    def __init__(
        self,
        *,
        project_root: Path,
        scheduler: ModelScheduler,
        tools: ToolEngine,
        store: SessionStore,
        context: ContextManager | None = None,
        model_name: str = "",
        max_model_calls: int = 24,
        skill_manager: SkillManager | None = None,
        event_callback: Callable[[AgentEvent], None] | None = None,
    ) -> None:
        self.project_root = Path(project_root).resolve(strict=True)
        self.scheduler = scheduler
        self.tools = tools
        self.store = store
        self.tools.attach_session_store(store)
        self.context = context or ContextManager()
        self.model_name = model_name
        self.max_model_calls = max_model_calls
        self.skill_manager = skill_manager
        self.event_callback = event_callback

    def _emit(self, event_type: str, session_id: str, **detail: Any) -> None:
        if self.event_callback:
            self.event_callback(AgentEvent(event_type, session_id, detail))

    def _system_message(self, skill_names: tuple[str, ...]) -> Message:
        guidance = self.context.load_project_guidance(self.project_root)
        skills = (
            self.skill_manager.render(skill_names)
            if self.skill_manager and skill_names
            else ""
        )
        system = (
            f"{BASE_SYSTEM_PROMPT}\n\nWorkspace: {self.project_root}{guidance}{skills}"
        )
        return Message(role="system", content=system)

    def run(
        self,
        task: str | None = None,
        *,
        session_id: str | None = None,
        skills: tuple[str, ...] = (),
    ) -> AgentResult:
        is_resume = session_id is not None
        if is_resume:
            saved = self.store.load_session(session_id)
            if saved is None:
                raise SessionError(f"Session not found: {session_id}")
            if Path(saved["project_root"]).resolve() != self.project_root:
                raise SessionError(
                    "Session project root does not match the selected workspace"
                )
            if task and task != saved["task"]:
                raise SessionError(
                    "Resume task text must be omitted or exactly match the original task"
                )
            session_id = saved["id"]
            task_text = saved["task"]
            messages: list[Message] = saved["messages"]
            call_count = int(saved["call_count"])
            usage_values = saved["usage"]
            usage = Usage(
                input_tokens=int(usage_values.get("input_tokens", 0)),
                output_tokens=int(usage_values.get("output_tokens", 0)),
                total_tokens=int(usage_values.get("total_tokens", 0)),
            )
            if not messages:
                raise SessionError("Session has no saved messages")
            if saved["status"] == "completed":
                final_text = next(
                    (
                        item.content or ""
                        for item in reversed(messages)
                        if item.role == "assistant" and not item.tool_calls
                    ),
                    "",
                )
                return AgentResult(
                    session_id, "completed", final_text, call_count, usage
                )
        else:
            if not task or not task.strip():
                raise ValueError("task must be a non-empty string")
            session_id = session_id or str(uuid.uuid4())
            task_text = task.strip()
            messages = [
                self._system_message(skills),
                Message(role="user", content=task_text),
            ]
            call_count = 0
            usage = Usage()

        assert session_id is not None
        self.scheduler.restore_task_usage(session_id, call_count)
        if is_resume:
            call_count, usage, recovered_result = self._recover_model_request(
                session_id, task_text, messages, call_count, usage
            )
            if recovered_result is not None:
                return recovered_result
        self._checkpoint(session_id, task_text, messages, call_count, usage, "running")
        self._emit(
            "session_started" if not is_resume else "session_resumed",
            session_id,
            task=task_text,
        )

        active_model_request_id: str | None = None
        try:
            while True:
                last = messages[-1]
                if last.role == "assistant" and last.tool_calls:
                    tool_messages, interrupted, interaction_id = (
                        self._execute_tool_batch(session_id, last.tool_calls)
                    )
                    if interaction_id is not None:
                        text = (
                            "Waiting for your response before the Agent can continue. "
                            f"Interaction ID: {interaction_id}"
                        )
                        self._checkpoint(
                            session_id,
                            task_text,
                            messages,
                            call_count,
                            usage,
                            "waiting_for_user",
                        )
                        self._emit(
                            "interaction_pending",
                            session_id,
                            interaction_id=interaction_id,
                        )
                        return AgentResult(
                            session_id, "waiting_for_user", text, call_count, usage
                        )
                    messages.extend(tool_messages)
                    self._checkpoint(
                        session_id, task_text, messages, call_count, usage, "running"
                    )
                    self._emit(
                        "tool_batch_completed",
                        session_id,
                        count=len(tool_messages),
                        interrupted=interrupted,
                    )
                    if interrupted:
                        text = "A side-effecting tool was interrupted and was not replayed. Inspect the workspace, then start a new task or resolve the operation manually."
                        self._checkpoint(
                            session_id,
                            task_text,
                            messages,
                            call_count,
                            usage,
                            "needs_review",
                        )
                        return AgentResult(
                            session_id, "needs_review", text, call_count, usage
                        )
                    continue

                if call_count >= self.max_model_calls:
                    status = "call_budget_exhausted"
                    text = f"Model-call budget exhausted ({self.max_model_calls}). Resume this session after increasing the configured budget."
                    self._checkpoint(
                        session_id, task_text, messages, call_count, usage, status
                    )
                    self._emit("budget_exhausted", session_id, model_calls=call_count)
                    return AgentResult(session_id, status, text, call_count, usage)

                tool_definitions = self.tools.select_definitions(task_text, messages)
                prepared = self.context.prepare(messages, tool_definitions)
                request = ModelRequest(messages=prepared, tools=tool_definitions)
                approximate_tokens = self.context.estimate_tokens(
                    prepared
                ) + self.context.estimate_tool_tokens(tool_definitions)
                request_id = str(uuid.uuid4())
                self.store.begin_model_request(
                    request_id=request_id,
                    session_id=session_id,
                    request_sha256=self.scheduler.request_fingerprint(request),
                    provider=type(self.scheduler.provider).__name__,
                    model=self.model_name,
                    base_message_count=len(messages),
                )
                active_model_request_id = request_id
                self._emit(
                    "model_request",
                    session_id,
                    request_id=request_id,
                    status="pending",
                    approximate_input_tokens=approximate_tokens,
                )

                def mark_submitted(model_request_id: str = request_id) -> None:
                    self.store.mark_model_request_submitted(
                        model_request_id,
                        call_count=self.scheduler.calls_for(session_id),
                    )

                response = self.scheduler.complete(
                    session_id, request, on_submitted=mark_submitted
                )
                call_count = self.scheduler.calls_for(session_id)
                next_usage = usage + response.usage
                response_data = self._model_response_to_dict(response)
                self.store.complete_model_request(
                    request_id,
                    response=response_data,
                    call_count_after=call_count,
                    usage_after={
                        "input_tokens": next_usage.input_tokens,
                        "output_tokens": next_usage.output_tokens,
                        "total_tokens": next_usage.total_tokens,
                    },
                )
                active_model_request_id = None
                usage = next_usage
                assistant = Message(
                    role="assistant",
                    content=response.content,
                    tool_calls=response.tool_calls,
                )
                messages.append(assistant)
                self._checkpoint(
                    session_id, task_text, messages, call_count, usage, "running"
                )
                self._emit(
                    "model_response",
                    session_id,
                    model_calls=call_count,
                    tool_calls=len(response.tool_calls),
                    usage=usage.__dict__,
                )
                self._emit(
                    "scheduler_metrics",
                    session_id,
                    metrics=self.scheduler.metrics_snapshot(),
                )

                if not response.tool_calls:
                    final_text = response.content or ""
                    self._checkpoint(
                        session_id, task_text, messages, call_count, usage, "completed"
                    )
                    self._emit("session_completed", session_id, model_calls=call_count)
                    return AgentResult(
                        session_id, "completed", final_text, call_count, usage
                    )
        except ModelCallLimitExceeded as exc:
            needs_review = (
                self._settle_model_request_failure(active_model_request_id, exc)
                if active_model_request_id is not None
                else False
            )
            call_count = self.scheduler.calls_for(session_id)
            status = "needs_review" if needs_review else "call_budget_exhausted"
            self._checkpoint(session_id, task_text, messages, call_count, usage, status)
            if needs_review:
                text = (
                    "A submitted model request may have been processed. It was not "
                    "automatically replayed; review provider/session state before starting a new task."
                )
                return AgentResult(session_id, status, text, call_count, usage)
            return AgentResult(
                session_id, "call_budget_exhausted", str(exc), call_count, usage
            )
        except BaseException as exc:
            needs_review = (
                self._settle_model_request_failure(active_model_request_id, exc)
                if active_model_request_id is not None
                else False
            )
            call_count = self.scheduler.calls_for(session_id)
            self._checkpoint(
                session_id,
                task_text,
                messages,
                call_count,
                usage,
                "needs_review" if needs_review else "failed",
            )
            raise

    def resume(self, session_id: str) -> AgentResult:
        return self.run(None, session_id=session_id)

    @staticmethod
    def _model_response_to_dict(response: ModelResponse) -> dict[str, Any]:
        return {
            "content": response.content,
            "tool_calls": [
                {
                    "id": call.id,
                    "name": call.name,
                    "arguments": dict(call.arguments),
                }
                for call in response.tool_calls
            ],
            "usage": {
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "total_tokens": response.usage.total_tokens,
            },
            "finish_reason": response.finish_reason,
        }

    @staticmethod
    def _usage_from_mapping(value: Mapping[str, Any]) -> Usage:
        counts: dict[str, int] = {}
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            count = value.get(key, 0)
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise SessionError("Stored model-request usage is malformed")
            counts[key] = count
        return Usage(**counts)

    @classmethod
    def _model_response_from_dict(cls, value: Any) -> ModelResponse:
        if not isinstance(value, Mapping):
            raise SessionError("Stored model response is missing or malformed")
        content = value.get("content")
        if content is not None and not isinstance(content, str):
            raise SessionError("Stored model response content is malformed")
        raw_calls = value.get("tool_calls", [])
        if not isinstance(raw_calls, list):
            raise SessionError("Stored model response tool calls are malformed")
        calls: list[ToolCall] = []
        for raw in raw_calls:
            if (
                not isinstance(raw, Mapping)
                or not isinstance(raw.get("id"), str)
                or not isinstance(raw.get("name"), str)
                or not isinstance(raw.get("arguments", {}), Mapping)
            ):
                raise SessionError("Stored model response tool call is malformed")
            calls.append(
                ToolCall(
                    id=raw["id"],
                    name=raw["name"],
                    arguments=dict(raw.get("arguments", {})),
                )
            )
        raw_usage = value.get("usage", {})
        if not isinstance(raw_usage, Mapping):
            raise SessionError("Stored model response usage is malformed")
        finish_reason = value.get("finish_reason")
        if finish_reason is not None and not isinstance(finish_reason, str):
            raise SessionError("Stored model response finish reason is malformed")
        return ModelResponse(
            content=content,
            tool_calls=tuple(calls),
            usage=cls._usage_from_mapping(raw_usage),
            finish_reason=finish_reason,
        )

    def _recover_model_request(
        self,
        session_id: str,
        task: str,
        messages: list[Message],
        call_count: int,
        usage: Usage,
    ) -> tuple[int, Usage, AgentResult | None]:
        record = self.store.latest_model_request(session_id)
        if record is None:
            return call_count, usage, None

        status = record["status"]
        request_id = record["request_id"]
        if status == "pending":
            self.store.mark_model_request_failed(
                request_id,
                error_type="ProcessInterruptedBeforeSubmission",
                error_message="The prepared request was not submitted and may be retried.",
            )
            self._emit(
                "model_request_recovered",
                session_id,
                request_id=request_id,
                status="failed",
                safe_to_retry=True,
            )
            return call_count, usage, None

        if status in {"submitted", "interrupted"}:
            self.store.mark_model_request_needs_review(
                request_id,
                error_type="ProcessInterruptedAfterSubmission",
                error_message="The provider may have processed this request; it was not replayed.",
            )
            status = "needs_review"

        if status == "needs_review":
            submitted_count = record.get("call_count_submitted")
            if isinstance(submitted_count, int) and not isinstance(
                submitted_count, bool
            ):
                call_count = max(call_count, submitted_count)
                self.scheduler.restore_task_usage(session_id, call_count)
            self._checkpoint(
                session_id, task, messages, call_count, usage, "needs_review"
            )
            text = (
                "A model request may have been processed before the runtime stopped. "
                "It was not automatically replayed; review provider/session state before starting a new task."
            )
            self._emit(
                "model_request_needs_review",
                session_id,
                request_id=request_id,
                status="needs_review",
            )
            return (
                call_count,
                usage,
                AgentResult(session_id, "needs_review", text, call_count, usage),
            )

        if status == "failed":
            return call_count, usage, None
        if status != "completed":
            raise SessionError(f"Unknown model request state: {status}")

        response = self._model_response_from_dict(record.get("response"))
        base_count = record.get("base_message_count")
        if (
            not isinstance(base_count, int)
            or isinstance(base_count, bool)
            or base_count < 0
        ):
            raise SessionError("Stored model request message position is malformed")
        assistant = Message(
            role="assistant",
            content=response.content,
            tool_calls=response.tool_calls,
        )
        if len(messages) < base_count:
            raise SessionError("Saved messages precede the completed model request")
        if len(messages) == base_count:
            messages.append(assistant)
        elif messages[base_count] != assistant:
            raise SessionError(
                "Saved messages do not match the completed model response; manual review is required"
            )

        saved_call_count = record.get("call_count_after")
        if not isinstance(saved_call_count, int) or isinstance(saved_call_count, bool):
            raise SessionError("Stored completed model request has no call count")
        call_count = max(call_count, saved_call_count)
        usage_after = record.get("usage_after")
        if not isinstance(usage_after, Mapping):
            raise SessionError("Stored completed model request has no usage checkpoint")
        usage = self._usage_from_mapping(usage_after)
        self.scheduler.restore_task_usage(session_id, call_count)
        self._checkpoint(session_id, task, messages, call_count, usage, "running")
        self._emit(
            "model_request_recovered",
            session_id,
            request_id=request_id,
            status="completed",
            tool_calls=len(response.tool_calls),
        )
        if not response.tool_calls:
            final_text = response.content or ""
            self._checkpoint(session_id, task, messages, call_count, usage, "completed")
            self._emit(
                "session_completed",
                session_id,
                model_calls=call_count,
                recovered=True,
            )
            return (
                call_count,
                usage,
                AgentResult(session_id, "completed", final_text, call_count, usage),
            )
        return call_count, usage, None

    def _settle_model_request_failure(
        self, request_id: str, error: BaseException
    ) -> bool:
        record = self.store.get_model_request(request_id)
        if record is None:
            return False
        status = record["status"]
        if status == "pending":
            self.store.mark_model_request_failed(
                request_id,
                error_type=type(error).__name__,
                error_message="The provider request was not submitted.",
            )
            return False
        if status == "submitted":
            if isinstance(error, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                self.store.mark_model_request_interrupted(
                    request_id,
                    error_type=type(error).__name__,
                    error_message="Runtime interruption after submission; completion is unknown.",
                )
                return True
            if isinstance(error, ProviderError) and error.status_code is not None:
                status_code = error.status_code
                if (
                    error.retry_count == 0
                    and 400 <= status_code < 500
                    and status_code not in {408, 409, 425, 429}
                ):
                    self.store.mark_model_request_failed(
                        request_id,
                        error_type=f"ProviderHTTP{status_code}",
                        error_message="Provider rejected the request without a model response.",
                    )
                    return False
            self.store.mark_model_request_needs_review(
                request_id,
                error_type=type(error).__name__,
                error_message="The provider may have processed the request; no response was durably recorded.",
            )
            return True
        if status in {"interrupted", "needs_review"}:
            self.store.mark_model_request_needs_review(
                request_id,
                error_type=type(error).__name__,
                error_message="The provider may have processed the request; it was not replayed.",
            )
            return True
        return False

    def _execute_tool_batch(
        self, session_id: str, calls: tuple
    ) -> tuple[list[Message], bool, str | None]:
        pending = []
        results: dict[str, ToolResult] = {}
        interrupted = False
        for call in calls:
            definition = self.tools.definition(call.name)
            read_only = bool(definition.read_only) if definition else True
            prior = self.store.begin_tool_run(
                session_id=session_id, call=call, read_only=read_only
            )
            if prior is None:
                pending.append(call)
                continue
            if prior["status"] == "completed" and prior.get("result"):
                result_data = prior["result"]
                results[call.id] = ToolResult(
                    call_id=call.id,
                    name=call.name,
                    content=result_data.get("content", ""),
                    is_error=bool(result_data.get("is_error", False)),
                )
                continue
            if prior["status"] == "pending" and read_only:
                pending.append(call)
                continue
            if prior["status"] == "pending" and not read_only:
                output = {
                    "content": "Interrupted during a side-effecting operation; it was not automatically replayed. Inspect the workspace before retrying.",
                    "is_error": True,
                }
                self.store.mark_tool_interrupted(session_id, call.id, output)
                results[call.id] = ToolResult(
                    call.id, call.name, output["content"], True
                )
                interrupted = True
                continue
            if prior["status"] == "interrupted":
                result_data = prior.get("result") or {}
                results[call.id] = ToolResult(
                    call.id,
                    call.name,
                    result_data.get("content", "Operation needs review"),
                    True,
                )
                interrupted = True
                continue
            results[call.id] = ToolResult(
                call.id,
                call.name,
                "Tool execution state is unknown; inspect before retrying.",
                True,
            )
            interrupted = True

        # ask_user is a control-flow barrier. Never execute the remaining model
        # batch or make another model call while one of its questions is pending.
        ask_calls = [call for call in pending if call.name == "ask_user"]
        for call in ask_calls:
            result = self.tools.execute_one(
                call, execution_context={"session_id": session_id}
            )
            if result.pending:
                return [], interrupted, result.interaction_id
            results[call.id] = result
            self.store.complete_tool_run(
                session_id,
                result.call_id,
                {"content": result.content, "is_error": result.is_error},
            )
            self._emit(
                "tool_result",
                session_id,
                tool=result.name,
                call_id=result.call_id,
                is_error=result.is_error,
            )

        pending = [call for call in pending if call.name != "ask_user"]
        if pending:
            batch_results = self.tools.execute_batch(
                pending, execution_context={"session_id": session_id}
            )
            for result in batch_results:
                if result.pending:
                    return [], interrupted, result.interaction_id
                results[result.call_id] = result
                self.store.complete_tool_run(
                    session_id,
                    result.call_id,
                    {"content": result.content, "is_error": result.is_error},
                )
                self._emit(
                    "tool_result",
                    session_id,
                    tool=result.name,
                    call_id=result.call_id,
                    is_error=result.is_error,
                )

        tool_messages = [
            Message(
                role="tool",
                tool_call_id=call.id,
                name=call.name,
                content=results[call.id].content,
            )
            for call in calls
        ]
        return tool_messages, interrupted, None

    def _checkpoint(
        self,
        session_id: str,
        task: str,
        messages: list[Message],
        call_count: int,
        usage: Usage,
        status: str,
    ) -> None:
        self.store.save_checkpoint(
            session_id=session_id,
            project_root=self.project_root,
            task=task,
            model=self.model_name,
            status=status,
            call_count=call_count,
            usage={
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "total_tokens": usage.total_tokens,
            },
            messages=messages,
        )
