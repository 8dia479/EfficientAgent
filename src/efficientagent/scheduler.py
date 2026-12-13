"""Conservative model-call scheduler: budgets, pacing, and exact in-flight dedupe."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from concurrent.futures import Future
from typing import Any

from .errors import ModelCallLimitExceeded
from .models import ModelRequest, ModelResponse
from .providers.base import LLMProvider


class ModelScheduler:
    """Share one call budget and pacing policy across agents using this instance.

    Completed generations are never cached. Identical requests are coalesced only
    while a matching request is currently in flight.
    """

    def __init__(
        self,
        provider: LLMProvider,
        *,
        max_calls_per_task: int = 24,
        max_total_calls: int = 100,
        max_concurrency: int = 1,
        min_call_interval_seconds: float = 0.0,
    ) -> None:
        if min(max_calls_per_task, max_total_calls, max_concurrency) <= 0:
            raise ValueError("call budgets and concurrency must be positive")
        if min_call_interval_seconds < 0:
            raise ValueError("min_call_interval_seconds cannot be negative")
        self.provider = provider
        self.max_calls_per_task = max_calls_per_task
        self.max_total_calls = max_total_calls
        self.min_call_interval_seconds = min_call_interval_seconds
        self._lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._semaphore = threading.BoundedSemaphore(max_concurrency)
        self._task_calls: dict[str, int] = {}
        self._total_calls = 0
        self._inflight: dict[str, Future[ModelResponse]] = {}
        self._last_request_at = 0.0

    @staticmethod
    def _key(task_id: str, request: ModelRequest) -> str:
        payload: dict[str, Any] = {
            "task_id": task_id,
            "messages": [
                {
                    "role": message.role,
                    "content": message.content,
                    "name": message.name,
                    "tool_call_id": message.tool_call_id,
                    "tool_calls": [
                        {
                            "id": call.id,
                            "name": call.name,
                            "arguments": dict(call.arguments),
                        }
                        for call in message.tool_calls
                    ],
                }
                for message in request.messages
            ],
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": dict(tool.parameters),
                }
                for tool in request.tools
            ],
            "temperature": request.temperature,
            "max_output_tokens": request.max_output_tokens,
        }
        canonical = json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def restore_task_usage(self, task_id: str, call_count: int) -> None:
        """Restore durable per-task usage without double-counting process-global calls."""
        if call_count < 0:
            raise ValueError("call_count cannot be negative")
        with self._lock:
            self._task_calls[task_id] = max(
                self._task_calls.get(task_id, 0), call_count
            )

    def calls_for(self, task_id: str) -> int:
        with self._lock:
            return self._task_calls.get(task_id, 0)

    @property
    def total_calls(self) -> int:
        with self._lock:
            return self._total_calls

    def complete(self, task_id: str, request: ModelRequest) -> ModelResponse:
        key = self._key(task_id, request)
        with self._lock:
            shared = self._inflight.get(key)
            leader = shared is None
            if leader:
                task_calls = self._task_calls.get(task_id, 0)
                if task_calls >= self.max_calls_per_task:
                    raise ModelCallLimitExceeded(
                        f"Task model-call budget exhausted ({self.max_calls_per_task})"
                    )
                if self._total_calls >= self.max_total_calls:
                    raise ModelCallLimitExceeded(
                        f"Process model-call budget exhausted ({self.max_total_calls})"
                    )
                shared = Future()
                self._inflight[key] = shared
                self._task_calls[task_id] = task_calls + 1
                self._total_calls += 1

        assert shared is not None
        if not leader:
            return shared.result()

        try:
            with self._semaphore:
                self._pace()
                result = self.provider.complete(request)
            shared.set_result(result)
            return result
        except BaseException as exc:
            shared.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)

    def _pace(self) -> None:
        if not self.min_call_interval_seconds:
            return
        with self._rate_lock:
            now = time.monotonic()
            wait_for = self.min_call_interval_seconds - (now - self._last_request_at)
            if wait_for > 0:
                time.sleep(wait_for)
            self._last_request_at = time.monotonic()
