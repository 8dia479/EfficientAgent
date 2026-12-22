"""MCP stdio and Streamable HTTP clients with managed tool/resource/prompt access.

No server is contacted until it is explicitly registered through ``MCPManager``.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import math
import os
import queue
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .errors import EfficientAgentError, ToolExecutionError
from .models import ToolDefinition
from .tools import ToolEngine

_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_MCP_PROTOCOL_VERSION = "2025-11-25"
_MCP_SUPPORTED_PROTOCOL_VERSIONS = frozenset(
    {"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"}
)
_MCP_HTTP_SUPPORTED_PROTOCOL_VERSIONS = frozenset(
    {"2025-11-25", "2025-06-18", "2025-03-26"}
)
_MAX_TOOL_DESCRIPTION_CHARS = 1200
_MAX_RPC_LINE_CHARS = 2_000_000


class MCPError(EfficientAgentError):
    """Raised when an MCP server or JSON-RPC operation fails."""


@dataclass(frozen=True)
class MCPServerConfig:
    """Configuration for one explicitly registered MCP server.

    For stdio, ``env_vars`` maps child environment names to host environment names.
    For HTTP, ``headers_env`` maps outgoing header names to host environment names.
    Secret values are never stored in TOML.
    """

    name: str
    command: tuple[str, ...] = ()
    cwd: Path | str = Path(".")
    env_vars: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: float = 30.0
    transport: str = "stdio"
    url: str = ""
    headers_env: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _SERVER_NAME_RE.fullmatch(self.name):
            raise ValueError(f"Invalid MCP server name: {self.name!r}")
        if not isinstance(self.transport, str) or self.transport not in {
            "stdio",
            "http",
        }:
            raise ValueError("MCP transport must be 'stdio' or 'http'")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(float(self.timeout_seconds))
            or self.timeout_seconds <= 0
            or self.timeout_seconds > 300
        ):
            raise ValueError(
                "MCP timeout_seconds must be positive, finite, and at most 300"
            )
        if not isinstance(self.cwd, Path):
            object.__setattr__(self, "cwd", Path(self.cwd))
        if not isinstance(self.env_vars, Mapping) or not isinstance(
            self.headers_env, Mapping
        ):
            raise TypeError("MCP env_vars and headers_env must be mappings")
        env_vars = dict(self.env_vars)
        headers_env = dict(self.headers_env)
        object.__setattr__(self, "env_vars", MappingProxyType(env_vars))
        object.__setattr__(self, "headers_env", MappingProxyType(headers_env))
        if self.transport == "stdio":
            if not isinstance(self.command, (tuple, list)):
                raise TypeError("MCP server command must be an argv sequence")
            if not self.command:
                raise ValueError("MCP server command must not be empty")
            if not all(isinstance(part, str) for part in self.command):
                raise TypeError("MCP server command arguments must be strings")
            if not all(self.command):
                raise ValueError("MCP server command arguments must not be empty")
            command = tuple(self.command)
            if any("\0" in part for part in command):
                raise ValueError("MCP server command contains a null byte")
            object.__setattr__(self, "command", command)
            if self.url or headers_env:
                raise ValueError(
                    "stdio MCP configuration cannot include url or headers_env"
                )
        else:
            if self.command or env_vars:
                raise ValueError(
                    "HTTP MCP configuration cannot include command or env_vars"
                )
            if not isinstance(self.url, str) or not self.url:
                raise ValueError("HTTP MCP configuration requires an endpoint url")
            if "\\" in self.url or any(
                char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F
                for char in self.url
            ):
                raise ValueError(
                    "MCP HTTP url cannot contain whitespace or controls, backslashes are blocked"
                )
            parsed = urllib.parse.urlparse(self.url)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                raise ValueError("MCP HTTP url must be an absolute http(s) URL")
            if "%" in parsed.hostname:
                raise ValueError("MCP HTTP URL host may not contain a zone identifier")
            if (
                parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or "?" in self.url
                or "#" in self.url
            ):
                raise ValueError(
                    "MCP HTTP url cannot embed credentials, query, or fragment"
                )
            try:
                port = parsed.port
            except ValueError as exc:
                raise ValueError("Invalid MCP HTTP endpoint port") from exc
            if port is not None and not 1 <= port <= 65535:
                raise ValueError("Invalid MCP HTTP endpoint port")
            scheme = parsed.scheme.lower()
            try:
                is_loopback = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                is_loopback = parsed.hostname.lower().rstrip(".") == "localhost"
            if scheme != "https" and not is_loopback:
                raise ValueError(
                    "MCP HTTP endpoints must use HTTPS unless they are loopback"
                )
            reserved_headers = {
                "accept",
                "connection",
                "content-length",
                "content-type",
                "host",
                "last-event-id",
                "mcp-protocol-version",
                "mcp-session-id",
                "proxy-authorization",
                "te",
                "trailer",
                "transfer-encoding",
                "upgrade",
            }
            seen_headers: set[str] = set()
            for header, source in headers_env.items():
                if not isinstance(header, str) or not _HEADER_NAME_RE.fullmatch(header):
                    raise ValueError("Invalid MCP HTTP header name")
                normalized_header = header.lower()
                if normalized_header in reserved_headers:
                    raise ValueError(f"MCP HTTP header {header!r} is reserved")
                if normalized_header in seen_headers:
                    raise ValueError(f"Duplicate MCP HTTP header {header!r}")
                seen_headers.add(normalized_header)
                if not isinstance(source, str) or not _ENV_NAME_RE.fullmatch(source):
                    raise ValueError(
                        "MCP headers_env values must be environment variable names"
                    )
        for target, source in env_vars.items():
            if not isinstance(target, str) or not isinstance(source, str):
                raise TypeError("MCP env_vars keys and values must be strings")
            if not _ENV_NAME_RE.fullmatch(target) or not _ENV_NAME_RE.fullmatch(source):
                raise ValueError(
                    "MCP env_vars keys and values must be environment variable names"
                )


class MCPStdioClient:
    """One newline-delimited JSON-RPC process connection."""

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        project_root: Path,
        request_timeout_seconds: float | None = None,
    ) -> None:
        self.config = config
        self.project_root = Path(project_root).resolve(strict=True)
        cwd = config.cwd.expanduser()
        self.cwd = (cwd if cwd.is_absolute() else self.project_root / cwd).resolve()
        try:
            self.cwd.relative_to(self.project_root)
        except ValueError as exc:
            raise MCPError(
                "MCP server working directory must remain inside the project"
            ) from exc
        if not self.cwd.is_dir():
            raise MCPError("MCP server working directory does not exist")

        self.timeout_seconds = request_timeout_seconds or config.timeout_seconds
        if self.timeout_seconds <= 0:
            raise ValueError("request timeout must be positive")
        self._process: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._lines: queue.Queue[str | None] = queue.Queue(maxsize=256)
        self._request_lock = threading.RLock()
        self._next_id = 1
        self.protocol_version: str | None = None
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.progress_callback: Callable[[Mapping[str, Any]], None] | None = None
        self._progress_lock = threading.RLock()
        self._progress_callbacks: dict[
            str | int | float, Callable[[Mapping[str, Any]], None]
        ] = {}
        self._closed = False

    @property
    def is_running(self) -> bool:
        return (
            self._process is not None
            and self._process.poll() is None
            and not self._closed
        )

    def _environment(self) -> dict[str, str]:
        base_names = (
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "TMPDIR",
            "TEMP",
            "TMP",
            "SYSTEMROOT",
            "WINDIR",
        )
        result = {name: os.environ[name] for name in base_names if name in os.environ}
        for target, source in self.config.env_vars.items():
            if source not in os.environ:
                raise MCPError(
                    f"Required host environment variable {source!r} is not set"
                )
            result[target] = os.environ[source]
        return result

    def start(self) -> None:
        with self._request_lock:
            if self.is_running:
                return
            if self._closed:
                raise MCPError("MCP client has been closed")
            try:
                self._process = subprocess.Popen(
                    list(self.config.command),
                    cwd=self.cwd,
                    env=self._environment(),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    shell=False,
                    start_new_session=(os.name == "posix"),
                )
            except OSError as exc:
                raise MCPError(
                    f"Could not start MCP server {self.config.name!r} ({exc.__class__.__name__})"
                ) from None
            self._reader = threading.Thread(
                target=self._read_stdout,
                name=f"efficientagent-mcp-{self.config.name}",
                daemon=True,
            )
            self._reader.start()

            try:
                result = self.request(
                    "initialize",
                    {
                        "protocolVersion": _MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "EfficientAgent", "version": "0.1.0"},
                    },
                )
                if not isinstance(result, dict):
                    raise MCPError("MCP initialize returned an invalid result")
                self.protocol_version = str(result.get("protocolVersion", "")) or None
                if self.protocol_version not in _MCP_SUPPORTED_PROTOCOL_VERSIONS:
                    raise MCPError(
                        "MCP server selected an unsupported protocol version"
                    )
                self.server_info = (
                    result.get("serverInfo", {})
                    if isinstance(result.get("serverInfo"), dict)
                    else {}
                )
                self.capabilities = (
                    result.get("capabilities", {})
                    if isinstance(result.get("capabilities"), dict)
                    else {}
                )
                self.notify("notifications/initialized")
            except BaseException:
                self.close()
                raise

    def _read_stdout(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            for line in iter(process.stdout.readline, ""):
                if len(line) > _MAX_RPC_LINE_CHARS:
                    self._lines.put("__EFFICIENTAGENT_MCP_OVERSIZED_LINE__")
                    break
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            try:
                self._lines.put_nowait(None)
            except queue.Full:
                pass

    def _write(self, message: Mapping[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.poll() is not None:
            raise MCPError(f"MCP server {self.config.name!r} is not running")
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        try:
            process.stdin.write(payload + "\n")
            process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise MCPError(
                f"Failed writing to MCP server {self.config.name!r}"
            ) from exc

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        with self._request_lock:
            message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = dict(params)
            self._write(message)

    def _prepare_request_params(
        self,
        request_id: int,
        params: Mapping[str, Any] | None,
        progress_callback: Callable[[Mapping[str, Any]], None] | None,
    ) -> tuple[dict[str, Any] | None, str | int | float | None]:
        if progress_callback is not None and not callable(progress_callback):
            raise TypeError("progress_callback must be callable")
        callback = (
            progress_callback
            if progress_callback is not None
            else self.progress_callback
        )
        if callback is not None and not callable(callback):
            raise TypeError("client progress_callback must be callable")
        request_params = dict(params) if params is not None else None
        if callback is None:
            return request_params, None
        request_params = request_params or {}
        metadata = request_params.get("_meta", {})
        if not isinstance(metadata, Mapping):
            raise MCPError("MCP request _meta must be an object")
        metadata = dict(metadata)
        progress_token = metadata.get("progressToken")
        if progress_token is None:
            progress_token = f"efficientagent-{request_id}"
            metadata["progressToken"] = progress_token
        elif (
            isinstance(progress_token, bool)
            or not isinstance(progress_token, (str, int, float))
            or isinstance(progress_token, float)
            and not math.isfinite(progress_token)
        ):
            raise MCPError("MCP progressToken must be a string or finite number")
        request_params["_meta"] = metadata
        with self._progress_lock:
            self._progress_callbacks[progress_token] = callback
        return request_params, progress_token

    def _release_progress_token(self, progress_token: str | float | None) -> None:
        if progress_token is not None:
            with self._progress_lock:
                self._progress_callbacks.pop(progress_token, None)

    def _handle_server_notification(self, message: Mapping[str, Any]) -> None:
        if message.get("method") != "notifications/progress":
            return
        params = message.get("params")
        if not isinstance(params, Mapping):
            return
        token = params.get("progressToken")
        if (
            isinstance(token, bool)
            or not isinstance(token, (str, int, float))
            or isinstance(token, float)
            and not math.isfinite(token)
        ):
            token = None
        with self._progress_lock:
            callback = self._progress_callbacks.get(token)
        if callback is None:
            callback = self.progress_callback
        if callback is None:
            return
        try:
            callback(params)
        except Exception:  # noqa: BLE001 - telemetry callbacks must not break MCP RPC.
            return

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        cancellation_event: threading.Event | None = None,
        progress_callback: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> Any:
        if cancellation_event is not None and not callable(
            getattr(cancellation_event, "is_set", None)
        ):
            raise TypeError("cancellation_event must provide is_set()")
        with self._request_lock:
            if not self.is_running:
                raise MCPError(f"MCP server {self.config.name!r} is not running")
            if cancellation_event is not None and cancellation_event.is_set():
                raise MCPError(f"MCP request cancelled before submission: {method}")
            request_id = self._next_id
            self._next_id += 1
            request_params, progress_token = self._prepare_request_params(
                request_id, params, progress_callback
            )
            message: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
            }
            if request_params is not None:
                message["params"] = request_params
            try:
                self._write(message)
                deadline = time.monotonic() + self.timeout_seconds

                while True:
                    remaining = deadline - time.monotonic()
                    if cancellation_event is not None and cancellation_event.is_set():
                        try:
                            self._write(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "notifications/cancelled",
                                    "params": {
                                        "requestId": request_id,
                                        "reason": "Task cancellation requested",
                                    },
                                }
                            )
                        except MCPError:
                            pass
                        raise MCPError(f"MCP request cancelled: {method}")
                    if remaining <= 0:
                        self.close()
                        raise MCPError(f"MCP request timed out: {method}")
                    poll_timeout = (
                        min(remaining, 0.1)
                        if cancellation_event is not None
                        else remaining
                    )
                    try:
                        line = self._lines.get(timeout=poll_timeout)
                    except queue.Empty:
                        if remaining <= poll_timeout:
                            self.close()
                            raise MCPError(f"MCP request timed out: {method}") from None
                        continue
                    if line is None:
                        raise MCPError(f"MCP server {self.config.name!r} exited")
                    if line == "__EFFICIENTAGENT_MCP_OVERSIZED_LINE__":
                        self.close()
                        raise MCPError("MCP server sent an oversized JSON-RPC line")
                    try:
                        response = json.loads(line)
                    except json.JSONDecodeError as exc:
                        self.close()
                        raise MCPError(
                            "MCP server wrote non-JSON data to stdout"
                        ) from exc
                    if (
                        not isinstance(response, dict)
                        or response.get("jsonrpc") != "2.0"
                    ):
                        self.close()
                        raise MCPError(
                            "MCP server returned an invalid JSON-RPC message"
                        )
                    if "method" in response:
                        if "id" in response:
                            self._write(
                                {
                                    "jsonrpc": "2.0",
                                    "id": response["id"],
                                    "error": {
                                        "code": -32601,
                                        "message": "Client method not supported",
                                    },
                                }
                            )
                        else:
                            self._handle_server_notification(response)
                        continue
                    if response.get("id") == request_id:
                        error = response.get("error")
                        if error:
                            error_message = (
                                error.get("message", "unknown error")
                                if isinstance(error, dict)
                                else "unknown error"
                            )
                            raise MCPError(
                                f"MCP method {method!r} failed: {str(error_message)[:500]}"
                            )
                        if "result" not in response:
                            raise MCPError(
                                f"MCP method {method!r} returned neither result nor error"
                            )
                        return response["result"]
            finally:
                self._release_progress_token(progress_token)

    def _list_paginated(
        self, method: str, result_key: str
    ) -> tuple[dict[str, Any], ...]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(100):
            params = {"cursor": cursor} if cursor else None
            result = self.request(method, params)
            if not isinstance(result, dict) or not isinstance(
                result.get(result_key, []), list
            ):
                raise MCPError(f"MCP {method} returned an invalid result")
            items.extend(
                item for item in result.get(result_key, []) if isinstance(item, dict)
            )
            cursor_value = result.get("nextCursor")
            cursor = str(cursor_value) if cursor_value else None
            if cursor is None:
                return tuple(items)
        raise MCPError(f"MCP {method} exceeded the 100-page discovery limit")

    def list_tools(self) -> tuple[dict[str, Any], ...]:
        return self._list_paginated("tools/list", "tools")

    def list_resources(self) -> tuple[dict[str, Any], ...]:
        return self._list_paginated("resources/list", "resources")

    def list_prompts(self) -> tuple[dict[str, Any], ...]:
        return self._list_paginated("prompts/list", "prompts")

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        cancellation_event: threading.Event | None = None,
        progress_callback: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> str:
        result = self.request(
            "tools/call",
            {"name": name, "arguments": dict(arguments)},
            cancellation_event=cancellation_event,
            progress_callback=progress_callback,
        )
        if not isinstance(result, dict):
            raise MCPError("MCP tools/call returned an invalid result")
        text_parts: list[str] = []
        for item in result.get("content", []):
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                text_parts.append(str(item.get("text", "")))
            elif item.get("type") == "resource":
                resource = item.get("resource")
                if isinstance(resource, dict) and isinstance(resource.get("text"), str):
                    text_parts.append(resource["text"])
            elif item.get("type") == "image":
                text_parts.append("[image content omitted by text-only tool adapter]")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            text_parts.append(json.dumps(structured, ensure_ascii=False))
        if result.get("isError"):
            raise ToolExecutionError(
                "MCP tool returned an error: " + "\n".join(text_parts)[:1000]
            )
        if text_parts:
            return "\n".join(text_parts)
        return json.dumps(result, ensure_ascii=False)

    def read_resource(self, uri: str) -> dict[str, Any]:
        result = self.request("resources/read", {"uri": uri})
        if not isinstance(result, dict):
            raise MCPError("MCP resources/read returned an invalid result")
        return result

    def get_prompt(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"name": name}
        if arguments is not None:
            params["arguments"] = dict(arguments)
        result = self.request("prompts/get", params)
        if not isinstance(result, dict):
            raise MCPError("MCP prompts/get returned an invalid result")
        return result

    def close(self) -> None:
        with self._request_lock:
            self._closed = True
            process = self._process
            if process is None:
                return
            if process.poll() is None:
                try:
                    if process.stdin:
                        process.stdin.close()
                except OSError:
                    pass
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, 15)
                    else:
                        process.terminate()
                except (ProcessLookupError, OSError):
                    pass
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try:
                        if os.name == "posix":
                            os.killpg(process.pid, 9)
                        else:
                            process.kill()
                    except (ProcessLookupError, OSError):
                        pass
                    process.wait()
            if process.stdin:
                process.stdin.close()
            if process.stdout:
                process.stdout.close()
            if self._reader:
                self._reader.join(timeout=1)
            self._process = None


class _PinnedMCPHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, address: str, port: int, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._connect_address = address

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._connect_address, self.port), self.timeout
        )


class _PinnedMCPHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        address: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._connect_address = address

    def connect(self) -> None:
        raw_socket = socket.create_connection(
            (self._connect_address, self.port), self.timeout
        )
        try:
            self.sock = self._context.wrap_socket(raw_socket, server_hostname=self.host)
        except BaseException:
            raw_socket.close()
            raise


class MCPHttpClient(MCPStdioClient):
    """MCP Streamable HTTP with pinned DNS, JSON/SSE, GET streams and replay IDs."""

    _FORBIDDEN_HOST_SUFFIXES = (
        ".localhost",
        ".local",
        ".internal",
        ".home",
        ".lan",
        ".test",
        ".invalid",
        ".example",
        ".onion",
        ".arpa",
    )

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        project_root: Path,
        request_timeout_seconds: float | None = None,
    ) -> None:
        if config.transport != "http":
            raise ValueError("MCPHttpClient requires transport='http'")
        super().__init__(
            config,
            project_root=project_root,
            request_timeout_seconds=request_timeout_seconds,
        )
        self.session_id: str | None = None
        self._http_running = False
        self._ssl_context = ssl.create_default_context()
        self._stream_stop = threading.Event()
        self._stream_thread: threading.Thread | None = None
        self._stream_lock = threading.RLock()
        self._stream_connection: http.client.HTTPConnection | None = None
        self._last_event_id: str | None = None
        self._event_stream_disabled = False
        self._reconnect_delay = 0.2

    @property
    def is_running(self) -> bool:
        return self._http_running and not self._closed

    def _http_headers(
        self,
        *,
        accept: str = "application/json, text/event-stream",
        content_type: bool = True,
        include_last_event_id: bool = False,
    ) -> dict[str, str]:
        headers = {"Accept": accept}
        if content_type:
            headers["Content-Type"] = "application/json"
        if self.session_id:
            headers["MCP-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        if include_last_event_id and self._last_event_id:
            headers["Last-Event-ID"] = self._last_event_id
        for header, source in self.config.headers_env.items():
            value = os.environ.get(source)
            if value is None:
                raise MCPError(
                    f"Required host environment variable {source!r} is not set"
                )
            if len(value) > 8192 or any(
                ord(char) < 0x20 or ord(char) == 0x7F or ord(char) > 0xFF
                for char in value
            ):
                raise MCPError(
                    "MCP HTTP header environment value contains unsupported characters"
                )
            headers[header] = value
        return headers

    def _resolve_endpoint(self) -> tuple[str, int, str, str]:
        parsed = urllib.parse.urlsplit(self.config.url)
        scheme = parsed.scheme.lower()
        raw_host = parsed.hostname
        if scheme not in {"http", "https"} or not raw_host:
            raise MCPError("MCP HTTP endpoint is malformed")
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise MCPError("MCP HTTP endpoint port is invalid") from exc
        try:
            literal = ipaddress.ip_address(raw_host)
        except ValueError:
            try:
                host = raw_host.encode("idna").decode("ascii").lower().rstrip(".")
            except UnicodeError as exc:
                raise MCPError("MCP HTTP endpoint host is invalid") from exc
            if not host or host.endswith(self._FORBIDDEN_HOST_SUFFIXES):
                raise MCPError("MCP HTTP endpoint uses a local or special-use hostname")
            try:
                records = socket.getaddrinfo(
                    host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
                )
            except OSError as exc:
                raise MCPError("MCP HTTP endpoint could not be resolved") from exc
            if not records or len(records) > 32:
                raise MCPError("MCP HTTP endpoint returned an invalid DNS result")
            candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
            for record in records:
                try:
                    candidates.append(
                        ipaddress.ip_address(record[4][0].split("%", 1)[0])
                    )
                except ValueError as exc:
                    raise MCPError(
                        "MCP HTTP endpoint DNS returned an invalid IP"
                    ) from exc
            allow_loopback = host == "localhost"
        else:
            host = str(literal)
            candidates = [literal]
            allow_loopback = literal.is_loopback

        addresses: list[str] = []
        for address in candidates:
            if address.version == 6 and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            if allow_loopback and address.is_loopback:
                pass
            elif not address.is_global:
                raise MCPError("MCP HTTP endpoint resolves to a non-public IP address")
            if address.is_multicast or address.is_unspecified or address.is_reserved:
                raise MCPError("MCP HTTP endpoint resolves to a reserved IP address")
            address_text = str(address)
            if address_text not in addresses:
                addresses.append(address_text)
        if not addresses:
            raise MCPError("MCP HTTP endpoint has no usable IP address")
        return scheme, port, host, addresses[0]

    def _new_connection(self):
        scheme, port, host, address = self._resolve_endpoint()
        parsed = urllib.parse.urlsplit(self.config.url)
        path = urllib.parse.quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = urllib.parse.quote(parsed.query, safe="/?%:@!$&'()*+,;=-._~")
        target = path + (f"?{query}" if query else "")
        if scheme == "https":
            connection = _PinnedMCPHTTPSConnection(
                host, address, port, self.timeout_seconds, self._ssl_context
            )
        else:
            connection = _PinnedMCPHTTPConnection(
                host, address, port, self.timeout_seconds
            )
        return connection, target

    @staticmethod
    def _decode_http_body(body: bytes, content_type: str) -> list[dict[str, Any]]:
        if not body:
            return []
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MCPError("MCP HTTP server returned non-UTF-8 data") from exc
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type == "text/event-stream":
            messages: list[dict[str, Any]] = []
            data_lines: list[str] = []
            for line in text.splitlines() + [""]:
                if not line:
                    if data_lines:
                        data = "\n".join(data_lines)
                        try:
                            value = json.loads(data)
                        except json.JSONDecodeError as exc:
                            raise MCPError(
                                "MCP server sent invalid JSON in an SSE event"
                            ) from exc
                        if isinstance(value, dict):
                            messages.append(value)
                        elif isinstance(value, list) and all(
                            isinstance(item, dict) for item in value
                        ):
                            messages.extend(value)
                        else:
                            raise MCPError(
                                "MCP server sent an invalid JSON-RPC SSE event"
                            )
                        data_lines.clear()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            return messages
        if media_type != "application/json":
            raise MCPError("MCP HTTP server returned an unsupported content type")
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MCPError("MCP HTTP server returned invalid JSON") from exc
        if isinstance(value, dict):
            return [value]
        if isinstance(value, list) and all(isinstance(item, dict) for item in value):
            return value
        raise MCPError("MCP HTTP server returned an invalid JSON-RPC response")

    def _accept_session_id(self, value: str | None) -> None:
        if value is None:
            return
        if (
            not value
            or len(value) > 256
            or any(ord(char) < 0x21 or ord(char) > 0x7E for char in value)
        ):
            raise MCPError("MCP server sent an invalid session identifier")
        with self._stream_lock:
            if self.session_id is not None and self.session_id != value:
                raise MCPError("MCP server changed the active session identifier")
            self.session_id = value

    def _post_once(self, message: Mapping[str, Any]) -> list[dict[str, Any]]:
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        connection, target = self._new_connection()
        try:
            connection.request("POST", target, body=body, headers=self._http_headers())
            response = connection.getresponse()
            status = response.status
            self._accept_session_id(response.getheader("MCP-Session-Id"))
            if status in {404, 410}:
                self._http_running = False
            response_body = response.read(_MAX_RPC_LINE_CHARS + 1)
            if len(response_body) > _MAX_RPC_LINE_CHARS:
                raise MCPError("MCP HTTP response exceeded the size limit")
            is_notification = "method" in message and "id" not in message
            is_response = "method" not in message and "id" in message
            if is_notification or is_response:
                if status != 202 or response_body:
                    raise MCPError(
                        "MCP HTTP notification/response must receive an empty HTTP 202"
                    )
                return []
            if status != 200:
                raise MCPError(
                    f"MCP HTTP server returned HTTP {status} (expected status 200)"
                )
            return self._decode_http_body(
                response_body, response.getheader("Content-Type", "")
            )
        except MCPError:
            raise
        except (http.client.HTTPException, OSError, TimeoutError) as exc:
            self._http_running = False
            raise MCPError(
                f"MCP HTTP request failed ({exc.__class__.__name__})"
            ) from None
        finally:
            connection.close()

    def _post(
        self,
        message: Mapping[str, Any],
        *,
        cancellation_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        if cancellation_event is None:
            return self._post_once(message)
        if not callable(getattr(cancellation_event, "is_set", None)):
            raise TypeError("cancellation_event must provide is_set()")
        if cancellation_event.is_set():
            raise MCPError("MCP HTTP request cancelled before submission")
        finished = threading.Event()
        result: dict[str, Any] = {}

        def perform_request() -> None:
            try:
                result["messages"] = self._post_once(message)
            except Exception as exc:  # noqa: BLE001 - return worker failure to the caller.
                result["error"] = exc
            finally:
                finished.set()

        worker = threading.Thread(
            target=perform_request,
            name=f"efficientagent-mcp-http-{self.config.name}",
            daemon=True,
        )
        worker.start()
        while not finished.wait(0.05):
            if cancellation_event.is_set():
                if "id" in message and "method" in message:
                    try:
                        self._post_once(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/cancelled",
                                "params": {
                                    "requestId": message["id"],
                                    "reason": "Task cancellation requested",
                                },
                            }
                        )
                    except (MCPError, OSError, TimeoutError):
                        pass
                raise MCPError("MCP HTTP request cancelled")
        if "error" in result:
            raise result["error"]
        return result.get("messages", [])

    def _handle_http_message(self, message: Mapping[str, Any]) -> None:
        if message.get("jsonrpc") != "2.0":
            raise MCPError("MCP HTTP server sent an invalid JSON-RPC message")
        if "method" not in message:
            return
        if "id" not in message:
            self._handle_server_notification(message)
            return
        self._post_once(
            {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32601, "message": "Client method not supported"},
            }
        )

    def _dispatch_sse_data(self, value: str) -> None:
        try:
            messages = json.loads(value)
        except json.JSONDecodeError as exc:
            raise MCPError("MCP server sent invalid JSON in an SSE event") from exc
        if isinstance(messages, dict):
            self._handle_http_message(messages)
        elif isinstance(messages, list) and all(
            isinstance(item, dict) for item in messages
        ):
            for item in messages:
                self._handle_http_message(item)
        else:
            raise MCPError("MCP server sent an invalid JSON-RPC SSE event")

    def _read_sse_stream(self, response: http.client.HTTPResponse) -> None:
        data_lines: list[str] = []
        event_size = 0
        while not self._stream_stop.is_set():
            raw_line = response.readline(_MAX_RPC_LINE_CHARS + 1)
            if len(raw_line) > _MAX_RPC_LINE_CHARS:
                raise MCPError("MCP SSE line exceeded the size limit")
            if not raw_line:
                if data_lines:
                    self._dispatch_sse_data("\n".join(data_lines))
                return
            try:
                line = raw_line.decode("utf-8").rstrip("\r\n")
            except UnicodeDecodeError as exc:
                raise MCPError("MCP SSE stream is not valid UTF-8") from exc
            event_size += len(raw_line)
            if event_size > _MAX_RPC_LINE_CHARS:
                raise MCPError("MCP SSE event exceeded the size limit")
            if not line:
                if data_lines:
                    self._dispatch_sse_data("\n".join(data_lines))
                data_lines.clear()
                event_size = 0
                continue
            if line.startswith(":"):
                continue
            field_name, separator, value = line.partition(":")
            if separator and value.startswith(" "):
                value = value[1:]
            if field_name == "data":
                data_lines.append(value)
            elif field_name == "id" and "\0" not in value:
                if len(value) > 256 or any(
                    ord(char) < 0x20 or ord(char) > 0x7E for char in value
                ):
                    raise MCPError("MCP SSE event identifier is invalid")
                with self._stream_lock:
                    self._last_event_id = value
            elif field_name == "retry" and value.isdigit():
                self._reconnect_delay = max(0.1, min(int(value) / 1000, 10.0))

    def _event_stream_loop(self) -> None:
        backoff = max(0.1, min(self._reconnect_delay, 10.0))
        while not self._stream_stop.is_set() and self.is_running:
            connection = None
            try:
                connection, target = self._new_connection()
                with self._stream_lock:
                    if self._stream_stop.is_set():
                        connection.close()
                        return
                    self._stream_connection = connection
                headers = self._http_headers(
                    accept="text/event-stream",
                    content_type=False,
                    include_last_event_id=True,
                )
                connection.request("GET", target, headers=headers)
                response = connection.getresponse()
                self._accept_session_id(response.getheader("MCP-Session-Id"))
                if response.status in {405, 501}:
                    self._event_stream_disabled = True
                    return
                if response.status in {401, 403, 404, 410}:
                    if response.status in {404, 410}:
                        self._http_running = False
                    self._event_stream_disabled = True
                    return
                if response.status != 200:
                    raise MCPError(
                        f"MCP GET event stream returned HTTP {response.status}"
                    )
                content_type = response.getheader("Content-Type", "")
                if content_type.split(";", 1)[0].strip().lower() != "text/event-stream":
                    raise MCPError(
                        "MCP GET event stream returned an invalid content type"
                    )
                connected_at = time.monotonic()
                self._read_sse_stream(response)
                if time.monotonic() - connected_at >= 30:
                    backoff = max(0.1, min(self._reconnect_delay, 10.0))
            except (MCPError, http.client.HTTPException, OSError, TimeoutError):
                if self._stream_stop.is_set() or not self.is_running:
                    return
            finally:
                if connection is not None:
                    with self._stream_lock:
                        if self._stream_connection is connection:
                            self._stream_connection = None
                    connection.close()
            if self._stream_stop.wait(backoff):
                return
            backoff = min(max(backoff * 2, self._reconnect_delay), 10.0)

    def _start_event_stream(self) -> None:
        if self._event_stream_disabled or not self.is_running:
            return
        with self._stream_lock:
            if self._stream_thread is not None and self._stream_thread.is_alive():
                return
            self._stream_thread = threading.Thread(
                target=self._event_stream_loop,
                name=f"efficientagent-mcp-events-{self.config.name}",
                daemon=True,
            )
            self._stream_thread.start()

    def start(self) -> None:
        with self._request_lock:
            if self.is_running:
                return
            if self._closed:
                raise MCPError("MCP HTTP client has been closed")
            self._http_running = True
            try:
                result = self.request(
                    "initialize",
                    {
                        "protocolVersion": _MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "EfficientAgent", "version": "0.1.0"},
                    },
                )
                if not isinstance(result, dict):
                    raise MCPError("MCP initialize returned an invalid result")
                protocol_version = str(result.get("protocolVersion", ""))
                if protocol_version not in _MCP_HTTP_SUPPORTED_PROTOCOL_VERSIONS:
                    raise MCPError(
                        "MCP HTTP server selected an unsupported protocol version"
                    )
                self.protocol_version = protocol_version
                self.server_info = (
                    result.get("serverInfo", {})
                    if isinstance(result.get("serverInfo"), dict)
                    else {}
                )
                self.capabilities = (
                    result.get("capabilities", {})
                    if isinstance(result.get("capabilities"), dict)
                    else {}
                )
                self.notify("notifications/initialized")
            except BaseException:
                self.close()
                raise
        self._start_event_stream()

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        with self._request_lock:
            if not self.is_running:
                raise MCPError(f"MCP HTTP server {self.config.name!r} is not running")
            message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = dict(params)
            self._post(message)

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        cancellation_event: threading.Event | None = None,
        progress_callback: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> Any:
        with self._request_lock:
            if not self.is_running:
                raise MCPError(f"MCP HTTP server {self.config.name!r} is not running")
            if cancellation_event is not None and not callable(
                getattr(cancellation_event, "is_set", None)
            ):
                raise TypeError("cancellation_event must provide is_set()")
            if cancellation_event is not None and cancellation_event.is_set():
                raise MCPError(
                    f"MCP HTTP request cancelled before submission: {method}"
                )
            request_id = self._next_id
            self._next_id += 1
            request_params, progress_token = self._prepare_request_params(
                request_id, params, progress_callback
            )
            message: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
            }
            if request_params is not None:
                message["params"] = request_params
            try:
                responses = self._post(message, cancellation_event=cancellation_event)
                for response in responses:
                    if "method" in response:
                        self._handle_http_message(response)
                        continue
                    if response.get("jsonrpc") != "2.0":
                        raise MCPError(
                            "MCP HTTP server returned an invalid JSON-RPC message"
                        )
                    if response.get("id") != request_id:
                        continue
                    error = response.get("error")
                    if error:
                        error_message = (
                            error.get("message", "unknown error")
                            if isinstance(error, dict)
                            else "unknown error"
                        )
                        raise MCPError(
                            f"MCP method {method!r} failed: {str(error_message)[:500]}"
                        )
                    if "result" not in response:
                        raise MCPError(
                            f"MCP method {method!r} returned neither result nor error"
                        )
                    return response["result"]
                raise MCPError(f"MCP HTTP response contained no result for {method!r}")
            finally:
                self._release_progress_token(progress_token)

    def close(self) -> None:
        with self._request_lock:
            if self._closed:
                return
            self._stream_stop.set()
            with self._stream_lock:
                stream_connection = self._stream_connection
                self._stream_connection = None
            if stream_connection is not None:
                stream_connection.close()
            session_id = self.session_id
            if self._http_running and session_id:
                connection = None
                try:
                    connection, target = self._new_connection()
                    connection.request(
                        "DELETE",
                        target,
                        headers=self._http_headers(content_type=False),
                    )
                    response = connection.getresponse()
                    response.read(1024)
                except (MCPError, http.client.HTTPException, OSError, TimeoutError):
                    pass
                finally:
                    if connection is not None:
                        connection.close()
            self._http_running = False
            self._closed = True
            self.session_id = None
        thread = self._stream_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)


@dataclass
class _ManagedServer:
    config: MCPServerConfig
    client: MCPStdioClient
    tool_names: tuple[str, ...]
    tools: tuple[tuple[ToolDefinition, Any], ...]


class MCPManager:
    """Manage explicitly approved stdio/HTTP MCP servers and their tools."""

    def __init__(self, tools: ToolEngine, project_root: Path) -> None:
        self.tools = tools
        self.project_root = Path(project_root).resolve(strict=True)
        self.permissions = tools.permissions
        self._servers: dict[str, _ManagedServer] = {}
        self._lock = threading.RLock()
        self._progress_callback: (
            Callable[[str, Mapping[str, Any], Mapping[str, Any]], None] | None
        ) = None

    def set_progress_callback(
        self,
        callback: Callable[[str, Mapping[str, Any], Mapping[str, Any]], None] | None,
    ) -> None:
        """Forward bounded server progress with the active session/tool context."""
        if callback is not None and not callable(callback):
            raise TypeError("progress callback must be callable")
        with self._lock:
            self._progress_callback = callback

    def list_servers(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(
                {
                    "name": name,
                    "running": managed.client.is_running,
                    "tool_count": len(managed.tool_names),
                    "protocol_version": managed.client.protocol_version,
                }
                for name, managed in sorted(self._servers.items())
            )

    @staticmethod
    def _tool_name(server_name: str, remote_name: str) -> str:
        def safe(value: str) -> str:
            replaced = re.sub(r"[^A-Za-z0-9_-]", "_", value).strip("_") or "tool"
            if not replaced[0].isalpha():
                replaced = "x_" + replaced
            return replaced

        raw = f"mcp_{safe(server_name)}__{safe(remote_name)}"
        if len(raw) <= 64:
            return raw
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        return f"{raw[:55]}_{digest}"

    def _build_tools(
        self,
        server_name: str,
        client: MCPStdioClient,
        remote_tools: tuple[dict[str, Any], ...],
    ) -> tuple[tuple[ToolDefinition, Any], ...]:
        built: list[tuple[ToolDefinition, Any]] = []
        seen: set[str] = set()
        for remote in remote_tools:
            remote_name = remote.get("name")
            if not isinstance(remote_name, str) or not remote_name.strip():
                raise MCPError(
                    f"MCP server {server_name!r} exposed a tool without a name"
                )
            name = self._tool_name(server_name, remote_name)
            if name in seen:
                raise MCPError(
                    f"MCP server {server_name!r} exposed colliding tool names"
                )
            seen.add(name)
            schema = remote.get("inputSchema", {"type": "object", "properties": {}})
            if not isinstance(schema, dict):
                raise MCPError(f"MCP tool {remote_name!r} has an invalid input schema")
            description = remote.get("description", "")
            if not isinstance(description, str):
                description = ""
            description = description[:_MAX_TOOL_DESCRIPTION_CHARS]
            definition = ToolDefinition(
                name=name,
                description=f"MCP server {server_name}: {description}",
                parameters=schema,
                # An MCP annotation is advisory, not a security permission. All remote
                # calls are serialized and approved individually by default.
                read_only=False,
            )

            def handler(
                arguments: Mapping[str, Any],
                *,
                _server_name: str = server_name,
                _remote_name: str = remote_name,
                _client: MCPStdioClient = client,
            ) -> str:
                with self._lock:
                    current = self._servers.get(_server_name)
                    if current is None or current.client is not _client:
                        raise MCPError(f"MCP server {_server_name!r} was unloaded")
                    context = dict(self.tools.execution_context)
                    cancellation_event = context.get("cancellation_event")
                    if (
                        cancellation_event is not None
                        and callable(getattr(cancellation_event, "is_set", None))
                        and cancellation_event.is_set()
                    ):
                        raise MCPError("MCP tool call cancelled before submission")
                    self.permissions.require_approval(
                        "mcp_tool_call",
                        {
                            "server": _server_name,
                            "tool": _remote_name,
                            "arguments": dict(arguments),
                        },
                    )
                    progress_callback = self._progress_callback
                    tool_context = {
                        key: value
                        for key, value in context.items()
                        if key in {"session_id", "tool_call_id"}
                        and isinstance(value, str)
                    }
                    on_progress = None
                    if progress_callback is not None:

                        def on_progress(params: Mapping[str, Any]) -> None:
                            safe_params: dict[str, Any] = {}
                            for key in ("progress", "total"):
                                value = params.get(key)
                                if (
                                    isinstance(value, (int, float))
                                    and not isinstance(value, bool)
                                    and (isinstance(value, int) or math.isfinite(value))
                                    and value >= 0
                                ):
                                    safe_params[key] = value
                            message = params.get("message")
                            if isinstance(message, str):
                                safe_params["message"] = "".join(
                                    char
                                    for char in message
                                    if char in "\\t" or ord(char) >= 0x20
                                )[:256]
                            try:
                                progress_callback(
                                    _server_name, tool_context, safe_params
                                )
                            except Exception:  # noqa: BLE001 - progress is telemetry only.
                                return

                    return _client.call_tool(
                        _remote_name,
                        arguments,
                        cancellation_event=cancellation_event,
                        progress_callback=on_progress,
                    )

            built.append((definition, handler))
        return tuple(built)

    def register(self, config: MCPServerConfig) -> tuple[str, ...]:
        """Approve, start, initialize, discover and register one MCP server."""
        with self._lock:
            if config.name in self._servers:
                raise MCPError(f"MCP server {config.name!r} is already registered")
            cwd = config.cwd.expanduser()
            resolved_cwd = (
                cwd if cwd.is_absolute() else self.project_root / cwd
            ).resolve()
            try:
                resolved_cwd.relative_to(self.project_root)
            except ValueError as exc:
                raise MCPError(
                    "MCP server working directory must remain inside the project"
                ) from exc
            approval_details: dict[str, Any] = {
                "server": config.name,
                "transport": config.transport,
            }
            if config.transport == "stdio":
                approval_details.update(
                    {"command": list(config.command), "cwd": str(resolved_cwd)}
                )
                client: MCPStdioClient = MCPStdioClient(
                    config, project_root=self.project_root
                )
            else:
                approval_details["endpoint"] = config.url
                client = MCPHttpClient(config, project_root=self.project_root)
            self.permissions.require_approval("mcp_server_start", approval_details)
            registered_names: list[str] = []
            try:
                client.start()
                definitions = self._build_tools(
                    config.name, client, client.list_tools()
                )
                for definition, handler in definitions:
                    self.tools.register_tool(definition, handler)
                    registered_names.append(definition.name)
            except BaseException:
                for name in registered_names:
                    self.tools.unregister_tool(name)
                client.close()
                raise
            names = tuple(definition.name for definition, _handler in definitions)
            self._servers[config.name] = _ManagedServer(
                config=config,
                client=client,
                tool_names=names,
                tools=definitions,
            )
            return names

    def refresh_tools(self, server_name: str) -> tuple[str, ...]:
        """Re-discover a running server's tools and replace its registered tool set."""
        with self._lock:
            managed = self._servers.get(server_name)
            if managed is None:
                raise MCPError(f"MCP server {server_name!r} is not registered")
            new_tools = self._build_tools(
                server_name, managed.client, managed.client.list_tools()
            )
            for name in managed.tool_names:
                self.tools.unregister_tool(name)
            registered: list[str] = []
            try:
                for definition, handler in new_tools:
                    self.tools.register_tool(definition, handler)
                    registered.append(definition.name)
            except BaseException:
                for name in registered:
                    self.tools.unregister_tool(name)
                for definition, handler in managed.tools:
                    self.tools.register_tool(definition, handler)
                raise
            names = tuple(definition.name for definition, _handler in new_tools)
            managed.tool_names = names
            managed.tools = new_tools
            return names

    def unregister(self, server_name: str) -> bool:
        with self._lock:
            managed = self._servers.pop(server_name, None)
            if managed is None:
                return False
            for name in managed.tool_names:
                self.tools.unregister_tool(name)
            managed.client.close()
            return True

    def list_resources(self, server_name: str) -> tuple[dict[str, Any], ...]:
        with self._lock:
            managed = self._get_server(server_name)
            return managed.client.list_resources()

    def read_resource(self, server_name: str, uri: str) -> dict[str, Any]:
        with self._lock:
            managed = self._get_server(server_name)
            self.permissions.require_approval(
                "mcp_resource_read", {"server": server_name, "uri": uri}
            )
            return managed.client.read_resource(uri)

    def list_prompts(self, server_name: str) -> tuple[dict[str, Any], ...]:
        with self._lock:
            managed = self._get_server(server_name)
            return managed.client.list_prompts()

    def get_prompt(
        self, server_name: str, name: str, arguments: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        with self._lock:
            managed = self._get_server(server_name)
            self.permissions.require_approval(
                "mcp_prompt_get", {"server": server_name, "prompt": name}
            )
            return managed.client.get_prompt(name, arguments)

    def _get_server(self, name: str) -> _ManagedServer:
        managed = self._servers.get(name)
        if managed is None or not managed.client.is_running:
            raise MCPError(f"MCP server {name!r} is not running")
        return managed

    def close(self) -> None:
        with self._lock:
            for name in tuple(self._servers):
                self.unregister(name)
