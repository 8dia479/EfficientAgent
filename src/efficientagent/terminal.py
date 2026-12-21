"""Managed argv commands and reconnectable Unix-domain terminal sessions."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from .errors import ToolExecutionError

_MAX_COMMAND_ARGS = 64
_MAX_COMMAND_ARG_CHARS = 4096
_MAX_TERMINAL_INPUT_BYTES = 65_536
_MAX_TERMINAL_READ_BYTES = 6000
_MAX_TERMINAL_OUTPUT_BYTES = 1_000_000
_MAX_TERMINAL_LIFETIME_SECONDS = 3600
_MAX_IPC_MESSAGE_BYTES = 128_000
_SESSION_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_SUPERVISOR_PROCESSES: dict[int, subprocess.Popen[Any]] = {}
_SUPERVISOR_PROCESSES_LOCK = threading.Lock()
_SUPERVISOR_REAPER_STOP = threading.Event()
_SUPERVISOR_REAPER_THREAD: threading.Thread | None = None


def _supervisor_reaper() -> None:
    while not _SUPERVISOR_REAPER_STOP.wait(0.25):
        with _SUPERVISOR_PROCESSES_LOCK:
            finished = [
                pid
                for pid, process in _SUPERVISOR_PROCESSES.items()
                if process.poll() is not None
            ]
            for pid in finished:
                _SUPERVISOR_PROCESSES.pop(pid, None)


def _retain_supervisor(process: subprocess.Popen[Any]) -> None:
    global _SUPERVISOR_REAPER_THREAD
    with _SUPERVISOR_PROCESSES_LOCK:
        _SUPERVISOR_PROCESSES[process.pid] = process
        if _SUPERVISOR_REAPER_THREAD is None:
            _SUPERVISOR_REAPER_THREAD = threading.Thread(
                target=_supervisor_reaper,
                name="efficientagent-supervisor-reaper",
                daemon=True,
            )
            _SUPERVISOR_REAPER_THREAD.start()


def _detach_supervisor_handles_at_exit() -> None:
    """Let independent supervisors survive interpreter shutdown without warnings."""
    _SUPERVISOR_REAPER_STOP.set()
    with _SUPERVISOR_PROCESSES_LOCK:
        processes = tuple(_SUPERVISOR_PROCESSES.values())
        _SUPERVISOR_PROCESSES.clear()
    for process in processes:
        if process.poll() is None:
            process._child_created = False  # type: ignore[attr-defined]


atexit.register(_detach_supervisor_handles_at_exit)


class TerminalStateStore(Protocol):
    def create_terminal_session(self, **values: Any) -> dict[str, Any]: ...

    def load_terminal_session(self, terminal_id: str) -> dict[str, Any] | None: ...

    def update_terminal_session(
        self, terminal_id: str, **values: Any
    ) -> dict[str, Any] | None: ...

    def list_terminal_sessions(
        self,
        *,
        agent_session_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...


def safe_command_environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Keep the local environment except values whose names look credential-like."""
    values = os.environ if source is None else source
    result: dict[str, str] = {}
    for name, value in values.items():
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        upper = name.upper()
        if any(
            marker in upper
            for marker in (
                "KEY",
                "TOKEN",
                "SECRET",
                "PASSWORD",
                "PASSWD",
                "CREDENTIAL",
                "AUTH",
            )
        ):
            continue
        if "\0" not in name and "\0" not in value:
            result[name] = value
    return result


def validate_argv(command: Sequence[str]) -> tuple[str, ...]:
    if (
        not isinstance(command, (list, tuple))
        or not command
        or len(command) > _MAX_COMMAND_ARGS
        or not all(
            isinstance(part, str) and part and "\0" not in part for part in command
        )
        or any(len(part) > _MAX_COMMAND_ARG_CHARS for part in command)
    ):
        raise ToolExecutionError(
            "command must be a bounded non-empty argv array of strings"
        )
    total = sum(len(part.encode("utf-8", errors="replace")) for part in command)
    if total > 32_768:
        raise ToolExecutionError("command arguments exceed 32768 UTF-8 bytes")
    return tuple(command)


