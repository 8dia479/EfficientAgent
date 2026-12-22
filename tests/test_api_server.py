from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from efficientagent.agent import AgentRuntime
from efficientagent.api import RuntimeAPI
from efficientagent.api_server import create_app, run_api_server
from efficientagent.context import ContextManager
from efficientagent.models import ModelResponse
from efficientagent.scheduler import ModelScheduler
from efficientagent.storage import SessionStore
from efficientagent.tools import ToolEngine


class OneResponseProvider:
    def complete(self, _request):
        return ModelResponse(content="API response")


class RuntimeAPIServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = SessionStore(self.root / ".efficientagent" / "sessions.sqlite3")
        tools = ToolEngine(self.root)
        self.agent = AgentRuntime(
            project_root=self.root,
            scheduler=ModelScheduler(OneResponseProvider(), max_calls_per_task=4),
            tools=tools,
            store=self.store,
            context=ContextManager(max_context_chars=20000, max_tool_result_chars=2000),
            model_name="fixture-model",
        )
        self.api = RuntimeAPI(self.agent)
        self.token = "local-test-token-with-at-least-thirty-two-characters"
        self.client = TestClient(create_app(self.api, token=self.token))

    def tearDown(self):
        self.client.close()
        self.api.close()
        self.store.close()
        self.temp.cleanup()

    def headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def test_http_api_requires_bearer_auth_and_serves_task_status(self):
        self.assertEqual(self.client.get("/v1/providers").status_code, 401)
        provider = self.client.get("/v1/providers", headers=self.headers())
        self.assertEqual(provider.status_code, 200)
        self.assertEqual(provider.json()["providers"][0]["model"], "fixture-model")

        created = self.client.post(
            "/v1/tasks",
            headers=self.headers(),
            json={"task": "keep this task body out of events"},
        )
        self.assertEqual(created.status_code, 202)
        task = created.json()
        task_id = task["task_id"]
        response = None
        for _ in range(100):
            response = self.client.get(f"/v1/tasks/{task_id}", headers=self.headers())
            if response.json()["status"] == "completed":
                break
            time.sleep(0.01)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"]["text"], "API response")
        events = self.client.get(f"/v1/tasks/{task_id}/events", headers=self.headers())
        self.assertEqual(events.status_code, 200)
        self.assertIn("text/event-stream", events.headers["content-type"])
        self.assertIn("task.completed", events.text)
        self.assertNotIn("keep this task body", events.text)

    def test_chunked_body_limit_and_invalid_json_fail_closed(self):
        oversized = self.client.post(
            "/v1/tasks",
            headers=self.headers(),
            content=iter([b'{"task":"', b"x" * 1_100_000, b'"}']),
        )
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(oversized.json()["detail"], "Request body is too large")

        invalid = self.client.post(
            "/v1/tasks",
            headers={**self.headers(), "Content-Type": "application/json"},
            content=b"{",
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["detail"], "Invalid JSON body")

    def test_remote_cleartext_binding_and_short_tokens_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "32 to 4096"):
            create_app(self.api, token="short")
        with self.assertRaisesRegex(ValueError, "requires TLS"):
            run_api_server(
                self.api,
                token=self.token,
                host="0.0.0.0",
                port=8765,
            )


if __name__ == "__main__":
    unittest.main()
