from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from nexuscode.errors import PermissionDenied
from nexuscode.mcp import (
    MCPError,
    MCPHttpClient,
    MCPManager,
    MCPServerConfig,
    MCPStdioClient,
)
from nexuscode.models import ToolCall, ToolDefinition
from nexuscode.tools import ToolEngine

MCP_FIXTURE = r"""
import json
import sys

def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "notifications/initialized":
        continue
    request_id = request.get("id")
    params = request.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": {"name": "fixture", "version": "1"},
        }})
    elif method == "tools/list":
        if params.get("cursor") == "second-page":
            tools = [{"name": "reverse", "description": "Reverse input text", "inputSchema": {
                "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]
            }, "annotations": {"readOnlyHint": True}}]
            send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}})
        else:
            tools = [{"name": "echo", "description": "Return input text", "inputSchema": {
                "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]
            }}]
            send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools, "nextCursor": "second-page"}})
    elif method == "tools/call":
        name = params.get("name")
        text = params.get("arguments", {}).get("text", "")
        progress_token = params.get("_meta", {}).get("progressToken")
        if progress_token is not None:
            send({"jsonrpc": "2.0", "method": "notifications/progress", "params": {
                "progressToken": progress_token, "progress": 1, "total": 2,
                "message": "working"
            }})
        value = text[::-1] if name == "reverse" else "echo:" + text
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "content": [{"type": "text", "text": value}], "isError": False
        }})
    elif method == "resources/list":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "resources": [{"uri": "fixture://hello", "name": "hello"}]
        }})
    elif method == "resources/read":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "contents": [{"uri": params.get("uri"), "text": "resource body"}]
        }})
    elif method == "prompts/list":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "prompts": [{"name": "greet", "description": "Greeting"}]
        }})
    elif method == "prompts/get":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "description": "Greeting", "messages": [{"role": "user", "content": {"type": "text", "text": "hello"}}]
        }})
    else:
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "unknown method"}})
"""

MCP_HANG_FIXTURE = r"""
import json
import sys
import time

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "notifications/initialized":
        continue
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "hang", "version": "1"}
        }}) + "\n")
        sys.stdout.flush()
    else:
        time.sleep(10)
"""

