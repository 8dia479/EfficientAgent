"""Workspace-confined tools with explicit mutation approval and batch execution."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import signal
import subprocess
import tempfile
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from .context import ContextManager
from .errors import PermissionDenied, ToolExecutionError
from .models import ToolCall, ToolDefinition
from .permissions import PermissionManager


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class _RegisteredTool:
    definition: ToolDefinition
    handler: Callable[[Mapping[str, Any]], str]


class ToolEngine:
    """Built-in filesystem/process tools; all paths are resolved inside `workspace_root`."""

    _IGNORED_DIRS: ClassVar[frozenset[str]] = frozenset(
        {
            ".git",
            ".venv",
            "venv",
            "node_modules",
            "__pycache__",
            ".efficientagent",
            ".nexuscode",
            "dist",
            "build",
            ".pytest_cache",
        }
    )
    _PRIVATE_DIRS: ClassVar[frozenset[str]] = frozenset(
        {".ssh", ".aws", ".gnupg", ".kube"}
    )
    _SENSITIVE_NAMES: ClassVar[frozenset[str]] = frozenset(
        {
            ".env",
            ".npmrc",
            ".pypirc",
            ".netrc",
            ".git-credentials",
            "credentials",
            "credentials.json",
            "secrets",
            "id_rsa",
            "id_ed25519",
        }
    )

    def __init__(
        self,
        workspace_root: Path,
        *,
        approval_callback: Callable[[str, Mapping[str, Any]], bool] | None = None,
        max_file_bytes: int = 1_000_000,
        max_tool_result_chars: int = 16000,
        tool_workers: int = 4,
        command_timeout_seconds: int = 60,
        max_command_output_bytes: int = 1_000_000,
    ) -> None:
        self.root = Path(workspace_root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("workspace_root must be a directory")
        self.permissions = PermissionManager(approval_callback)
        self.max_file_bytes = max_file_bytes
        self.context = ContextManager(max_tool_result_chars=max_tool_result_chars)
        self.tool_workers = max(1, tool_workers)
        self.command_timeout_seconds = max(1, command_timeout_seconds)
        self.max_command_output_bytes = max(1024, max_command_output_bytes)
        self._tools: dict[str, _RegisteredTool] = {}
        self._register_builtins()

    def _register(
        self, definition: ToolDefinition, handler: Callable[[Mapping[str, Any]], str]
    ) -> None:
        if definition.name in self._tools:
            raise ValueError(f"Tool {definition.name!r} is already registered")
        self._tools[definition.name] = _RegisteredTool(definition, handler)

    def register_tool(
        self, definition: ToolDefinition, handler: Callable[[Mapping[str, Any]], str]
    ) -> None:
        """Extension point used by dynamically loaded tool adapters."""
        self._register(definition, handler)

    def unregister_tool(self, name: str) -> bool:
        """Remove a dynamically registered tool. Built-ins are protected."""
        if name in {
            "list_files",
            "read_file",
            "search_text",
            "write_file",
            "run_command",
        }:
            return False
        return self._tools.pop(name, None) is not None

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(tool.definition for tool in self._tools.values())

    def definition(self, name: str) -> ToolDefinition | None:
        tool = self._tools.get(name)
        return tool.definition if tool else None

    def _register_builtins(self) -> None:
        self._register(
            ToolDefinition(
                "list_files",
                "List project files (excluding private/build metadata directories).",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "max_entries": {"type": "integer"},
                    },
                    "additionalProperties": False,
                },
            ),
            self._list_files,
        )
        self._register(
            ToolDefinition(
                "read_file",
                "Read a UTF-8 text file within the project workspace.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "max_bytes": {"type": "integer"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            ),
            self._read_file,
        )
        self._register(
            ToolDefinition(
                "search_text",
                "Search text in project files; results are bounded.",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "path": {"type": "string"},
                        "max_results": {"type": "integer"},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            ),
            self._search_text,
        )
        self._register(
            ToolDefinition(
                "write_file",
                "Create or replace a project text file after user approval.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self._write_file,
        )
        self._register(
            ToolDefinition(
                "run_command",
                "Run an argv command in the workspace after user approval; shell syntax is not evaluated.",
                {
                    "type": "object",
                    "properties": {
                        "command": {"type": "array", "items": {"type": "string"}},
                        "timeout": {"type": "integer"},
                    },
                    "required": ["command"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self._run_command,
        )

    def _resolve(self, value: Any) -> Path:
        if not isinstance(value, str) or not value.strip():
            raise ToolExecutionError("path must be a non-empty string")
        raw = Path(value)
        candidate = raw.resolve() if raw.is_absolute() else (self.root / raw).resolve()
        try:
            relative = candidate.relative_to(self.root)
        except ValueError as exc:
            raise ToolExecutionError("path is outside the project workspace") from exc
        if relative.parts and (relative.parts[0] == ".git" or ".git" in relative.parts):
            raise ToolExecutionError("access to .git metadata is blocked")
        if relative.parts and relative.parts[0] in {".efficientagent", ".nexuscode"}:
            raise ToolExecutionError(
                "access to the agent's private state directory is blocked"
            )
        return candidate

    @classmethod
    def _skip_dir(cls, name: str) -> bool:
        return name in cls._IGNORED_DIRS or name in cls._PRIVATE_DIRS

    def _is_sensitive(self, path: Path) -> bool:
        relative = path.relative_to(self.root)
        if any(part.lower() in self._PRIVATE_DIRS for part in relative.parts):
            return True
        name = path.name.lower()
        if name == ".env.example":
            return False
        if name in self._SENSITIVE_NAMES or (
            name.startswith(".env.") and name != ".env.example"
        ):
            return True
        return name.startswith("secrets.") or path.suffix.lower() in {
            ".pem",
            ".p12",
            ".pfx",
            ".key",
            ".secret",
            ".secrets",
        }

    def _list_files(self, args: Mapping[str, Any]) -> str:
        base = self._resolve(args.get("path", "."))
        if not base.exists() or not base.is_dir():
            raise ToolExecutionError("directory not found")
        limit = max(1, min(int(args.get("max_entries", 300)), 1000))
        entries: list[str] = []
        for current, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not self._skip_dir(d))
            current_path = Path(current)
            for filename in sorted(files):
                item = current_path / filename
                try:
                    resolved_item = self._resolve(str(item))
                    if self._is_sensitive(resolved_item):
                        continue
                    rel = item.relative_to(self.root).as_posix()
                except (ToolExecutionError, ValueError):
                    continue
                entries.append(rel)
                if len(entries) >= limit:
                    return "\n".join(entries) + "\n… [file list limit reached]"
        return "\n".join(entries) if entries else "(no files found)"

    def _read_file(self, args: Mapping[str, Any]) -> str:
        path = self._resolve(args.get("path"))
        if self._is_sensitive(path):
            raise ToolExecutionError("reading secret-like files is blocked")
        if not path.is_file():
            raise ToolExecutionError("file not found")
        requested = int(args.get("max_bytes", self.max_file_bytes))
        limit = max(1, min(requested, self.max_file_bytes))
        try:
            with path.open("rb") as stream:
                data = stream.read(limit + 1)
        except OSError as exc:
            raise ToolExecutionError(
                f"cannot read file ({exc.__class__.__name__})"
            ) from exc
        truncated = len(data) > limit
        text = data[:limit].decode("utf-8", errors="replace")
        if truncated:
            text += f"\n… [file truncated at {limit} bytes]"
        return text

    def _search_text(self, args: Mapping[str, Any]) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query:
            raise ToolExecutionError("query must be a non-empty string")
        base = self._resolve(args.get("path", "."))
        if not base.exists():
            raise ToolExecutionError("search path not found")
        limit = max(1, min(int(args.get("max_results", 100)), 500))
        matches: list[str] = []
        candidates = [base] if base.is_file() else []
        if base.is_dir():
            for current, dirs, files in os.walk(base, followlinks=False):
                dirs[:] = [d for d in dirs if not self._skip_dir(d)]
                candidates.extend(Path(current) / name for name in files)
        for path in candidates:
            if len(matches) >= limit:
                break
            try:
                resolved = self._resolve(str(path))
                if (
                    self._is_sensitive(resolved)
                    or resolved.stat().st_size > self.max_file_bytes
                ):
                    continue
                text = resolved.read_text(encoding="utf-8")
            except (OSError, UnicodeError, ToolExecutionError):
                continue
            rel = path.relative_to(self.root).as_posix()
            for line_no, line in enumerate(text.splitlines(), 1):
                if query.casefold() in line.casefold():
                    matches.append(f"{rel}:{line_no}: {line[:500]}")
                    if len(matches) >= limit:
                        break
        return "\n".join(matches) if matches else "(no matches)"

    def _write_file(self, args: Mapping[str, Any]) -> str:
        path = self._resolve(args.get("path"))
        content = args.get("content")
        if not isinstance(content, str):
            raise ToolExecutionError("content must be a string")
        if len(content.encode("utf-8")) > self.max_file_bytes:
            raise ToolExecutionError(f"content exceeds {self.max_file_bytes} bytes")
        self.permissions.require_approval(
            "write_file",
            {
                "path": str(path.relative_to(self.root)),
                "bytes": len(content.encode("utf-8")),
            },
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=path.parent, delete=False
            ) as stream:
                tmp_path = stream.name
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_path, path)
        except OSError as exc:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise ToolExecutionError(
                f"cannot write file ({exc.__class__.__name__})"
            ) from exc
        return f"Wrote {len(content.encode('utf-8'))} bytes to {path.relative_to(self.root).as_posix()}"

    def _run_command(self, args: Mapping[str, Any]) -> str:
        command = args.get("command")
        if isinstance(command, str):
            # No shell is invoked, but accepting a string invites ambiguous parsing.
            command = shlex.split(command)
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) for part in command)
        ):
            raise ToolExecutionError("command must be a non-empty array of strings")
        timeout = max(
            1,
            min(
                int(args.get("timeout", self.command_timeout_seconds)),
                self.command_timeout_seconds,
            ),
        )
        self.permissions.require_approval(
            "run_command",
            {"command": command, "cwd": str(self.root), "timeout": timeout},
        )
        env = os.environ.copy()
        for name in tuple(env):
            upper = name.upper()
            if (
                upper.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_PASS"))
                or "CREDENTIAL" in upper
            ):
                env.pop(name, None)
        try:
            process = subprocess.Popen(
                command,
                cwd=self.root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                shell=False,
                bufsize=0,
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            raise ToolExecutionError(
                f"cannot start command ({exc.__class__.__name__})"
            ) from exc

        captured = bytearray()
        observed_bytes = 0

        def drain_output() -> None:
            nonlocal observed_bytes
            assert process.stdout is not None
            try:
                while True:
                    chunk = process.stdout.read(65536)
                    if not chunk:
                        break
                    observed_bytes += len(chunk)
                    remaining = self.max_command_output_bytes - len(captured)
                    if remaining > 0:
                        captured.extend(chunk[:remaining])
            except (OSError, ValueError):
                pass

        reader = threading.Thread(
            target=drain_output, name="efficientagent-command-output", daemon=True
        )
        reader.start()
        timed_out = False
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGTERM)
                else:
                    process.terminate()
            except (ProcessLookupError, OSError):
                pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                except (ProcessLookupError, OSError):
                    pass
                process.wait()
        finally:
            reader.join(timeout=3)
            if reader.is_alive() and os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
                reader.join(timeout=1)
            if process.stdout is not None:
                process.stdout.close()

        output = bytes(captured).decode("utf-8", errors="replace")
        if observed_bytes > len(captured):
            output += f"\n… [command output truncated after {len(captured)} of at least {observed_bytes} bytes]"
        if not output:
            output = "(no output)"
        if timed_out:
            return f"Command timed out after {timeout}s.\n{output}"
        return f"exit_code={process.returncode}\n{output}"

    @staticmethod
    def _fingerprint(call: ToolCall) -> str:
        payload = json.dumps(
            {"name": call.name, "arguments": dict(call.arguments)},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def execute_one(self, call: ToolCall) -> ToolResult:
        registered = self._tools.get(call.name)
        if registered is None:
            return ToolResult(call.id, call.name, f"Unknown tool: {call.name}", True)
        try:
            output = registered.handler(call.arguments)
            filtered = self.context.truncate_tool_result(str(output))
            return ToolResult(call.id, call.name, filtered, False)
        except (ToolExecutionError, PermissionDenied, ValueError, TypeError) as exc:
            return ToolResult(call.id, call.name, str(exc), True)
        except Exception as exc:  # noqa: BLE001 - isolate extension failures as tool results
            return ToolResult(
                call.id, call.name, f"Tool failed ({exc.__class__.__name__})", True
            )

    def execute_batch(
        self, calls: tuple[ToolCall, ...] | list[ToolCall]
    ) -> tuple[ToolResult, ...]:
        """Execute exact duplicates once; run all-read-only batches concurrently."""
        if not calls:
            return ()
        unique: list[ToolCall] = []
        first_for_fingerprint: dict[str, ToolCall] = {}
        for call in calls:
            key = self._fingerprint(call)
            if key not in first_for_fingerprint:
                first_for_fingerprint[key] = call
                unique.append(call)

        all_read_only = all(
            self._tools.get(call.name) is not None
            and self._tools[call.name].definition.read_only
            for call in unique
        )
        results: dict[str, ToolResult] = {}
        if all_read_only and len(unique) > 1:
            with ThreadPoolExecutor(
                max_workers=min(self.tool_workers, len(unique))
            ) as pool:
                futures = {pool.submit(self.execute_one, call): call for call in unique}
                for future in as_completed(futures):
                    call = futures[future]
                    results[call.id] = future.result()
        else:
            for call in unique:
                results[call.id] = self.execute_one(call)

        ordered: list[ToolResult] = []
        for call in calls:
            first = first_for_fingerprint[self._fingerprint(call)]
            result = results[first.id]
            if call.id == first.id:
                ordered.append(result)
            else:
                ordered.append(
                    ToolResult(
                        call.id,
                        call.name,
                        f"Duplicate of tool call {first.id}; reuse its result above.",
                    )
                )
        return tuple(ordered)
