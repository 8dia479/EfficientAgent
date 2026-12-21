"""Provider/model-aware inference scheduler with bounded queues and telemetry."""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any

from .errors import ModelCallLimitExceeded, ProviderError
from .models import ModelRequest, ModelResponse
from .providers.base import LLMProvider


@dataclass
class _InFlight:
    future: Future[ModelResponse]
    task_ids: set[str] = field(default_factory=set)
    submitted: bool = False
    submission_callbacks: list[Callable[[], None]] = field(default_factory=list)


@dataclass
class _ProviderLane:
    key: str
    max_concurrency: int
    initial_concurrency: int
    adaptive: bool
    min_interval_seconds: float
    max_pending_requests: int
    increase_after_successes: int
    active: int = 0
    pending: int = 0
    concurrency: int = 1
    next_start_at: float = 0.0
    blocked_until: float = 0.0
    header_interval_seconds: float = 0.0
    successes_since_change: int = 0
    requests: int = 0
    successes: int = 0
    failures: int = 0
    rejected: int = 0
    retries: int = 0
    rate_limited: int = 0
    started_at: float = field(default_factory=time.monotonic)
    total_queue_wait_seconds: float = 0.0
    total_latency_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    last_rate_limit_remaining: float | None = None
    last_rate_limit_reset_seconds: float | None = None
    latencies: deque[float] = field(default_factory=lambda: deque(maxlen=1024))
    queue_waits: deque[float] = field(default_factory=lambda: deque(maxlen=1024))