_SECRET_MARKERS = (
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "apikey",
    "authorization",
    "auth",
    "cookie",
    "privatekey",
    "code",
    "signature",
    "jwt",
    "sessionid",
    "accesskey",
)
_SECRET_VALUE_OPTIONS = {
    "-h",
    "--header",
    "--cookie",
    "--user",
    "--password",
    "--token",
}
_URL_PATTERN = re.compile(r"""https?://[^\s'"<>]+""", re.IGNORECASE)


def redact_argv_for_approval(command: Sequence[str]) -> list[str]:
    """Redact common CLI/env/header/URL credentials before showing command approval."""

    def secret_name(value: str) -> bool:
        normalized = re.sub(r"[^a-z0-9]", "", value.lower())
        return any(marker in normalized for marker in _SECRET_MARKERS)

    def redact_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        trailing = ""
        while raw and raw[-1] in "),.;]}":
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        try:
            parsed = urllib.parse.urlsplit(raw)
            if not parsed.hostname:
                return match.group(0)
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            if parsed.port is not None:
                host += f":{parsed.port}"
            fields = urllib.parse.parse_qsl(
                parsed.query, keep_blank_values=True, max_num_fields=100
            )
            query = urllib.parse.urlencode(
                [
                    (name, "[redacted]" if secret_name(name) else value)
                    for name, value in fields
                ]
            )
            return (
                urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, query, ""))
                + trailing
            )
        except (ValueError, UnicodeError):
            return "[redacted-url]" + trailing

    redacted: list[str] = []
    redact_next = False
    for part in command:
        if redact_next:
            redacted.append("[redacted]")
            redact_next = False
            continue
        if part.lower() in _SECRET_VALUE_OPTIONS:
            redacted.append(part)
            redact_next = True
            continue
        safe_part = _URL_PATTERN.sub(redact_url, part)
        if safe_part != part:
            redacted.append(safe_part)
            continue
        if "=" in part:
            name, _value = part.split("=", 1)
            if secret_name(name) or name.lower() in {"--header", "--cookie", "--user"}:
                redacted.append(f"{name}=[redacted]")
                continue
        if re.match(
            r"^\s*(authorization|proxy-authorization|cookie|set-cookie|x-api-key|api-key|x-auth-token)\s*:",
            part,
            re.IGNORECASE,
        ):
            redacted.append("[redacted-header]")
            continue
        redacted.append(_URL_PATTERN.sub(redact_url, part))
    return redacted


def _terminate_process(
    process: subprocess.Popen[Any], grace_seconds: float = 1.0
) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
    except (ProcessLookupError, OSError):
        pass
    try:
        process.wait(timeout=max(0.05, grace_seconds))
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except (ProcessLookupError, OSError):
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _private_socket_directory() -> Path:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    directory = Path(tempfile.gettempdir()) / f"ea-{uid}"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise ToolExecutionError("managed terminal socket directory is unsafe")
    try:
        directory.chmod(0o700)
    except OSError as exc:
        raise ToolExecutionError(
            "managed terminal socket directory is not private"
        ) from exc
    return directory


