from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from nexuscode.errors import ModelCallLimitExceeded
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

    def test_task_and_process_budgets_are_enforced(self):
        provider = CountingProvider()
        scheduler = ModelScheduler(provider, max_calls_per_task=1, max_total_calls=2)
        request1 = ModelRequest(messages=(Message("user", "one"),))
        request2 = ModelRequest(messages=(Message("user", "two"),))
        scheduler.complete("task", request1)
        with self.assertRaises(ModelCallLimitExceeded):
            scheduler.complete("task", request2)
        self.assertEqual(provider.calls, 1)


if __name__ == "__main__":
    unittest.main()