class ModelScheduler:
    """Share task/process budgets and coalesce exact in-flight provider requests.

    Each provider/model lane has an independently bounded queue and concurrency
    window. Adaptive lanes start at one active request and use additive increase,
    multiplicative decrease. Completed generations are never cached.
    """

    def __init__(
        self,
        provider: LLMProvider,
        *,
        max_calls_per_task: int = 24,
        max_total_calls: int = 100,
        max_concurrency: int = 1,
        min_call_interval_seconds: float = 0.0,
        max_pending_requests: int = 32,
        queue_timeout_seconds: float = 120.0,
        adaptive_concurrency: bool = True,
        adaptive_success_threshold: int = 4,
    ) -> None:
        if min(max_calls_per_task, max_total_calls, max_concurrency) <= 0:
            raise ValueError("call budgets and concurrency must be positive")
        if min_call_interval_seconds < 0 or not math.isfinite(
            min_call_interval_seconds
        ):
            raise ValueError(
                "min_call_interval_seconds must be finite and non-negative"
            )
        if max_pending_requests < 0:
            raise ValueError("max_pending_requests cannot be negative")
        if not 0.1 <= queue_timeout_seconds <= 3600:
            raise ValueError("queue_timeout_seconds must be between 0.1 and 3600")
        if adaptive_success_threshold <= 0:
            raise ValueError("adaptive_success_threshold must be positive")
        self.provider = provider
        self.max_calls_per_task = max_calls_per_task
        self.max_total_calls = max_total_calls
        self.max_concurrency = max_concurrency
        self.min_call_interval_seconds = float(min_call_interval_seconds)
        self.max_pending_requests = max_pending_requests
        self.queue_timeout_seconds = float(queue_timeout_seconds)
        self.adaptive_concurrency = bool(adaptive_concurrency)
        self.adaptive_success_threshold = adaptive_success_threshold
        self._condition = threading.Condition(threading.RLock())
        self._task_calls: dict[str, int] = {}
        self._total_calls = 0
        self._inflight: dict[str, _InFlight] = {}
        self._lanes: dict[str, _ProviderLane] = {}

    @staticmethod
    def _provider_key(provider: LLMProvider) -> str:
        value = getattr(provider, "scheduler_key", None)
        if callable(value):
            value = value()
        if isinstance(value, str) and value:
            return value[:512]
        model = getattr(provider, "model", None)
        if not isinstance(model, str):
            config = getattr(provider, "config", None)
            model = getattr(config, "model", "")
        return f"{provider.__class__.__module__}.{provider.__class__.__qualname__}:{model}"[
            :512
        ]

    @staticmethod
    def _key(provider_key: str, request: ModelRequest) -> str:
        payload: dict[str, Any] = {
            "provider_key": provider_key,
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

    def request_fingerprint(self, request: ModelRequest) -> str:
        """Return the digest used for exact in-flight request coalescing."""
        return self._key(self._provider_key(self.provider), request)

    def _lane_for(self, key: str) -> _ProviderLane:
        lane = self._lanes.get(key)
        if lane is None:
            initial = 1 if self.adaptive_concurrency else self.max_concurrency
            lane = _ProviderLane(
                key=key,
                max_concurrency=self.max_concurrency,
                initial_concurrency=initial,
                adaptive=self.adaptive_concurrency,
                min_interval_seconds=self.min_call_interval_seconds,
                max_pending_requests=self.max_pending_requests,
                increase_after_successes=self.adaptive_success_threshold,
                concurrency=initial,
            )
            self._lanes[key] = lane
        return lane

    def restore_task_usage(self, task_id: str, call_count: int) -> None:
        """Restore durable per-task usage without double-counting process-global calls."""
        if call_count < 0:
            raise ValueError("call_count cannot be negative")
        with self._condition:
            self._task_calls[task_id] = max(
                self._task_calls.get(task_id, 0), call_count
            )

    def calls_for(self, task_id: str) -> int:
        with self._condition:
            return self._task_calls.get(task_id, 0)

    @property
    def total_calls(self) -> int:
        with self._condition:
            return self._total_calls

    def _reserve_task_call(self, task_id: str) -> None:
        task_calls = self._task_calls.get(task_id, 0)
        if task_calls >= self.max_calls_per_task:
            raise ModelCallLimitExceeded(
                f"Task model-call budget exhausted ({self.max_calls_per_task})"
            )
        self._task_calls[task_id] = task_calls + 1

    def complete(
        self,
        task_id: str,
        request: ModelRequest,
        *,
        on_submitted: Callable[[], None] | None = None,
    ) -> ModelResponse:
        """Complete one generation; call ``on_submitted`` before provider I/O."""
        provider_key = self._provider_key(self.provider)
        key = self._key(provider_key, request)
        leader = False
        callback_now = False
        with self._condition:
            shared = self._inflight.get(key)
            if shared is not None:
                if task_id not in shared.task_ids:
                    self._reserve_task_call(task_id)
                    shared.task_ids.add(task_id)
                if on_submitted is not None:
                    if shared.submitted:
                        callback_now = True
                    else:
                        shared.submission_callbacks.append(on_submitted)
            else:
                lane = self._lane_for(provider_key)
                now = time.monotonic()
                can_start = (
                    lane.active + lane.pending < lane.concurrency
                    and now >= lane.blocked_until
                    and now >= lane.next_start_at
                )
                if not can_start and lane.pending >= lane.max_pending_requests:
                    lane.rejected += 1
                    raise ProviderError("Provider request queue is full")
                if self._total_calls >= self.max_total_calls:
                    raise ModelCallLimitExceeded(
                        f"Process model-call budget exhausted ({self.max_total_calls})"
                    )
                self._reserve_task_call(task_id)
                future: Future[ModelResponse] = Future()
                shared = _InFlight(future=future, task_ids={task_id})
                if on_submitted is not None:
                    shared.submission_callbacks.append(on_submitted)
                self._inflight[key] = shared
                lane.pending += 1
                self._total_calls += 1
                leader = True

        if not leader:
            if callback_now and on_submitted is not None:
                on_submitted()
            return shared.future.result(timeout=self.queue_timeout_seconds + 600)

        lane = self._lane_for(provider_key)
        queued_at = time.monotonic()
        try:
            self._acquire(lane, queued_at)
            request_started = time.monotonic()
            observed_retries = 0

            def retry_observer(
                status_code: int | None, retry_after_seconds: float | None
            ) -> None:
                nonlocal observed_retries
                observed_retries += 1
                self._observe_retry(lane, status_code, retry_after_seconds)

            try:
                with self._condition:
                    shared.submitted = True
                    submission_callbacks = tuple(shared.submission_callbacks)
                    shared.submission_callbacks.clear()
                for callback in submission_callbacks:
                    callback()
                complete_with_observer = getattr(
                    self.provider, "complete_with_observer", None
                )
                if callable(complete_with_observer):
                    result = complete_with_observer(request, retry_observer)
                else:
                    result = self.provider.complete(request)
            except BaseException as exc:
                self._release_failure(
                    lane,
                    time.monotonic() - request_started,
                    exc,
                    observed_retries=observed_retries,
                )
                raise
            self._release_success(
                lane,
                time.monotonic() - request_started,
                result,
                observed_retries=observed_retries,
            )
            shared.future.set_result(result)
            return result
        except BaseException as exc:
            if not shared.future.done():
                shared.future.set_exception(exc)
                # Retrieve a leader-only exception to avoid an unobserved Future warning.
                shared.future.exception()
            raise
        finally:
            with self._condition:
                self._inflight.pop(key, None)

    def _acquire(self, lane: _ProviderLane, queued_at: float) -> None:
        deadline = queued_at + self.queue_timeout_seconds
        with self._condition:
            while True:
                now = time.monotonic()
                eligible_at = max(lane.blocked_until, lane.next_start_at)
                if lane.active < lane.concurrency and now >= eligible_at:
                    lane.pending -= 1
                    lane.active += 1
                    wait_seconds = max(0.0, now - queued_at)
                    lane.total_queue_wait_seconds += wait_seconds
                    lane.queue_waits.append(wait_seconds)
                    lane.requests += 1
                    lane.next_start_at = now + max(
                        lane.min_interval_seconds, lane.header_interval_seconds
                    )
                    self._condition.notify_all()
                    return
                remaining = deadline - now
                if remaining <= 0:
                    lane.pending -= 1
                    lane.rejected += 1
                    self._condition.notify_all()
                    raise ProviderError("Provider request queue wait timed out")
                wait_for_ready = max(0.001, eligible_at - now)
                self._condition.wait(timeout=min(remaining, wait_for_ready))

    def _observe_retry(
        self,
        lane: _ProviderLane,
        status_code: int | None,
        retry_after_seconds: float | None,
    ) -> None:
        """Apply overload feedback before the provider's jittered retry sleep."""
        with self._condition:
            lane.retries += 1
            lane.successes_since_change = 0
            if status_code == 429:
                lane.rate_limited += 1
            if lane.adaptive and (
                status_code == 429 or status_code is None or status_code >= 500
            ):
                lane.concurrency = max(1, lane.concurrency // 2)
            if retry_after_seconds is not None and retry_after_seconds > 0:
                lane.blocked_until = max(
                    lane.blocked_until,
                    time.monotonic() + min(retry_after_seconds, 3600.0),
                )
            self._condition.notify_all()

    def _release_success(
        self,
        lane: _ProviderLane,
        elapsed: float,
        response: ModelResponse,
        *,
        observed_retries: int = 0,
    ) -> None:
        metadata = (
            response.provider_metadata
            if isinstance(response.provider_metadata, dict)
            else {}
        )
        retry_count = metadata.get("retry_count", 0)
        remaining = metadata.get("rate_limit_remaining_requests")
        reset = metadata.get("rate_limit_reset_seconds")
        with self._condition:
            lane.active = max(0, lane.active - 1)
            lane.successes += 1
            metadata_retries = (
                retry_count
                if isinstance(retry_count, int)
                and not isinstance(retry_count, bool)
                and retry_count > 0
                else 0
            )
            lane.retries += max(0, metadata_retries - observed_retries)
            lane.total_latency_seconds += max(0.0, elapsed)
            lane.latencies.append(max(0.0, elapsed))
            lane.input_tokens += response.usage.input_tokens
            lane.output_tokens += response.usage.output_tokens
            lane.total_tokens += response.usage.total_tokens
            if isinstance(remaining, (int, float)) and not isinstance(remaining, bool):
                lane.last_rate_limit_remaining = max(0.0, float(remaining))
            if (
                isinstance(reset, (int, float))
                and not isinstance(reset, bool)
                and reset >= 0
            ):
                lane.last_rate_limit_reset_seconds = float(reset)
                if lane.last_rate_limit_remaining == 0 and reset > 0:
                    lane.blocked_until = max(
                        lane.blocked_until, time.monotonic() + min(float(reset), 3600.0)
                    )
                elif (
                    lane.last_rate_limit_remaining
                    and lane.last_rate_limit_remaining > 0
                ):
                    lane.header_interval_seconds = min(
                        60.0, float(reset) / lane.last_rate_limit_remaining
                    )
            if lane.adaptive and lane.concurrency < lane.max_concurrency:
                lane.successes_since_change += 1
                if lane.successes_since_change >= lane.increase_after_successes:
                    lane.concurrency += 1
                    lane.successes_since_change = 0
            self._condition.notify_all()

    def _release_failure(
        self,
        lane: _ProviderLane,
        elapsed: float,
        error: BaseException,
        *,
        observed_retries: int = 0,
    ) -> None:
        with self._condition:
            lane.active = max(0, lane.active - 1)
            lane.failures += 1
            lane.total_latency_seconds += max(0.0, elapsed)
            lane.latencies.append(max(0.0, elapsed))
            lane.successes_since_change = 0
            if isinstance(error, ProviderError):
                lane.retries += max(0, error.retry_count - observed_retries)
                if error.status_code == 429:
                    # The terminal failure is not sent to the retry observer.
                    lane.rate_limited += 1
                if (
                    error.retry_after_seconds is not None
                    and error.retry_after_seconds > 0
                ):
                    lane.blocked_until = max(
                        lane.blocked_until,
                        time.monotonic() + min(error.retry_after_seconds, 3600.0),
                    )
            if lane.adaptive:
                lane.concurrency = max(1, lane.concurrency // 2)
            self._condition.notify_all()

    @staticmethod
    def _percentile(values: deque[float], percentile: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        index = min(len(ordered) - 1, max(0, math.ceil(percentile * len(ordered)) - 1))
        return ordered[index]

    def metrics_snapshot(self) -> dict[str, Any]:
        """Return bounded process-local queue, latency, rate-limit, and usage metrics."""
        now = time.monotonic()
        with self._condition:
            lanes: list[dict[str, Any]] = []
            for lane in self._lanes.values():
                elapsed = max(0.001, now - lane.started_at)
                lanes.append(
                    {
                        "provider_model": lane.key,
                        "active": lane.active,
                        "pending": lane.pending,
                        "concurrency": lane.concurrency,
                        "max_concurrency": lane.max_concurrency,
                        "requests": lane.requests,
                        "successes": lane.successes,
                        "failures": lane.failures,
                        "queue_rejections": lane.rejected,
                        "retries": lane.retries,
                        "rate_limited": lane.rate_limited,
                        "throughput_requests_per_second": lane.successes / elapsed,
                        "average_latency_seconds": lane.total_latency_seconds
                        / max(1, lane.successes + lane.failures),
                        "p50_latency_seconds": self._percentile(lane.latencies, 0.50),
                        "p95_latency_seconds": self._percentile(lane.latencies, 0.95),
                        "average_queue_wait_seconds": lane.total_queue_wait_seconds
                        / max(1, lane.requests),
                        "p95_queue_wait_seconds": self._percentile(
                            lane.queue_waits, 0.95
                        ),
                        "rate_limit_remaining_requests": lane.last_rate_limit_remaining,
                        "rate_limit_reset_seconds": lane.last_rate_limit_reset_seconds,
                        "input_tokens": lane.input_tokens,
                        "output_tokens": lane.output_tokens,
                        "total_tokens": lane.total_tokens,
                    }
                )
            return {
                "total_model_requests": self._total_calls,
                "max_calls_per_task": self.max_calls_per_task,
                "max_total_calls": self.max_total_calls,
                "lanes": lanes,
            }
