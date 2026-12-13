"""MCP stdio and Streamable HTTP clients with managed tool/resource/prompt access.

No server is contacted until it is explicitly registered through ``MCPManager``.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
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
_MCP_PROTOCOL_VERSION = "2024-11-05"
_MCP_HTTP_PROTOCOL_VERSION = "2025-03-26"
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
            if any(
                char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F
                for char in self.url
            ):
                raise ValueError("MCP HTTP url cannot contain whitespace or controls")
            parsed = urllib.parse.urlparse(self.url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("MCP HTTP url must be an absolute http(s) URL")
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
            try:
                is_loopback = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                is_loopback = parsed.hostname.lower() == "localhost"
            if parsed.scheme != "https" and not is_loopback:
                raise ValueError(
                    "MCP HTTP endpoints must use HTTPS unless they are loopback"
                )
            reserved_headers = {
                "accept",
                "connection",
                "content-length",
                "content-type",
                "host",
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

    def request(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        with self._request_lock:
            if not self.is_running:
                raise MCPError(f"MCP server {self.config.name!r} is not running")
            request_id = self._next_id
            self._next_id += 1
            message: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
            }
            if params is not None:
                message["params"] = dict(params)
            self._write(message)
            deadline = time.monotonic() + self.timeout_seconds

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.close()
                    raise MCPError(f"MCP request timed out: {method}")
                try:
                    line = self._lines.get(timeout=remaining)
                except queue.Empty:
                    self.close()
                    raise MCPError(f"MCP request timed out: {method}") from None
                if line is None:
                    raise MCPError(f"MCP server {self.config.name!r} exited")
                if line == "__EFFICIENTAGENT_MCP_OVERSIZED_LINE__":
                    self.close()
                    raise MCPError("MCP server sent an oversized JSON-RPC line")
                try:
                    response = json.loads(line)
                except json.JSONDecodeError as exc:
                    self.close()
                    raise MCPError("MCP server wrote non-JSON data to stdout") from exc
                if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
                    self.close()
                    raise MCPError("MCP server returned an invalid JSON-RPC message")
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
                # MCP servers may send notifications or unsupported client requests.
                if "method" in response and "id" in response:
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

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> str:
        result = self.request(
            "tools/call", {"name": name, "arguments": dict(arguments)}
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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


class MCPHttpClient(MCPStdioClient):
    """MCP Streamable HTTP client for POST JSON and finite SSE responses.

    The client does not establish a long-lived server-to-client GET stream; it
    supports synchronous request/response operations used by tool discovery and
    execution. Redirects are disabled to avoid forwarding configured credentials.
    """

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
        self._opener = urllib.request.build_opener(_NoRedirectHandler)

    @property
    def is_running(self) -> bool:
        return self._http_running and not self._closed

    def _http_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["MCP-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        for header, source in self.config.headers_env.items():
            value = os.environ.get(source)
            if value is None:
                raise MCPError(
                    f"Required host environment variable {source!r} is not set"
                )
            if any(
                ord(char) < 0x20 or ord(char) == 0x7F or ord(char) > 0xFF
                for char in value
            ):
                raise MCPError(
                    "MCP HTTP header environment value contains unsupported characters"
                )
            headers[header] = value
        return headers

    def _decode_http_body(self, body: bytes, content_type: str) -> list[dict[str, Any]]:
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

    def _post(self, message: Mapping[str, Any]) -> list[dict[str, Any]]:
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        request = urllib.request.Request(
            self.config.url,
            data=body,
            headers=self._http_headers(),
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self.timeout_seconds) as response:
                status = response.status
                session_id = response.headers.get("MCP-Session-Id")
                if session_id:
                    self.session_id = session_id
                response_body = response.read(_MAX_RPC_LINE_CHARS + 1)
                if len(response_body) > _MAX_RPC_LINE_CHARS:
                    raise MCPError("MCP HTTP response exceeded the size limit")
                if "id" not in message:
                    if status != 202 or response_body:
                        raise MCPError(
                            "MCP HTTP notification must receive an empty HTTP 202 response"
                        )
                    return []
                if status != 200:
                    raise MCPError(
                        f"MCP HTTP request expected status 200, received {status}"
                    )
                content_type = response.headers.get_content_type()
                return self._decode_http_body(response_body, content_type)
        except urllib.error.HTTPError as exc:
            if exc.code in {404, 410}:
                self._http_running = False
            raise MCPError(f"MCP HTTP server returned HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self._http_running = False
            raise MCPError(
                f"MCP HTTP request failed ({exc.__class__.__name__})"
            ) from None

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
                        "protocolVersion": _MCP_HTTP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "EfficientAgent", "version": "0.1.0"},
                    },
                )
                if not isinstance(result, dict):
                    raise MCPError("MCP initialize returned an invalid result")
                self.protocol_version = str(result.get("protocolVersion", "")) or None
                if self.protocol_version != _MCP_HTTP_PROTOCOL_VERSION:
                    raise MCPError(
                        "MCP HTTP server selected an unsupported protocol version"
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

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        with self._request_lock:
            if not self.is_running:
                raise MCPError(f"MCP HTTP server {self.config.name!r} is not running")
            message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = dict(params)
            self._post(message)

    def request(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        with self._request_lock:
            if not self.is_running:
                raise MCPError(f"MCP HTTP server {self.config.name!r} is not running")
            request_id = self._next_id
            self._next_id += 1
            message: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
            }
            if params is not None:
                message["params"] = dict(params)
            responses = self._post(message)
            for response in responses:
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

    def close(self) -> None:
        with self._request_lock:
            if self._closed:
                return
            session_id = self.session_id
            if self._http_running and session_id:
                try:
                    request = urllib.request.Request(
                        self.config.url,
                        headers=self._http_headers(),
                        method="DELETE",
                    )
                    with self._opener.open(
                        request, timeout=self.timeout_seconds
                    ) as response:
                        response.read(1024)
                except (
                    MCPError,
                    urllib.error.HTTPError,
                    urllib.error.URLError,
                    TimeoutError,
                    OSError,
                ):
                    pass
            self._http_running = False
            self._closed = True
            self.session_id = None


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
                    self.permissions.require_approval(
                        "mcp_tool_call",
                        {
                            "server": _server_name,
                            "tool": _remote_name,
                            "arguments": dict(arguments),
                        },
                    )
                    return _client.call_tool(_remote_name, arguments)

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
