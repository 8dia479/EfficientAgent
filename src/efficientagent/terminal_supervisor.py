"""Private subprocess supervisor used by ManagedTerminalManager (stdlib only)."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import pty
import re
import select
import signal
import socketserver
import struct
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path
from typing import Any

_SESSION_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_MAX_LINE_BYTES = 128_000
_MAX_INPUT_BYTES = 65_536
_MAX_READ_BYTES = 6000


class _RingBuffer:
    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.data = bytearray()
        self.base_offset = 0
        self.total_bytes = 0
        self.lock = threading.Lock()

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self.lock:
            self.data.extend(chunk)
            self.total_bytes += len(chunk)
            overflow = len(self.data) - self.max_bytes
            if overflow > 0:
                del self.data[:overflow]
                self.base_offset += overflow

    def read(self, offset: int, limit: int) -> dict[str, Any]:
        with self.lock:
            first = max(offset, self.base_offset)
            start = min(len(self.data), max(0, first - self.base_offset))
            chunk = bytes(self.data[start : start + limit])
            next_offset = first + len(chunk)
            return {
                "data": chunk,
                "next_offset": next_offset,
                "first_offset": self.base_offset,
                "total_bytes": self.total_bytes,
                "dropped_bytes": max(0, self.base_offset - offset),
                "more": next_offset < self.total_bytes,
            }


class _ThreadedUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


class _TerminalSupervisor:
    def __init__(self, socket_path: Path, config: dict[str, Any]) -> None:
        self.socket_path = socket_path
        self.terminal_id = config["terminal_id"]
        self.command = tuple(config["command"])
        self.cwd = Path(config["cwd"]).resolve(strict=True)
        self.environment = dict(config["environment"])
        self.use_pty = config["use_pty"]
        self.timeout_seconds = config["timeout_seconds"]
        self.rows = config["rows"]
        self.columns = config["columns"]
        self.output_limit = config["max_output_bytes"]
        stdout_limit = (
            self.output_limit if self.use_pty else max(1, self.output_limit // 2)
        )
        stderr_limit = 0 if self.use_pty else self.output_limit - stdout_limit
        self.started_at = time.time()
        self.started_monotonic = time.monotonic()
        self.last_activity = time.monotonic()
        self.stdout = _RingBuffer(stdout_limit)
        self.stderr = _RingBuffer(stderr_limit)
        self.process: subprocess.Popen[bytes] | None = None
        self.master_fd: int | None = None
        self._stop_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._stopped_by_user = False
        self._timed_out = False
        self._exit_code: int | None = None
        self._state_lock = threading.RLock()
        self._server: _ThreadedUnixServer | None = None
        self._timer: threading.Timer | None = None
        self._reader_threads: list[threading.Thread] = []

    def _spawn(self) -> None:
        if self.use_pty:
            master_fd, slave_fd = pty.openpty()
            try:
                fcntl.ioctl(
                    slave_fd,
                    termios.TIOCSWINSZ,
                    struct.pack("HHHH", self.rows, self.columns, 0, 0),
                )
                self.process = subprocess.Popen(
                    self.command,
                    cwd=self.cwd,
                    env=self.environment,
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    shell=False,
                    close_fds=True,
                    start_new_session=True,
                )
            except BaseException:
                os.close(master_fd)
                raise
            finally:
                os.close(slave_fd)
            self.master_fd = master_fd
            os.set_blocking(master_fd, False)
            reader = threading.Thread(
                target=self._read_pty,
                name=f"efficientagent-pty-{self.terminal_id[:8]}",
                daemon=True,
            )
            self._reader_threads.append(reader)
            reader.start()
        else:
            self.process = subprocess.Popen(
                self.command,
                cwd=self.cwd,
                env=self.environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                bufsize=0,
                close_fds=True,
                start_new_session=True,
            )
            if self.process.stdin is not None:
                os.set_blocking(self.process.stdin.fileno(), False)
            for name, stream, output in (
                ("stdout", self.process.stdout, self.stdout),
                ("stderr", self.process.stderr, self.stderr),
            ):
                if stream is None:
                    continue
                reader = threading.Thread(
                    target=self._read_pipe,
                    args=(stream, output),
                    name=f"efficientagent-terminal-{name}-{self.terminal_id[:8]}",
                    daemon=True,
                )
                self._reader_threads.append(reader)
                reader.start()

        monitor = threading.Thread(
            target=self._monitor,
            name=f"efficientagent-terminal-monitor-{self.terminal_id[:8]}",
            daemon=True,
        )
        monitor.start()
        self._timer = threading.Timer(self.timeout_seconds, self._on_timeout)
        self._timer.daemon = True
        self._timer.start()

    def _read_pipe(self, stream: Any, output: _RingBuffer) -> None:
        try:
            while True:
                chunk = stream.read(16_384)
                if not chunk:
                    return
                output.append(chunk)
        except (OSError, ValueError):
            return

    def _read_pty(self) -> None:
        if self.master_fd is None:
            return
        fd = self.master_fd
        while not self._stop_event.is_set():
            try:
                readable, _, _ = select.select([fd], [], [], 0.2)
                if not readable:
                    if self.process is not None and self.process.poll() is not None:
                        return
                    continue
                chunk = os.read(fd, 16_384)
                if not chunk:
                    return
                self.stdout.append(chunk)
            except OSError as exc:
                if exc.errno in {errno.EIO, errno.EBADF}:
                    return
                if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
                    continue
                return

    def _kill_remaining_group(self, grace_seconds: float = 0.1) -> None:
        if self.process is None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            return
        if grace_seconds:
            time.sleep(grace_seconds)
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass

    def _monitor(self) -> None:
        if self.process is None:
            return
        code = self.process.wait()
        self._kill_remaining_group()
        with self._state_lock:
            self._exit_code = code
        self._stop_event.set()

    def _on_timeout(self) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        with self._state_lock:
            self._timed_out = True
        self._terminate(0.5, by_user=False)

    def _terminate(self, grace_seconds: float, *, by_user: bool) -> None:
        process = self.process
        if process is None:
            return
        with self._state_lock:
            if by_user:
                self._stopped_by_user = True
        if process.poll() is not None:
            self._stop_event.set()
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            pass
        try:
            process.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        self._stop_event.set()

    def _status(self) -> dict[str, Any]:
        process = self.process
        running = process is not None and process.poll() is None
        with self._state_lock:
            if running:
                status = "running"
            elif self._timed_out:
                status = "timed_out"
            elif self._stopped_by_user:
                status = "stopped"
            else:
                status = "exited"
            code = (
                self._exit_code
                if self._exit_code is not None
                else (process.poll() if process else None)
            )
            return {
                "status": status,
                "pid": process.pid if process is not None else None,
                "exit_code": code,
                "timed_out": self._timed_out,
                "pty": self.use_pty,
                "started_at": self.started_at,
                "elapsed_seconds": max(0.0, time.time() - self.started_at),
            }

    def _write(self, data: str, append_newline: bool) -> dict[str, Any]:
        if self.process is None or self.process.poll() is not None:
            raise ValueError("terminal process is not running")
        raw = data.encode("utf-8") + (b"\n" if append_newline else b"")
        if not raw or len(raw) > _MAX_INPUT_BYTES or b"\0" in raw:
            raise ValueError(
                "terminal input must contain 1 to 65536 bytes and no nulls"
            )
        fd = (
            self.master_fd
            if self.use_pty
            else (
                self.process.stdin.fileno() if self.process.stdin is not None else None
            )
        )
        if fd is None:
            raise ValueError("terminal input stream is closed")
        view = memoryview(raw)
        deadline = time.monotonic() + 2.0
        written = 0
        while written < len(view):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("terminal input timed out")
            _, writable, _ = select.select([], [fd], [], remaining)
            if not writable:
                continue
            try:
                count = os.write(fd, view[written:])
            except BlockingIOError:
                continue
            if count <= 0:
                raise BrokenPipeError("terminal input stream is closed")
            written += count
        self.last_activity = time.monotonic()
        return self._status()

    @staticmethod
    def _encode_output(result: dict[str, Any]) -> dict[str, Any]:
        for key in ("stdout", "stderr"):
            item = result[key]
            item["text"] = item.pop("data").decode("utf-8", errors="replace")
        return result

    def _read(self, payload: dict[str, Any]) -> dict[str, Any]:
        stdout_offset = payload.get("stdout_offset", 0)
        stderr_offset = payload.get("stderr_offset", 0)
        max_bytes = payload.get("max_bytes", 3000)
        if any(
            not isinstance(value, int) or isinstance(value, bool) or value < 0
            for value in (stdout_offset, stderr_offset)
        ):
            raise ValueError("terminal output offsets must be non-negative integers")
        if (
            not isinstance(max_bytes, int)
            or isinstance(max_bytes, bool)
            or not 1 <= max_bytes <= _MAX_READ_BYTES
        ):
            raise ValueError("terminal read size is out of range")
        stdout = self.stdout.read(stdout_offset, max_bytes)
        stderr = {
            "data": b"",
            "next_offset": stderr_offset,
            "first_offset": 0,
            "total_bytes": 0,
            "dropped_bytes": 0,
            "more": False,
        }
        if not self.use_pty:
            stderr = self.stderr.read(stderr_offset, max_bytes)
        result = {
            **self._status(),
            "stdout": stdout,
            "stderr": stderr,
            "streams_merged": self.use_pty,
            "pty": self.use_pty,
        }
        self.last_activity = time.monotonic()
        return self._encode_output(result)

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        operation = request.get("operation")
        if request.get("terminal_id") != self.terminal_id:
            raise ValueError("terminal session authentication failed")
        self.last_activity = time.monotonic()
        if operation == "status":
            return self._status()
        if operation == "read":
            return self._read(request)
        if operation == "write":
            data = request.get("data")
            append_newline = request.get("append_newline", False)
            if not isinstance(data, str) or not isinstance(append_newline, bool):
                raise ValueError("terminal write request is malformed")
            return self._write(data, append_newline)
        if operation == "resize":
            rows, columns = request.get("rows"), request.get("columns")
            if not self.use_pty or self.master_fd is None:
                raise ValueError("terminal resize requires a PTY session")
            if (
                not isinstance(rows, int)
                or isinstance(rows, bool)
                or not 1 <= rows <= 200
                or not isinstance(columns, int)
                or isinstance(columns, bool)
                or not 20 <= columns <= 500
            ):
                raise ValueError("terminal dimensions are out of range")
            fcntl.ioctl(
                self.master_fd,
                termios.TIOCSWINSZ,
                struct.pack("HHHH", rows, columns, 0, 0),
            )
            self.rows, self.columns = rows, columns
            return {**self._status(), "rows": rows, "columns": columns}
        if operation == "stop":
            grace = request.get("grace_seconds", 1.0)
            if (
                not isinstance(grace, (int, float))
                or isinstance(grace, bool)
                or not 0.1 <= grace <= 10
            ):
                raise ValueError("terminal stop grace is out of range")
            self._terminate(float(grace), by_user=True)
            self._shutdown_event.set()
            return self._status()
        raise ValueError("terminal operation is unsupported")

    def _handle_supervisor_signal(self, _signum: int, _frame: Any) -> None:
        self._shutdown_event.set()
        self._stop_event.set()
        if self.process is not None and self.process.poll() is None:
            self._terminate(0.1, by_user=False)

    def run(self) -> None:
        if not _SESSION_ID_RE.fullmatch(self.terminal_id):
            raise ValueError("terminal id is invalid")
        parent = self.socket_path.parent
        if parent.is_symlink() or not parent.is_dir():
            raise ValueError("terminal socket directory is unsafe")
        if self.socket_path.exists() or self.socket_path.is_symlink():
            raise ValueError("terminal socket path already exists")
        server: _ThreadedUnixServer | None = None
        previous_term = signal.signal(signal.SIGTERM, self._handle_supervisor_signal)
        previous_int = signal.signal(signal.SIGINT, self._handle_supervisor_signal)
        try:
            self._spawn()
            server = _ThreadedUnixServer(str(self.socket_path), _TerminalRequestHandler)
            server.terminal_state = self  # type: ignore[attr-defined]
            server.timeout = 1.0
            os.chmod(self.socket_path, 0o600)
            self._server = server
            idle_after_exit = 300.0
            while not self._shutdown_event.is_set():
                server.handle_request()
                if (
                    self.process is not None
                    and self.process.poll() is not None
                    and time.monotonic() - self.last_activity >= idle_after_exit
                ):
                    break
        finally:
            if self._timer is not None:
                self._timer.cancel()
            if self.process is not None and self.process.poll() is None:
                self._terminate(0.1, by_user=False)
            if self.master_fd is not None:
                try:
                    os.close(self.master_fd)
                except OSError:
                    pass
            for stream in (
                (self.process.stdin, self.process.stdout, self.process.stderr)
                if self.process is not None
                else ()
            ):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if server is not None:
                server.server_close()
            try:
                self.socket_path.unlink()
            except FileNotFoundError:
                pass
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)


class _TerminalRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw = self.rfile.readline(_MAX_LINE_BYTES + 1)
        if len(raw) > _MAX_LINE_BYTES or not raw.endswith(b"\n"):
            self._reply(
                {"ok": False, "error": "terminal request is malformed or too large"}
            )
            return
        try:
            request = json.loads(raw.decode("utf-8"))
            if not isinstance(request, dict):
                raise TypeError("request must be an object")
            result = self.server.terminal_state.handle(request)  # type: ignore[attr-defined]
            response = {"ok": True, "result": result}
        except (ValueError, TypeError, TimeoutError, BrokenPipeError, OSError) as exc:
            response = {"ok": False, "error": str(exc)[:300]}
        except Exception as exc:  # noqa: BLE001 - contain supervisor protocol failures
            response = {
                "ok": False,
                "error": f"terminal operation failed ({exc.__class__.__name__})",
            }
        self._reply(response)

    def _reply(self, response: dict[str, Any]) -> None:
        try:
            raw = json.dumps(
                response, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            if len(raw) > _MAX_LINE_BYTES:
                raw = b'{"ok":false,"error":"terminal response is too large"}'
            self.wfile.write(raw + b"\n")
            self.wfile.flush()
        except OSError:
            pass


def _read_config() -> dict[str, Any]:
    raw = sys.stdin.buffer.readline(1_000_001)
    if len(raw) > 1_000_000 or not raw.endswith(b"\n"):
        raise ValueError("supervisor configuration is malformed")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("supervisor configuration is malformed")
    command = payload.get("command")
    if (
        not isinstance(command, list)
        or not command
        or len(command) > 64
        or not all(
            isinstance(item, str) and item and "\0" not in item and len(item) <= 4096
            for item in command
        )
    ):
        raise ValueError("supervisor command is invalid")
    environment = payload.get("environment")
    if (
        not isinstance(environment, dict)
        or len(environment) > 2048
        or not all(
            isinstance(key, str)
            and isinstance(value, str)
            and "\0" not in key
            and "\0" not in value
            for key, value in environment.items()
        )
    ):
        raise ValueError("supervisor environment is invalid")
    if payload.get("use_pty") not in {True, False}:
        raise ValueError("supervisor PTY option is invalid")
    if (
        not isinstance(payload.get("timeout_seconds"), int)
        or not 1 <= payload["timeout_seconds"] <= 3600
    ):
        raise ValueError("supervisor timeout is invalid")
    if not isinstance(payload.get("rows"), int) or not 1 <= payload["rows"] <= 200:
        raise ValueError("supervisor rows are invalid")
    if (
        not isinstance(payload.get("columns"), int)
        or not 20 <= payload["columns"] <= 500
    ):
        raise ValueError("supervisor columns are invalid")
    if (
        not isinstance(payload.get("max_output_bytes"), int)
        or not 1024 <= payload["max_output_bytes"] <= 10_000_000
    ):
        raise ValueError("supervisor output limit is invalid")
    if not isinstance(payload.get("cwd"), str) or not Path(payload["cwd"]).is_dir():
        raise ValueError("supervisor working directory is invalid")
    if not isinstance(payload.get("terminal_id"), str) or not _SESSION_ID_RE.fullmatch(
        payload["terminal_id"]
    ):
        raise ValueError("supervisor terminal id is invalid")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--terminal-id", required=True)
    args = parser.parse_args()
    try:
        socket_path = Path(args.socket)
        config = _read_config()
        if config["terminal_id"] != args.terminal_id:
            return 2
        _TerminalSupervisor(socket_path, config).run()
    except Exception:  # noqa: BLE001 - detached supervisor must fail closed
        try:
            if args.socket:
                Path(args.socket).unlink(missing_ok=True)
        except OSError:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
