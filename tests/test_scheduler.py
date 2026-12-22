from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from nexuscode.errors import ModelCallLimitExceeded, ProviderError
from nexuscode.models import Message, ModelRequest, ModelResponse
from nexuscode.scheduler import ModelScheduler


class CountingProvider:
    def __init__(self):
        self.calls = 0
        self.lock = threading.Lock()

    def complete(self, request):
        with self.lock:
            self.calls += 1
        time.sleep(0.05)
        return ModelResponse(content="answer")


class SchedulerTests(unittest.TestCase):
    def test_exact_requests_are_coalesced_while_in_flight(self):
        provider = CountingProvider()
        scheduler = ModelScheduler(
            provider, max_calls_per_task=3, max_total_calls=4, max_concurrency=4
        )
        request = ModelRequest(messages=(Message("user", "same"),))
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(
                pool.map(lambda _: scheduler.complete("task", request), range(8))
            )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(scheduler.calls_for("task"), 1)
        self.assertTrue(all(item.content == "answer" for item in results))

    def test_submission_callbacks_run_before_provider_and_for_coalesced_calls(self):
        entered = threading.Event()
        release = threading.Event()
        callback_lock = threading.Lock()
        follower_callback = threading.Event()
        callbacks: list[str] = []

        class BlockingProvider:
            scheduler_key = "test:submission-callback"

            def complete(self, request):
                with callback_lock:
                    self_seen = tuple(callbacks)
                if "leader" not in self_seen:
                    raise AssertionError(
                        "provider was called before its ledger callback"
                    )
                entered.set()
                release.wait(timeout=2)
                return ModelResponse(content="done")

        scheduler = ModelScheduler(BlockingProvider(), max_concurrency=2)
        request = ModelRequest(messages=(Message("user", "durable"),))

        def record(name: str):
            def callback():
                with callback_lock:
                    callbacks.append(name)
                if name == "follower":
                    follower_callback.set()

            return callback

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                scheduler.complete,
                "leader-task",
                request,
                on_submitted=record("leader"),
            )
            self.assertTrue(entered.wait(timeout=1))
            second = pool.submit(
                scheduler.complete,
                "follower-task",
                request,
                on_submitted=record("follower"),
            )
            self.assertTrue(follower_callback.wait(timeout=1))
            release.set()
            self.assertEqual(first.result(timeout=2).content, "done")
            self.assertEqual(second.result(timeout=2).content, "done")

        self.assertEqual(sorted(callbacks), ["follower", "leader"])
        self.assertEqual(len(scheduler.request_fingerprint(request)), 64)

    def test_task_and_process_budgets_are_enforced(self):
        provider = CountingProvider()
        scheduler = ModelScheduler(provider, max_calls_per_task=1, max_total_calls=2)
        request1 = ModelRequest(messages=(Message("user", "one"),))
        request2 = ModelRequest(messages=(Message("user", "two"),))
        scheduler.complete("task", request1)
        with self.assertRaises(ModelCallLimitExceeded):
            scheduler.complete("task", request2)
        self.assertEqual(provider.calls, 1)

    def test_identical_request_is_coalesced_across_task_ids(self):
        provider = CountingProvider()
        scheduler = ModelScheduler(provider, max_calls_per_task=1, max_total_calls=2)
        request = ModelRequest(messages=(Message("user", "shared observation"),))
        task_ids = [f"task-{index}" for index in range(8)]
        with ThreadPoolExecutor(max_workers=len(task_ids)) as pool:
            results = list(
                pool.map(lambda item: scheduler.complete(item, request), task_ids)
            )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(scheduler.total_calls, 1)
        self.assertEqual(
            [scheduler.calls_for(item) for item in task_ids], [1] * len(task_ids)
        )
        self.assertTrue(all(item.content == "answer" for item in results))

    def test_configured_provider_concurrency_is_enforced(self):
        class ConcurrencyProvider:
            scheduler_key = "test:model-a"

            def __init__(self):
                self.active = 0
                self.max_active = 0
                self.lock = threading.Lock()

            def complete(self, request):
                with self.lock:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                time.sleep(0.04)
                with self.lock:
                    self.active -= 1
                return ModelResponse(content="done")

        provider = ConcurrencyProvider()
        scheduler = ModelScheduler(
            provider,
            max_concurrency=2,
            adaptive_concurrency=False,
            max_pending_requests=8,
            queue_timeout_seconds=2,
        )
        requests = [
            ModelRequest(messages=(Message("user", f"request-{index}"),))
            for index in range(6)
        ]
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(
                pool.map(lambda pair: scheduler.complete("task", pair), requests)
            )
        self.assertEqual(len(results), 6)
        self.assertEqual(provider.max_active, 2)
        lane = scheduler.metrics_snapshot()["lanes"][0]
        self.assertEqual(lane["max_concurrency"], 2)
        self.assertEqual(lane["requests"], 6)
        self.assertEqual(lane["successes"], 6)
        self.assertGreaterEqual(lane["p95_queue_wait_seconds"], 0)

    def test_queue_is_bounded_and_reports_overload(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingProvider:
            scheduler_key = "test:bounded"

            def complete(self, request):
                entered.set()
                release.wait(timeout=2)
                return ModelResponse(content="done")

        provider = BlockingProvider()
        scheduler = ModelScheduler(
            provider,
            max_concurrency=1,
            adaptive_concurrency=False,
            max_pending_requests=0,
        )
        first = ModelRequest(messages=(Message("user", "first"),))
        second = ModelRequest(messages=(Message("user", "second"),))
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(scheduler.complete, "task", first)
            self.assertTrue(entered.wait(timeout=1))
            with self.assertRaisesRegex(ProviderError, "queue is full"):
                scheduler.complete("task", second)
            release.set()
            self.assertEqual(future.result(timeout=2).content, "done")
        self.assertEqual(
            scheduler.metrics_snapshot()["lanes"][0]["queue_rejections"], 1
        )

    def test_adaptive_window_grows_slowly_after_successes(self):
        provider = CountingProvider()
        scheduler = ModelScheduler(
            provider,
            max_concurrency=4,
            adaptive_concurrency=True,
            adaptive_success_threshold=2,
        )
        for index in range(4):
            scheduler.complete(
                "task", ModelRequest(messages=(Message("user", str(index)),))
            )
        lane = scheduler.metrics_snapshot()["lanes"][0]
        self.assertEqual(lane["concurrency"], 3)
        self.assertEqual(lane["successes"], 4)

    def test_observed_retry_is_counted_once_on_success(self):
        class ObservedRetryProvider:
            scheduler_key = "test:observed-retry"

            def complete_with_observer(self, request, observer):
                observer(429, 0.0)
                return ModelResponse(
                    content="recovered", provider_metadata={"retry_count": 1}
                )

        scheduler = ModelScheduler(
            ObservedRetryProvider(), max_concurrency=2, adaptive_concurrency=True
        )
        scheduler.complete(
            "task", ModelRequest(messages=(Message("user", "retry then success"),))
        )
        lane = scheduler.metrics_snapshot()["lanes"][0]
        self.assertEqual(lane["retries"], 1)
        self.assertEqual(lane["rate_limited"], 1)

    def test_terminal_rate_limit_attempt_is_counted_after_observed_retry(self):
        class ObservedFailureProvider:
            scheduler_key = "test:observed-terminal-retry"

            def complete_with_observer(self, request, observer):
                observer(429, 0.0)
                raise ProviderError(
                    "still throttled", status_code=429, retry_count=1, retryable=True
                )

        scheduler = ModelScheduler(ObservedFailureProvider(), adaptive_concurrency=True)
        with self.assertRaises(ProviderError):
            scheduler.complete(
                "task", ModelRequest(messages=(Message("user", "still throttled"),))
            )
        lane = scheduler.metrics_snapshot()["lanes"][0]
        self.assertEqual(lane["retries"], 1)
        self.assertEqual(lane["rate_limited"], 2)

    def test_rate_limit_reduces_window_and_honors_cooldown(self):
        class ThrottledProvider:
            scheduler_key = "test:rate-limit"

            def __init__(self):
                self.calls = 0

            def complete(self, request):
                self.calls += 1
                if self.calls == 1:
                    raise ProviderError(
                        "Provider returned HTTP 429",
                        status_code=429,
                        retry_after_seconds=0.08,
                        retry_count=2,
                        retryable=True,
                    )
                return ModelResponse(content="recovered")

        provider = ThrottledProvider()
        scheduler = ModelScheduler(
            provider,
            max_concurrency=4,
            adaptive_concurrency=True,
            max_pending_requests=2,
        )
        first = ModelRequest(messages=(Message("user", "throttle me"),))
        with self.assertRaisesRegex(ProviderError, "429"):
            scheduler.complete("task", first)
        started = time.monotonic()
        second = ModelRequest(messages=(Message("user", "after cooldown"),))
        self.assertEqual(scheduler.complete("task", second).content, "recovered")
        self.assertGreaterEqual(time.monotonic() - started, 0.06)
        lane = scheduler.metrics_snapshot()["lanes"][0]
        self.assertEqual(lane["concurrency"], 1)
        self.assertEqual(lane["rate_limited"], 1)
        self.assertEqual(lane["retries"], 2)


if __name__ == "__main__":
    unittest.main()