class ManagedTerminalManager:
    """One-shot command execution and private, reconnectable local PTY sessions."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        store: TerminalStateStore | None = None,
        max_command_output_bytes: int = 1_000_000,
        max_active_sessions: int = 16,
    ) -> None:
        self.root = Path(workspace_root).resolve(strict=True)
        self.store = store
        self.max_command_output_bytes = max(
            1024, min(max_command_output_bytes, 10_000_000)
        )
        self.max_active_sessions = max(1, min(max_active_sessions, 64))

    @staticmethod
    def safe_environment() -> dict[str, str]:
        return safe_command_environment()

    def run_command(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: float,
        environment: Mapping[str, str] | None = None,
    ) -> str:
        argv = validate_argv(command)
        if not 0.1 <= timeout_seconds <= _MAX_TERMINAL_LIFETIME_SECONDS:
            raise ToolExecutionError("command timeout is out of range")
        env = safe_command_environment() if environment is None else dict(environment)
        try:
            process = subprocess.Popen(
                argv,
                cwd=self.root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                bufsize=0,
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            raise ToolExecutionError(
                f"cannot start command ({exc.__class__.__name__})"
            ) from None
        output_lock = threading.Lock()
        captured = {"stdout": bytearray(), "stderr": bytearray()}
        observed = {"stdout": 0, "stderr": 0}
        per_stream_limit = max(1, self.max_command_output_bytes // 2)

        def drain(name: str, stream: Any) -> None:
            try:
                while True:
                    chunk = stream.read(65_536)
                    if not chunk:
                        break
                    with output_lock:
                        observed[name] += len(chunk)
                        available = per_stream_limit - len(captured[name])
                        if available > 0:
                            captured[name].extend(chunk[:available])
            except (OSError, ValueError):
                pass

        readers = [
            threading.Thread(
                target=drain,
                args=(name, stream),
                name=f"efficientagent-command-{name}",
                daemon=True,
            )
            for name, stream in (("stdout", process.stdout), ("stderr", process.stderr))
            if stream is not None
        ]
        for reader in readers:
            reader.start()
        started = time.monotonic()
        timed_out = False
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process(process, grace_seconds=0.5)
        finally:
            for reader in readers:
                reader.join(timeout=3)
            if any(reader.is_alive() for reader in readers) and os.name == "posix":
                _terminate_process(process, grace_seconds=0.1)
                for reader in readers:
                    reader.join(timeout=1)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        elapsed = time.monotonic() - started
        sections: list[str] = []
        for name in ("stdout", "stderr"):
            text = bytes(captured[name]).decode("utf-8", errors="replace")
            sections.append(f"{name}:\n{text or '(no output)'}")
        captured_bytes = sum(len(value) for value in captured.values())
        observed_bytes = sum(observed.values())
        if observed_bytes > captured_bytes:
            sections.append(
                "… [command output truncated after "
                f"{captured_bytes} of at least {observed_bytes} bytes]"
            )
        status = (
            f"Command timed out after {timeout_seconds:g}s"
            if timed_out
            else f"exit_code={process.returncode}"
        )
        return f"{status} | elapsed={elapsed:.2f}s\n" + "\n".join(sections)

    def _require_store(self) -> TerminalStateStore:
        if self.store is None:
            raise ToolExecutionError(
                "managed terminal sessions require a SessionStore-backed AgentRuntime"
            )
        return self.store

    @staticmethod
    def _validate_session_id(terminal_id: str) -> str:
        if not isinstance(terminal_id, str) or not _SESSION_ID_RE.fullmatch(
            terminal_id
        ):
            raise ToolExecutionError("terminal session id is invalid")
        return terminal_id

    def _socket_path(self, terminal_id: str) -> Path:
        path = (
            _private_socket_directory()
            / f"{self._validate_session_id(terminal_id)}.sock"
        )
        if len(os.fsencode(path)) >= 100:
            raise ToolExecutionError("local socket path is too long for this platform")
        return path

    def _assert_owner(
        self, terminal_id: str, owner_session_id: str | None
    ) -> dict[str, Any]:
        store = self._require_store()
        record = store.load_terminal_session(self._validate_session_id(terminal_id))
        if record is None:
            raise ToolExecutionError("terminal session was not found")
        if (
            owner_session_id is not None
            and record["agent_session_id"] != owner_session_id
        ):
            raise ToolExecutionError(
                "terminal session belongs to another Agent session"
            )
        return record

    def _rpc(
        self,
        terminal_id: str,
        operation: str,
        *,
        payload: Mapping[str, Any] | None = None,
        timeout_seconds: float = 3.0,
    ) -> dict[str, Any]:
        path = self._socket_path(terminal_id)
        message = json.dumps(
            {"terminal_id": terminal_id, "operation": operation, **dict(payload or {})},
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(message) > _MAX_IPC_MESSAGE_BYTES:
            raise ToolExecutionError("terminal request exceeds its IPC size limit")
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(timeout_seconds)
            client.connect(str(path))
            client.sendall(message + b"\n")
            received = bytearray()
            while len(received) <= _MAX_IPC_MESSAGE_BYTES:
                chunk = client.recv(
                    min(16_384, _MAX_IPC_MESSAGE_BYTES + 1 - len(received))
                )
                if not chunk:
                    break
                received.extend(chunk)
                if b"\n" in received:
                    break
        except (OSError, TimeoutError):
            raise ToolExecutionError(
                "terminal supervisor is unavailable; process state may need manual review"
            ) from None
        finally:
            try:
                client.close()  # type: ignore[possibly-undefined]
            except (OSError, UnboundLocalError):
                pass
        if len(received) > _MAX_IPC_MESSAGE_BYTES or b"\n" not in received:
            raise ToolExecutionError("terminal supervisor returned an invalid response")
        try:
            response = json.loads(bytes(received).split(b"\n", 1)[0].decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise ToolExecutionError(
                "terminal supervisor response is malformed"
            ) from exc
        if not isinstance(response, dict):
            raise ToolExecutionError("terminal supervisor response is malformed")
        if response.get("ok") is not True:
            error = response.get("error")
            raise ToolExecutionError(
                str(error)[:300]
                if isinstance(error, str)
                else "terminal operation failed"
            )
        result = response.get("result", {})
        if not isinstance(result, dict):
            raise ToolExecutionError("terminal supervisor result is malformed")
        return result

    def _update_state_from_result(
        self, terminal_id: str, result: Mapping[str, Any]
    ) -> None:
        status = result.get("status")
        if status not in {
            "running",
            "exited",
            "timed_out",
            "stopped",
            "lost",
            "failed",
        }:
            return
        self._require_store().update_terminal_session(
            terminal_id,
            status=status,
            pid=result.get("pid"),
            exit_code=result.get("exit_code"),
            timed_out=bool(result.get("timed_out", False)),
        )

    def start(
        self,
        command: Sequence[str],
        *,
        owner_session_id: str,
        tool_call_id: str,
        use_pty: bool,
        timeout_seconds: int,
        rows: int = 24,
        columns: int = 80,
        environment: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        argv = validate_argv(command)
        store = self._require_store()
        if os.name != "posix":
            raise ToolExecutionError(
                "managed PTY/background sessions require POSIX Unix sockets"
            )
        if not isinstance(owner_session_id, str) or not owner_session_id:
            raise ToolExecutionError(
                "terminal_start requires an active AgentRuntime session"
            )
        if not isinstance(tool_call_id, str) or not tool_call_id:
            raise ToolExecutionError("terminal_start requires an active tool call")
        if not isinstance(use_pty, bool):
            raise ToolExecutionError("pty must be a boolean")
        if (
            not isinstance(timeout_seconds, int)
            or isinstance(timeout_seconds, bool)
            or not 1 <= timeout_seconds <= _MAX_TERMINAL_LIFETIME_SECONDS
        ):
            raise ToolExecutionError(
                "terminal timeout must be between 1 and 3600 seconds"
            )
        if not isinstance(rows, int) or isinstance(rows, bool) or not 1 <= rows <= 200:
            raise ToolExecutionError("terminal rows must be between 1 and 200")
        if (
            not isinstance(columns, int)
            or isinstance(columns, bool)
            or not 20 <= columns <= 500
        ):
            raise ToolExecutionError("terminal columns must be between 20 and 500")
        active = self.list_sessions(
            status="running", limit=self.max_active_sessions + 1
        )
        if len(active) >= self.max_active_sessions:
            raise ToolExecutionError("maximum managed terminal session count reached")
        terminal_id = str(uuid.uuid4())
        socket_path = self._socket_path(terminal_id)
        safe_env = (
            safe_command_environment()
            if environment is None
            else safe_command_environment(environment)
        )
        store.create_terminal_session(
            terminal_id=terminal_id,
            agent_session_id=owner_session_id,
            tool_call_id=tool_call_id,
            pid=None,
            supervisor_pid=None,
            socket_path=str(socket_path),
            cwd=str(self.root),
            command_name=Path(argv[0]).name[:128],
            command_sha256=hashlib.sha256(
                json.dumps(argv, ensure_ascii=True, separators=(",", ":")).encode()
            ).hexdigest(),
            use_pty=use_pty,
            status="starting",
        )
        config = {
            "terminal_id": terminal_id,
            "command": list(argv),
            "cwd": str(self.root),
            "environment": safe_env,
            "use_pty": use_pty,
            "timeout_seconds": timeout_seconds,
            "rows": rows,
            "columns": columns,
            "max_output_bytes": _MAX_TERMINAL_OUTPUT_BYTES,
        }
        config_bytes = json.dumps(
            config, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        if len(config_bytes) > 1_000_000:
            store.update_terminal_session(terminal_id, status="failed")
            raise ToolExecutionError(
                "terminal launch configuration exceeds its size limit"
            )
        try:
            supervisor = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).with_name("terminal_supervisor.py")),
                    "--socket",
                    str(socket_path),
                    "--terminal-id",
                    terminal_id,
                ],
                cwd=self.root,
                env=safe_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                start_new_session=True,
                close_fds=True,
            )
            _retain_supervisor(supervisor)
            if supervisor.stdin is None:
                raise OSError("supervisor stdin is unavailable")
            self._require_store().update_terminal_session(
                terminal_id,
                supervisor_pid=supervisor.pid,
            )
            supervisor.stdin.write(config_bytes + b"\n")
            supervisor.stdin.flush()
            supervisor.stdin.close()
        except OSError as exc:
            try:
                if "supervisor" in locals():
                    supervisor.kill()
            except OSError:
                pass
            store.update_terminal_session(terminal_id, status="failed")
            raise ToolExecutionError(
                f"terminal supervisor could not start ({exc.__class__.__name__})"
            ) from None

        deadline = time.monotonic() + 5.0
        last_error: ToolExecutionError | None = None
        while time.monotonic() < deadline:
            try:
                result = self._rpc(terminal_id, "status", timeout_seconds=0.5)
                self._update_state_from_result(terminal_id, result)
                return {
                    "terminal_id": terminal_id,
                    "pid": result.get("pid"),
                    "status": result.get("status", "running"),
                    "pty": use_pty,
                    "timeout_seconds": timeout_seconds,
                }
            except ToolExecutionError as exc:
                last_error = exc
                if supervisor.poll() is not None:
                    break
                time.sleep(0.05)
        store.update_terminal_session(terminal_id, status="failed")
        try:
            _terminate_process(supervisor, grace_seconds=0.1)
        except OSError:
            pass
        raise ToolExecutionError(
            "terminal supervisor did not become ready; inspect the session record before retrying"
        ) from last_error

    def status(
        self, terminal_id: str, *, owner_session_id: str | None = None
    ) -> dict[str, Any]:
        self._assert_owner(terminal_id, owner_session_id)
        result = self._rpc(terminal_id, "status")
        self._update_state_from_result(terminal_id, result)
        return result

    def write(
        self,
        terminal_id: str,
        data: str,
        *,
        owner_session_id: str | None = None,
        append_newline: bool = False,
    ) -> dict[str, Any]:
        self._assert_owner(terminal_id, owner_session_id)
        if not isinstance(data, str):
            raise ToolExecutionError("terminal input must be a string")
        encoded = data.encode("utf-8")
        if append_newline:
            encoded += b"\n"
        if not encoded or len(encoded) > _MAX_TERMINAL_INPUT_BYTES:
            raise ToolExecutionError(
                "terminal input must contain 1 to 65536 UTF-8 bytes"
            )
        if b"\0" in encoded:
            raise ToolExecutionError("terminal input may not contain a null byte")
        result = self._rpc(
            terminal_id,
            "write",
            payload={"data": data, "append_newline": append_newline},
        )
        self._update_state_from_result(terminal_id, result)
        return result

    def read(
        self,
        terminal_id: str,
        *,
        owner_session_id: str | None = None,
        stdout_offset: int = 0,
        stderr_offset: int = 0,
        max_bytes: int = 3000,
    ) -> dict[str, Any]:
        self._assert_owner(terminal_id, owner_session_id)
        for offset in (stdout_offset, stderr_offset):
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                raise ToolExecutionError(
                    "terminal output offsets must be non-negative integers"
                )
        if (
            not isinstance(max_bytes, int)
            or isinstance(max_bytes, bool)
            or not 1 <= max_bytes <= _MAX_TERMINAL_READ_BYTES
        ):
            raise ToolExecutionError(
                f"max_bytes must be between 1 and {_MAX_TERMINAL_READ_BYTES}"
            )
        result = self._rpc(
            terminal_id,
            "read",
            payload={
                "stdout_offset": stdout_offset,
                "stderr_offset": stderr_offset,
                "max_bytes": max_bytes,
            },
        )
        self._update_state_from_result(terminal_id, result)
        return result

    def resize(
        self,
        terminal_id: str,
        *,
        owner_session_id: str | None = None,
        rows: int,
        columns: int,
    ) -> dict[str, Any]:
        self._assert_owner(terminal_id, owner_session_id)
        if not isinstance(rows, int) or isinstance(rows, bool) or not 1 <= rows <= 200:
            raise ToolExecutionError("terminal rows must be between 1 and 200")
        if (
            not isinstance(columns, int)
            or isinstance(columns, bool)
            or not 20 <= columns <= 500
        ):
            raise ToolExecutionError("terminal columns must be between 20 and 500")
        result = self._rpc(
            terminal_id, "resize", payload={"rows": rows, "columns": columns}
        )
        self._update_state_from_result(terminal_id, result)
        return result

    def stop(
        self,
        terminal_id: str,
        *,
        owner_session_id: str | None = None,
        grace_seconds: float = 1.0,
    ) -> dict[str, Any]:
        self._assert_owner(terminal_id, owner_session_id)
        if (
            not isinstance(grace_seconds, (int, float))
            or isinstance(grace_seconds, bool)
            or not 0.1 <= grace_seconds <= 10
        ):
            raise ToolExecutionError(
                "terminal stop grace must be between 0.1 and 10 seconds"
            )
        result = self._rpc(
            terminal_id,
            "stop",
            payload={"grace_seconds": float(grace_seconds)},
            timeout_seconds=grace_seconds + 3,
        )
        self._update_state_from_result(terminal_id, result)
        return result

    def list_sessions(
        self,
        *,
        owner_session_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if self.store is None:
            return []
        records = self.store.list_terminal_sessions(
            agent_session_id=owner_session_id, status=status, limit=limit
        )
        for record in records:
            if record.get("status") not in {"running", "starting"}:
                continue
            try:
                result = self._rpc(record["terminal_id"], "status", timeout_seconds=0.5)
            except ToolExecutionError:
                self.store.update_terminal_session(record["terminal_id"], status="lost")
                record["status"] = "lost"
            else:
                self._update_state_from_result(record["terminal_id"], result)
                record.update(
                    status=result.get("status", record["status"]),
                    pid=result.get("pid"),
                    exit_code=result.get("exit_code"),
                    timed_out=bool(result.get("timed_out", False)),
                )
        return records

    def session_info(
        self, terminal_id: str, *, owner_session_id: str | None = None
    ) -> dict[str, Any]:
        record = self._assert_owner(terminal_id, owner_session_id)
        try:
            status = self.status(terminal_id, owner_session_id=owner_session_id)
        except ToolExecutionError:
            self._require_store().update_terminal_session(terminal_id, status="lost")
            record["status"] = "lost"
            return record
        record.update(
            status=status.get("status"),
            pid=status.get("pid"),
            exit_code=status.get("exit_code"),
        )
        return record