MCP_CANCEL_FIXTURE = r"""
import json
import sys

def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request["id"], "result": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "cancel", "version": "1"}
        }})
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": request["id"], "result": {
            "tools": [{"name": "slow", "inputSchema": {
                "type": "object", "properties": {}, "additionalProperties": False
            }}]
        }})
    elif method in {"slow", "tools/call"}:
        request_id = request["id"]
        while True:
            notification = json.loads(sys.stdin.readline())
            if notification.get("method") == "notifications/cancelled":
                send({"jsonrpc": "2.0", "id": request_id, "error": {
                    "code": -32800, "message": "cancelled"
                }})
                break
    else:
        send({"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}})
"""


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def config(self, name="demo"):
        return MCPServerConfig(
            name=name,
            command=(sys.executable, "-u", "-c", MCP_FIXTURE),
            cwd=".",
            timeout_seconds=3,
        )

    def test_multi_server_discovery_calls_resources_prompts_and_unload(self):
        approvals = []
        progress_events = []
        engine = ToolEngine(
            self.root,
            approval_callback=lambda operation, details: (
                approvals.append(operation) or True
            ),
        )
        manager = MCPManager(engine, self.root)
        manager.set_progress_callback(
            lambda server, context, progress: progress_events.append(
                (server, dict(context), dict(progress))
            )
        )
        try:
            first_names = manager.register(self.config("demo"))
            second_names = manager.register(self.config("other"))
            self.assertEqual(len(first_names), 2)
            self.assertEqual(len(second_names), 2)
            self.assertTrue(first_names[0].startswith("mcp_demo__"))
            self.assertTrue(second_names[0].startswith("mcp_other__"))
            self.assertEqual(len(manager.list_servers()), 2)

            echo_name = next(name for name in first_names if name.endswith("__echo"))
            definition = engine.definition(echo_name)
            self.assertIsNotNone(definition)
            # A server-provided readOnlyHint never becomes an implicit permission grant.
            reverse_name = next(
                name for name in first_names if name.endswith("__reverse")
            )
            self.assertFalse(engine.definition(reverse_name).read_only)
            approvals_before_invalid = approvals.count("mcp_tool_call")
            invalid = engine.execute_one(ToolCall("mcp-invalid", echo_name, {}))
            self.assertTrue(invalid.is_error)
            self.assertIn("missing required property", invalid.content)
            self.assertEqual(approvals.count("mcp_tool_call"), approvals_before_invalid)
            result = engine.execute_one(
                ToolCall("mcp-call", echo_name, {"text": "hello"})
            )
            self.assertFalse(result.is_error)
            self.assertEqual(result.content, "echo:hello")
            reverse = engine.execute_one(
                ToolCall("mcp-reverse", reverse_name, {"text": "abc"})
            )
            self.assertEqual(reverse.content, "cba")
            self.assertIn("mcp_server_start", approvals)
            self.assertGreaterEqual(approvals.count("mcp_tool_call"), 2)
            self.assertEqual(len(progress_events), 2)
            self.assertEqual(progress_events[0][0], "demo")
            self.assertEqual(progress_events[0][2]["message"], "working")
            self.assertNotIn("progressToken", progress_events[0][2])

            resources = manager.list_resources("demo")
            self.assertEqual(resources[0]["uri"], "fixture://hello")
            self.assertIn(
                "resource body", str(manager.read_resource("demo", "fixture://hello"))
            )
            self.assertEqual(manager.list_prompts("demo")[0]["name"], "greet")
            self.assertIn("hello", str(manager.get_prompt("demo", "greet")))

            self.assertTrue(manager.unregister("demo"))
            self.assertIsNone(engine.definition(echo_name))
            self.assertEqual(len(manager.list_servers()), 1)
        finally:
            manager.close()

    def test_stdio_progress_callback_receives_correlated_progress(self):
        client = MCPStdioClient(self.config(), project_root=self.root)
        progress = []
        try:
            client.start()
            result = client.call_tool(
                "echo", {"text": "hello"}, progress_callback=progress.append
            )
            self.assertEqual(result, "echo:hello")
            self.assertEqual(len(progress), 1)
            self.assertEqual(progress[0]["progress"], 1)
            self.assertEqual(progress[0]["total"], 2)
            self.assertEqual(progress[0]["message"], "working")
            self.assertIn("progressToken", progress[0])
        finally:
            client.close()

    def test_stdio_cancellation_notifies_server_without_closing_client(self):
        config = MCPServerConfig(
            name="cancel",
            command=(sys.executable, "-u", "-c", MCP_CANCEL_FIXTURE),
            cwd=".",
            timeout_seconds=3,
        )
        client = MCPStdioClient(config, project_root=self.root)
        cancellation = threading.Event()
        errors = []
        try:
            client.start()

            def make_slow_request():
                try:
                    client.request("slow", cancellation_event=cancellation)
                except MCPError as exc:
                    errors.append(exc)

            worker = threading.Thread(target=make_slow_request)
            worker.start()
            time.sleep(0.1)
            cancellation.set()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIn("cancelled", str(errors[0]))
            self.assertTrue(client.is_running)
            self.assertEqual(client.request("next"), {"ok": True})
        finally:
            client.close()

    def test_mcp_manager_propagates_tool_cancellation_context(self):
        approved_call = threading.Event()

        def approve(operation, _details):
            if operation == "mcp_tool_call":
                approved_call.set()
            return True

        engine = ToolEngine(self.root, approval_callback=approve)
        manager = MCPManager(engine, self.root)
        config = MCPServerConfig(
            name="cancel",
            command=(sys.executable, "-u", "-c", MCP_CANCEL_FIXTURE),
            cwd=".",
            timeout_seconds=3,
        )
        cancellation = threading.Event()
        results = []
        try:
            names = manager.register(config)

            def execute_slow_tool():
                results.append(
                    engine.execute_one(
                        ToolCall("managed-cancel", names[0], {}),
                        execution_context={"cancellation_event": cancellation},
                    )
                )

            worker = threading.Thread(target=execute_slow_tool)
            worker.start()
            self.assertTrue(approved_call.wait(2))
            time.sleep(0.1)
            cancellation.set()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].is_error)
            self.assertTrue(manager.list_servers()[0]["running"])
        finally:
            manager.close()

    def test_http_get_sse_progress_and_last_event_id_reconnect(self):
        progress = []
        progress_enqueued = threading.Event()
        progress_written = threading.Event()
        callback_received = threading.Event()
        reconnect_ids_event = threading.Event()
        captured = {"token": None}
        reconnect_ids = []
        get_count = 0
        get_lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, value):
                body = json.dumps(value).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                message = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                method = message.get("method")
                if method == "initialize":
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "serverInfo": {"name": "sse", "version": "1"},
                            },
                        }
                    )
                elif method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif method == "ping":
                    captured["token"] = message["params"]["_meta"]["progressToken"]
                    progress_enqueued.set()
                    if not progress_written.wait(3) or not callback_received.wait(3):
                        self.send_error(504)
                        return
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "result": {"ok": True},
                        }
                    )
                else:
                    self.send_error(404)

            def do_GET(self):
                nonlocal get_count
                with get_lock:
                    get_count += 1
                    current = get_count
                if current == 1:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    if not progress_enqueued.wait(3):
                        return
                    event = {
                        "jsonrpc": "2.0",
                        "method": "notifications/progress",
                        "params": {
                            "progressToken": captured["token"],
                            "progress": 1,
                            "total": 4,
                            "message": "stream update",
                        },
                    }
                    try:
                        self.wfile.write(
                            ("id: evt-1\ndata: " + json.dumps(event) + "\n\n").encode(
                                "utf-8"
                            )
                        )
                        self.wfile.flush()
                    except OSError:
                        return
                    progress_written.set()
                else:
                    reconnect_ids.append(self.headers.get("Last-Event-ID"))
                    reconnect_ids_event.set()
                    self.send_response(405)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def log_message(self, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = MCPHttpClient(
            MCPServerConfig(
                name="sse_demo",
                transport="http",
                url=f"http://127.0.0.1:{server.server_port}/mcp",
                timeout_seconds=3,
            ),
            project_root=self.root,
        )

        def record_progress(params):
            progress.append(dict(params))
            callback_received.set()

        try:
            client.start()
            result = client.request("ping", progress_callback=record_progress)
            self.assertEqual(result, {"ok": True})
            self.assertEqual(len(progress), 1)
            self.assertEqual(progress[0]["progress"], 1)
            self.assertEqual(progress[0]["total"], 4)
            self.assertTrue(reconnect_ids_event.wait(3))
            self.assertEqual(reconnect_ids, ["evt-1"])
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_http_streamable_post_json_sse_session_and_auth(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def _message(self):
                payload = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                received.append(
                    (
                        self.command,
                        payload,
                        {key.lower(): value for key, value in self.headers.items()},
                    )
                )
                return payload

            def _send_json(self, value, *, session=False):
                body = json.dumps(value).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if session:
                    self.send_header("MCP-Session-Id", "session-123")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                message = self._message()
                method = message.get("method")
                if method == "initialize":
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {"tools": {}},
                                "serverInfo": {"name": "http-fixture", "version": "1"},
                            },
                        },
                        session=True,
                    )
                elif method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif method == "tools/list":
                    event = {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {
                            "tools": [
                                {
                                    "name": "echo",
                                    "description": "Echo",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"text": {"type": "string"}},
                                        "required": ["text"],
                                    },
                                }
                            ]
                        },
                    }
                    body = ("data: " + json.dumps(event) + "\n\n").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif method == "tools/call":
                    text = message["params"]["arguments"]["text"]
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "result": {
                                "content": [{"type": "text", "text": "http:" + text}],
                                "isError": False,
                            },
                        }
                    )
                else:
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": message.get("id"),
                            "error": {
                                "code": -32601,
                                "message": "unknown method",
                            },
                        }
                    )

            def do_DELETE(self):
                received.append(
                    (
                        self.command,
                        {},
                        {key.lower(): value for key, value in self.headers.items()},
                    )
                )
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        manager = MCPManager(engine, self.root)
        try:
            config = MCPServerConfig(
                name="http_demo",
                transport="http",
                url=f"http://127.0.0.1:{server.server_port}/mcp",
                headers_env={"Authorization": "UNIT_MCP_HTTP_AUTH"},
                timeout_seconds=3,
            )
            with patch.dict(os.environ, {"UNIT_MCP_HTTP_AUTH": "Bearer local-auth"}):
                names = manager.register(config)
                self.assertEqual(len(names), 1)
                result = engine.execute_one(
                    ToolCall("http-call", names[0], {"text": "hello"})
                )
                self.assertFalse(result.is_error)
                self.assertEqual(result.content, "http:hello")
                self.assertTrue(manager.unregister("http_demo"))
        finally:
            manager.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(received[0][1]["method"], "initialize")
        self.assertEqual(received[0][1]["params"]["protocolVersion"], "2025-11-25")
        self.assertNotIn("mcp-protocol-version", received[0][2])
        self.assertEqual(received[0][2]["authorization"], "Bearer local-auth")
        self.assertEqual(received[2][2]["mcp-session-id"], "session-123")
        self.assertEqual(received[2][2]["mcp-protocol-version"], "2025-03-26")
        self.assertEqual(received[-1][0], "DELETE")
        self.assertEqual(received[-1][2]["mcp-session-id"], "session-123")

    def test_server_start_and_remote_tool_call_both_require_approval(self):
        denied_engine = ToolEngine(self.root)
        denied_manager = MCPManager(denied_engine, self.root)
        with self.assertRaises(PermissionDenied):
            denied_manager.register(self.config())
        self.assertEqual(denied_manager.list_servers(), ())

        approvals = []
        engine = ToolEngine(
            self.root,
            approval_callback=lambda operation, _details: (
                approvals.append(operation) or operation == "mcp_server_start"
            ),
        )
        manager = MCPManager(engine, self.root)
        try:
            names = manager.register(self.config())
            echo_name = next(name for name in names if name.endswith("__echo"))
            result = engine.execute_one(
                ToolCall("mcp-denied-call", echo_name, {"text": "hello"})
            )
            self.assertTrue(result.is_error)
            self.assertIn("mcp_tool_call", approvals)
        finally:
            manager.close()

    def test_http_redirect_is_not_followed(self):
        redirected_requests = []

        class TargetHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                redirected_requests.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                return

        target = HTTPServer(("127.0.0.1", 0), TargetHandler)
        target_thread = threading.Thread(target=target.serve_forever, daemon=True)
        target_thread.start()
        target_url = f"http://127.0.0.1:{target.server_port}/target"

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(307)
                self.send_header("Location", target_url)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                return

        redirect = HTTPServer(("127.0.0.1", 0), RedirectHandler)
        redirect_thread = threading.Thread(target=redirect.serve_forever, daemon=True)
        redirect_thread.start()
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        manager = MCPManager(engine, self.root)
        try:
            config = MCPServerConfig(
                name="redirect_demo",
                transport="http",
                url=f"http://127.0.0.1:{redirect.server_port}/mcp",
                timeout_seconds=2,
            )
            with self.assertRaisesRegex(MCPError, "HTTP 307"):
                manager.register(config)
            self.assertEqual(manager.list_servers(), ())
            self.assertEqual(redirected_requests, [])
        finally:
            manager.close()
            redirect.shutdown()
            redirect.server_close()
            redirect_thread.join(timeout=2)
            target.shutdown()
            target.server_close()
            target_thread.join(timeout=2)

    def test_http_cancellation_sends_notification_and_preserves_session(self):
        slow_started = threading.Event()
        cancellation_received = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, message):
                body = json.dumps(message).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                message = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                method = message.get("method")
                if method == "initialize":
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "serverInfo": {"name": "cancel", "version": "1"},
                            },
                        }
                    )
                elif method in {"notifications/initialized", "notifications/cancelled"}:
                    if method == "notifications/cancelled":
                        cancellation_received.set()
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif method == "slow":
                    slow_started.set()
                    if not cancellation_received.wait(3):
                        self.send_error(504)
                        return
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "result": {"done": True},
                        }
                    )
                elif method == "after":
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "result": {"ok": True},
                        }
                    )
                else:
                    self.send_error(404)

            def log_message(self, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = MCPHttpClient(
            MCPServerConfig(
                name="http_cancel",
                transport="http",
                url=f"http://127.0.0.1:{server.server_port}/mcp",
                timeout_seconds=3,
            ),
            project_root=self.root,
        )
        cancellation = threading.Event()
        errors = []

        def make_slow_request():
            try:
                client.request("slow", cancellation_event=cancellation)
            except MCPError as exc:
                errors.append(exc)

        try:
            client.start()
            worker = threading.Thread(target=make_slow_request)
            worker.start()
            self.assertTrue(slow_started.wait(2))
            cancellation.set()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIn("cancelled", str(errors[0]))
            self.assertTrue(cancellation_received.is_set())
            self.assertTrue(client.is_running)
            self.assertEqual(client.request("after"), {"ok": True})
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_http_rejects_unsupported_protocol_version(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                result = {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "serverInfo": {"name": "old-fixture", "version": "1"},
                    },
                }
                body = json.dumps(result).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        manager = MCPManager(engine, self.root)
        try:
            config = MCPServerConfig(
                name="old_http",
                transport="http",
                url=f"http://127.0.0.1:{server.server_port}/mcp",
                timeout_seconds=2,
            )
            with self.assertRaisesRegex(MCPError, "unsupported protocol version"):
                manager.register(config)
            self.assertEqual(manager.list_servers(), ())
        finally:
            manager.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_http_config_rejects_ambiguous_headers_and_malformed_urls(self):
        with self.assertRaisesRegex(ValueError, "Duplicate MCP HTTP header"):
            MCPServerConfig(
                name="duplicate_headers",
                transport="http",
                url="https://example.invalid/mcp",
                headers_env={"Authorization": "AUTH_A", "authorization": "AUTH_B"},
            )
        with self.assertRaisesRegex(ValueError, "is reserved"):
            MCPServerConfig(
                name="reserved_header",
                transport="http",
                url="https://example.invalid/mcp",
                headers_env={"Transfer-Encoding": "HTTP_TRANSFER_ENCODING"},
            )
        with self.assertRaisesRegex(ValueError, "query, or fragment"):
            MCPServerConfig(
                name="empty_query",
                transport="http",
                url="https://example.invalid/mcp?",
            )
        with self.assertRaisesRegex(ValueError, "whitespace or controls"):
            MCPServerConfig(
                name="whitespace_url",
                transport="http",
                url="https://example.invalid/private path",
            )

    def test_http_endpoint_rejects_private_dns_results_and_pins_public_ip(self):
        client = MCPHttpClient(
            MCPServerConfig(
                name="dns_check",
                transport="http",
                url="https://service.example.com/mcp",
            ),
            project_root=self.root,
        )
        private_records = [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("10.0.0.8", 443),
            ),
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("8.8.8.8", 443),
            ),
        ]
        with (
            patch(
                "efficientagent.mcp.socket.getaddrinfo", return_value=private_records
            ),
            self.assertRaisesRegex(MCPError, "non-public IP"),
        ):
            client._resolve_endpoint()

        public_records = [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("8.8.8.8", 443),
            ),
        ]
        with patch(
            "efficientagent.mcp.socket.getaddrinfo", return_value=public_records
        ):
            self.assertEqual(
                client._resolve_endpoint(),
                ("https", 443, "service.example.com", "8.8.8.8"),
            )

    def test_http_registration_requires_approval_before_connecting(self):
        engine = ToolEngine(self.root)
        manager = MCPManager(engine, self.root)
        config = MCPServerConfig(
            name="http_denied",
            transport="http",
            url="http://127.0.0.1:1/mcp",
        )
        with self.assertRaises(PermissionDenied):
            manager.register(config)
        self.assertEqual(manager.list_servers(), ())

    def test_registration_collision_does_not_remove_existing_tool(self):
        engine = ToolEngine(self.root, approval_callback=lambda *_: True)
        existing = ToolDefinition("mcp_demo__echo", "existing", {"type": "object"})
        engine.register_tool(existing, lambda _args: "existing")
        manager = MCPManager(engine, self.root)
        try:
            with self.assertRaises(ValueError):
                manager.register(self.config())
            self.assertEqual(engine.definition(existing.name), existing)
            self.assertEqual(manager.list_servers(), ())
        finally:
            manager.close()

    def test_stdio_working_directory_must_stay_in_project(self):
        config = MCPServerConfig(
            name="escape",
            command=(sys.executable, "-c", "print('should not start')"),
            cwd=self.root.parent,
        )
        with self.assertRaises(MCPError):
            MCPStdioClient(config, project_root=self.root)

    def test_timed_out_rpc_terminates_the_server_process(self):
        config = MCPServerConfig(
            name="hang",
            command=(sys.executable, "-u", "-c", MCP_HANG_FIXTURE),
            cwd=".",
            timeout_seconds=1.0,
        )
        client = MCPStdioClient(config, project_root=self.root)
        try:
            client.start()
            with self.assertRaises(MCPError):
                client.list_tools()
            self.assertFalse(client.is_running)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
