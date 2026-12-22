"""SQLite-backed sessions and conservative tool-execution checkpoints."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .models import Message, ToolCall


def _message_to_dict(message: Message) -> dict[str, Any]:
    return {
        "role": message.role,
        "content": message.content,
        "name": message.name,
        "tool_call_id": message.tool_call_id,
        "tool_calls": [
            {"id": call.id, "name": call.name, "arguments": dict(call.arguments)}
            for call in message.tool_calls
        ],
    }


def _dict_to_message(value: dict[str, Any]) -> Message:
    return Message(
        role=value["role"],
        content=value.get("content"),
        name=value.get("name"),
        tool_call_id=value.get("tool_call_id"),
        tool_calls=tuple(
            ToolCall(
                id=item["id"], name=item["name"], arguments=item.get("arguments", {})
            )
            for item in value.get("tool_calls", [])
        ),
    )


class SessionStore:
    """A single-process SQLite store; database contains conversation/tool output."""

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        db_path = None if self.path == ":memory:" else Path(self.path)
        if db_path is not None:
            # Create new state directories privately without changing permissions on
            # an arbitrary pre-existing parent (for example, /tmp).
            db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if db_path.is_symlink():
                raise ValueError("refusing to use a symlink as the session database")
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.path, check_same_thread=False, timeout=10
        )
        if db_path is not None:
            try:
                os.chmod(db_path, 0o600)
            except OSError:
                pass
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA synchronous = FULL")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                project_root TEXT NOT NULL,
                task TEXT NOT NULL,
                model TEXT NOT NULL,
                status TEXT NOT NULL,
                call_count INTEGER NOT NULL DEFAULT 0,
                usage_json TEXT NOT NULL DEFAULT '{}',
                messages_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tool_runs (
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                call_id TEXT NOT NULL,
                name TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                status TEXT NOT NULL,
                result_json TEXT,
                read_only INTEGER NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (session_id, call_id)
            );
            CREATE TABLE IF NOT EXISTS model_requests (
                request_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                sequence INTEGER NOT NULL,
                request_sha256 TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN (
                    'pending', 'submitted', 'completed', 'failed',
                    'interrupted', 'needs_review'
                )),
                base_message_count INTEGER NOT NULL,
                call_count_submitted INTEGER,
                call_count_after INTEGER,
                usage_json TEXT,
                response_json TEXT,
                error_type TEXT,
                error_message TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(session_id, sequence)
            );
            CREATE INDEX IF NOT EXISTS idx_model_requests_session_sequence
                ON model_requests(session_id, sequence DESC);
            CREATE INDEX IF NOT EXISTS idx_model_requests_session_status
                ON model_requests(session_id, status, sequence DESC);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                event_type TEXT NOT NULL,
                detail_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_session_id
                ON events(session_id, id);
            CREATE TABLE IF NOT EXISTS runtime_tasks (
                task_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                started_at REAL,
                finished_at REAL,
                error_type TEXT,
                model_calls INTEGER NOT NULL DEFAULT 0,
                usage_json TEXT NOT NULL DEFAULT '{}',
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_runtime_tasks_session_created
                ON runtime_tasks(session_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS interactions (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                tool_call_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                request_json TEXT NOT NULL,
                response_json TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(session_id, tool_call_id)
            );
            CREATE INDEX IF NOT EXISTS idx_interactions_session_status
                ON interactions(session_id, status, updated_at);
            CREATE TABLE IF NOT EXISTS managed_terminals (
                terminal_id TEXT PRIMARY KEY,
                agent_session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                tool_call_id TEXT NOT NULL,
                pid INTEGER,
                supervisor_pid INTEGER,
                socket_path TEXT NOT NULL,
                cwd TEXT NOT NULL,
                command_name TEXT NOT NULL,
                command_sha256 TEXT NOT NULL,
                use_pty INTEGER NOT NULL,
                status TEXT NOT NULL,
                exit_code INTEGER,
                timed_out INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_terminals_session_status
                ON managed_terminals(agent_session_id, status, updated_at);
            """
        )

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def save_checkpoint(
        self,
        *,
        session_id: str,
        project_root: Path,
        task: str,
        model: str,
        status: str,
        call_count: int,
        usage: dict[str, int],
        messages: tuple[Message, ...] | list[Message],
    ) -> None:
        now = time.time()
        messages_json = json.dumps(
            [_message_to_dict(item) for item in messages], ensure_ascii=False
        )
        usage_json = json.dumps(usage, sort_keys=True)
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO sessions
                   (id, project_root, task, model, status, call_count, usage_json, messages_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     project_root=excluded.project_root, task=excluded.task, model=excluded.model,
                     status=excluded.status, call_count=excluded.call_count, usage_json=excluded.usage_json,
                     messages_json=excluded.messages_json, updated_at=excluded.updated_at""",
                (
                    session_id,
                    str(project_root.resolve()),
                    task,
                    model,
                    status,
                    call_count,
                    usage_json,
                    messages_json,
                    now,
                    now,
                ),
            )

    def load_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "project_root": row["project_root"],
            "task": row["task"],
            "model": row["model"],
            "status": row["status"],
            "call_count": row["call_count"],
            "usage": json.loads(row["usage_json"]),
            "messages": [
                _dict_to_message(item) for item in json.loads(row["messages_json"])
            ],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, project_root, task, model, status, call_count, created_at, updated_at "
                "FROM sessions ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _task_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "session_id": row["session_id"],
            "status": row["status"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "error_type": row["error_type"],
            "model_calls": row["model_calls"],
            "usage": json.loads(row["usage_json"]),
            "updated_at": row["updated_at"],
        }

    def save_task_record(
        self,
        *,
        task_id: str,
        session_id: str,
        status: str,
        created_at: float,
        started_at: float | None = None,
        finished_at: float | None = None,
        error_type: str | None = None,
        model_calls: int = 0,
        usage: dict[str, int] | None = None,
    ) -> None:
        if (
            not isinstance(task_id, str)
            or not task_id
            or len(task_id) > 128
            or not isinstance(session_id, str)
            or not session_id
            or len(session_id) > 128
        ):
            raise ValueError("invalid task or session id")
        if not isinstance(status, str) or not status or len(status) > 64:
            raise ValueError("invalid task status")
        if (
            not isinstance(model_calls, int)
            or isinstance(model_calls, bool)
            or model_calls < 0
        ):
            raise ValueError("model_calls must be a non-negative integer")
        for timestamp in (created_at, started_at, finished_at):
            if timestamp is not None and (
                isinstance(timestamp, bool)
                or not isinstance(timestamp, (int, float))
                or not math.isfinite(float(timestamp))
            ):
                raise ValueError("task timestamps must be finite numbers")
        if error_type is not None and (
            not isinstance(error_type, str) or len(error_type) > 128
        ):
            raise ValueError("error_type must be a bounded string")
        safe_usage = {} if usage is None else dict(usage)
        if any(
            not isinstance(key, str)
            or not isinstance(value, int)
            or isinstance(value, bool)
            or value < 0
            for key, value in safe_usage.items()
        ):
            raise ValueError("task usage values must be non-negative integers")
        usage_json = json.dumps(safe_usage, sort_keys=True, allow_nan=False)
        now = time.time()
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO runtime_tasks
                   (task_id, session_id, status, created_at, started_at, finished_at,
                    error_type, model_calls, usage_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(task_id) DO UPDATE SET
                     session_id=excluded.session_id, status=excluded.status,
                     started_at=excluded.started_at, finished_at=excluded.finished_at,
                     error_type=excluded.error_type, model_calls=excluded.model_calls,
                     usage_json=excluded.usage_json, updated_at=excluded.updated_at""",
                (
                    task_id,
                    session_id,
                    status,
                    float(created_at),
                    float(started_at) if started_at is not None else None,
                    float(finished_at) if finished_at is not None else None,
                    error_type,
                    model_calls,
                    usage_json,
                    now,
                ),
            )

    def load_task_record(self, task_id: str) -> dict[str, Any] | None:
        if not isinstance(task_id, str) or not task_id or len(task_id) > 128:
            return None
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM runtime_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        return self._task_from_row(row) if row is not None else None

    def list_task_records(
        self, *, session_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit), 500))
        with self._lock:
            if session_id is None:
                rows = self._connection.execute(
                    "SELECT * FROM runtime_tasks ORDER BY created_at DESC LIMIT ?",
                    (bounded_limit,),
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT * FROM runtime_tasks WHERE session_id=? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (session_id, bounded_limit),
                ).fetchall()
        return [self._task_from_row(row) for row in rows]

    def begin_tool_run(
        self,
        *,
        session_id: str,
        call: ToolCall,
        read_only: bool,
    ) -> dict[str, Any] | None:
        """Insert pending record; return existing state if this call was seen before."""
        args = json.dumps(dict(call.arguments), sort_keys=True, ensure_ascii=False)
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT * FROM tool_runs WHERE session_id = ? AND call_id = ?",
                (session_id, call.id),
            ).fetchone()
            if row:
                saved_arguments = json.loads(row["arguments_json"])
                if row["name"] != call.name or saved_arguments != dict(call.arguments):
                    raise ValueError(
                        "tool call ID was reused with different name or arguments"
                    )
                return {
                    "status": row["status"],
                    "name": row["name"],
                    "arguments": saved_arguments,
                    "result": json.loads(row["result_json"])
                    if row["result_json"]
                    else None,
                    "read_only": bool(row["read_only"]),
                }
            self._connection.execute(
                """INSERT INTO tool_runs
                   (session_id, call_id, name, arguments_json, status, read_only, updated_at)
                   VALUES (?, ?, ?, ?, 'pending', ?, ?)""",
                (session_id, call.id, call.name, args, int(read_only), time.time()),
            )
        return None

    def complete_tool_run(
        self, session_id: str, call_id: str, result: dict[str, Any]
    ) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE tool_runs SET status='completed', result_json=?, updated_at=? "
                "WHERE session_id=? AND call_id=?",
                (
                    json.dumps(result, ensure_ascii=False),
                    time.time(),
                    session_id,
                    call_id,
                ),
            )

    def mark_tool_interrupted(
        self, session_id: str, call_id: str, result: dict[str, Any]
    ) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE tool_runs SET status='interrupted', result_json=?, updated_at=? "
                "WHERE session_id=? AND call_id=?",
                (
                    json.dumps(result, ensure_ascii=False),
                    time.time(),
                    session_id,
                    call_id,
                ),
            )

    @staticmethod
    def _model_request_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "request_id": row["request_id"],
            "session_id": row["session_id"],
            "sequence": row["sequence"],
            "request_sha256": row["request_sha256"],
            "provider": row["provider"],
            "model": row["model"],
            "status": row["status"],
            "base_message_count": row["base_message_count"],
            "call_count_submitted": row["call_count_submitted"],
            "call_count_after": row["call_count_after"],
            "usage_after": json.loads(row["usage_json"])
            if row["usage_json"] is not None
            else None,
            "response": json.loads(row["response_json"])
            if row["response_json"] is not None
            else None,
            "error_type": row["error_type"],
            "error_message": row["error_message"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def begin_model_request(
        self,
        *,
        request_id: str,
        session_id: str,
        request_sha256: str,
        provider: str,
        model: str,
        base_message_count: int,
    ) -> dict[str, Any]:
        """Durably journal a prepared request before it can reach a provider."""
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            raise ValueError("model request id must be a bounded non-empty string")
        if (
            not isinstance(request_sha256, str)
            or len(request_sha256) != 64
            or any(char not in "0123456789abcdef" for char in request_sha256)
        ):
            raise ValueError("model request fingerprint must be a SHA-256 hex digest")
        if not isinstance(provider, str) or not provider or len(provider) > 128:
            raise ValueError("model provider name must be bounded")
        if not isinstance(model, str) or len(model) > 256:
            raise ValueError("model name must be bounded")
        if (
            not isinstance(base_message_count, int)
            or isinstance(base_message_count, bool)
            or not 0 <= base_message_count <= 1_000_000
        ):
            raise ValueError("base_message_count is outside the supported range")
        now = time.time()
        with self._lock, self._connection:
            existing = self._connection.execute(
                "SELECT * FROM model_requests WHERE request_id=?", (request_id,)
            ).fetchone()
            if existing is not None:
                row = self._model_request_from_row(existing)
                if (
                    row["session_id"] != session_id
                    or row["request_sha256"] != request_sha256
                    or row["base_message_count"] != base_message_count
                ):
                    raise ValueError(
                        "model request id was reused with different content"
                    )
                return row
            active = self._connection.execute(
                "SELECT request_id, status FROM model_requests "
                "WHERE session_id=? AND status IN ('pending','submitted','interrupted','needs_review') "
                "ORDER BY sequence DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            if active is not None:
                raise ValueError(
                    "session already has an unresolved model request "
                    f"({active['status']})"
                )
            sequence = self._connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 AS next_sequence "
                "FROM model_requests WHERE session_id=?",
                (session_id,),
            ).fetchone()["next_sequence"]
            self._connection.execute(
                """INSERT INTO model_requests
                   (request_id, session_id, sequence, request_sha256, provider, model,
                    status, base_message_count, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (
                    request_id,
                    session_id,
                    sequence,
                    request_sha256,
                    provider,
                    model,
                    base_message_count,
                    now,
                    now,
                ),
            )
            row = self._connection.execute(
                "SELECT * FROM model_requests WHERE request_id=?", (request_id,)
            ).fetchone()
        assert row is not None
        return self._model_request_from_row(row)

    def mark_model_request_submitted(self, request_id: str, *, call_count: int) -> None:
        if (
            not isinstance(call_count, int)
            or isinstance(call_count, bool)
            or call_count < 0
        ):
            raise ValueError("model call count must be a non-negative integer")
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT status, call_count_submitted FROM model_requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"model request not found: {request_id}")
            if row["status"] == "pending":
                self._connection.execute(
                    "UPDATE model_requests SET status='submitted', call_count_submitted=?, updated_at=? "
                    "WHERE request_id=?",
                    (call_count, now, request_id),
                )
            elif row["status"] == "submitted":
                self._connection.execute(
                    "UPDATE model_requests SET call_count_submitted=MAX(COALESCE(call_count_submitted, 0), ?), updated_at=? "
                    "WHERE request_id=?",
                    (call_count, now, request_id),
                )
            else:
                raise ValueError(
                    f"cannot submit a model request in state {row['status']}"
                )

    def complete_model_request(
        self,
        request_id: str,
        *,
        response: dict[str, Any],
        call_count_after: int,
        usage_after: dict[str, int],
    ) -> None:
        response_json = json.dumps(
            response, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        if len(response_json.encode("utf-8")) > 16_000_000:
            raise ValueError("model response exceeds the durable ledger size limit")
        usage_json = json.dumps(usage_after, sort_keys=True, allow_nan=False)
        if (
            not isinstance(call_count_after, int)
            or isinstance(call_count_after, bool)
            or call_count_after < 0
        ):
            raise ValueError("model call count must be a non-negative integer")
        for token_count in usage_after.values():
            if (
                not isinstance(token_count, int)
                or isinstance(token_count, bool)
                or token_count < 0
            ):
                raise ValueError("usage counts must be non-negative integers")
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT status, response_json, call_count_after, usage_json "
                "FROM model_requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"model request not found: {request_id}")
            if row["status"] == "completed":
                if (
                    row["response_json"] != response_json
                    or row["call_count_after"] != call_count_after
                    or row["usage_json"] != usage_json
                ):
                    raise ValueError(
                        "completed model request was reused with new output"
                    )
                return
            if row["status"] not in {"pending", "submitted"}:
                raise ValueError(
                    f"cannot complete a model request in state {row['status']}"
                )
            self._connection.execute(
                """UPDATE model_requests SET status='completed', response_json=?,
                   call_count_after=?, usage_json=?, error_type=NULL, error_message=NULL,
                   updated_at=? WHERE request_id=?""",
                (response_json, call_count_after, usage_json, now, request_id),
            )

    def mark_model_request_failed(
        self,
        request_id: str,
        *,
        error_type: str,
        error_message: str = "",
    ) -> None:
        self._finish_model_request(
            request_id,
            target_status="failed",
            allowed_statuses={"pending", "submitted", "failed"},
            error_type=error_type,
            error_message=error_message,
        )

    def mark_model_request_interrupted(
        self,
        request_id: str,
        *,
        error_type: str = "Interrupted",
        error_message: str = "",
    ) -> None:
        self._finish_model_request(
            request_id,
            target_status="interrupted",
            allowed_statuses={"submitted", "interrupted"},
            error_type=error_type,
            error_message=error_message,
        )

    def mark_model_request_needs_review(
        self,
        request_id: str,
        *,
        error_type: str = "AmbiguousCompletion",
        error_message: str = "",
    ) -> None:
        self._finish_model_request(
            request_id,
            target_status="needs_review",
            allowed_statuses={"submitted", "interrupted", "needs_review"},
            error_type=error_type,
            error_message=error_message,
        )

    def _finish_model_request(
        self,
        request_id: str,
        *,
        target_status: str,
        allowed_statuses: set[str],
        error_type: str,
        error_message: str,
    ) -> None:
        if not isinstance(error_type, str) or not isinstance(error_message, str):
            raise TypeError("model request error details must be strings")
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT status FROM model_requests WHERE request_id=?", (request_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"model request not found: {request_id}")
            if row["status"] not in allowed_statuses:
                raise ValueError(
                    f"cannot mark a model request {target_status} from {row['status']}"
                )
            self._connection.execute(
                "UPDATE model_requests SET status=?, error_type=?, error_message=?, updated_at=? "
                "WHERE request_id=?",
                (
                    target_status,
                    error_type[:128],
                    error_message[:1000],
                    now,
                    request_id,
                ),
            )

    def latest_model_request(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM model_requests WHERE session_id=? "
                "ORDER BY sequence DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return self._model_request_from_row(row) if row is not None else None

    def get_model_request(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM model_requests WHERE request_id=?", (request_id,)
            ).fetchone()
        return self._model_request_from_row(row) if row is not None else None

    def list_model_requests(
        self, session_id: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM model_requests WHERE session_id=? "
                "ORDER BY sequence DESC LIMIT ?",
                (session_id, max(1, min(int(limit), 500))),
            ).fetchall()
        return [self._model_request_from_row(row) for row in reversed(rows)]

    def add_event(
        self,
        session_id: str,
        event_type: str,
        detail: dict[str, Any],
        *,
        created_at: float | None = None,
    ) -> int:
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            raise ValueError("invalid event session id")
        if not isinstance(event_type, str) or not event_type:
            raise ValueError("event_type must be a non-empty string")
        detail_json = json.dumps(detail, ensure_ascii=False, allow_nan=False)
        if len(detail_json.encode("utf-8")) > 256_000:
            detail_json = json.dumps(
                {"notice": "event detail too large", "event_type": event_type[:80]},
                ensure_ascii=False,
            )
        timestamp = time.time() if created_at is None else float(created_at)
        if not math.isfinite(timestamp):
            raise ValueError("event timestamp must be finite")
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "INSERT INTO events(session_id, event_type, detail_json, created_at) VALUES(?, ?, ?, ?)",
                (session_id, event_type[:100], detail_json, timestamp),
            )
            return int(cursor.lastrowid)

    def list_events(
        self,
        session_id: str,
        *,
        limit: int = 100,
        after_id: int | None = None,
    ) -> list[dict[str, Any]]:
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            raise ValueError("invalid event session id")
        bounded_limit = max(1, min(int(limit), 500))
        if after_id is not None and (
            not isinstance(after_id, int) or isinstance(after_id, bool) or after_id < 0
        ):
            raise ValueError("after_id must be a non-negative integer")
        with self._lock:
            if after_id is not None:
                rows = self._connection.execute(
                    "SELECT id, event_type, detail_json, created_at FROM events "
                    "WHERE session_id=? AND id>? ORDER BY id ASC LIMIT ?",
                    (session_id, after_id, bounded_limit),
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT id, event_type, detail_json, created_at FROM events "
                    "WHERE session_id=? ORDER BY id DESC LIMIT ?",
                    (session_id, bounded_limit),
                ).fetchall()
                rows = list(reversed(rows))
        return [
            {
                "id": row["id"],
                "event_type": row["event_type"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    @staticmethod
    def _interaction_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "tool_call_id": row["tool_call_id"],
            "kind": row["kind"],
            "status": row["status"],
            "request": json.loads(row["request_json"]),
            "response": json.loads(row["response_json"])
            if row["response_json"] is not None
            else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_or_load_interaction(
        self,
        *,
        interaction_id: str,
        session_id: str,
        tool_call_id: str,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        request_json = json.dumps(
            request, sort_keys=True, ensure_ascii=False, allow_nan=False
        )
        if len(request_json.encode("utf-8")) > 16_384:
            raise ValueError("interaction request exceeds its storage limit")
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT * FROM interactions WHERE session_id=? AND tool_call_id=?",
                (session_id, tool_call_id),
            ).fetchone()
            if row is not None:
                if json.loads(row["request_json"]) != request:
                    raise ValueError(
                        "interaction tool-call id was reused with different content"
                    )
                return self._interaction_from_row(row)
            self._connection.execute(
                """INSERT INTO interactions
                   (id, session_id, tool_call_id, kind, status, request_json, response_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'pending', ?, NULL, ?, ?)""",
                (
                    interaction_id,
                    session_id,
                    tool_call_id,
                    str(request.get("kind", "question")),
                    request_json,
                    now,
                    now,
                ),
            )
            row = self._connection.execute(
                "SELECT * FROM interactions WHERE id=?", (interaction_id,)
            ).fetchone()
        if row is None:
            raise RuntimeError("could not persist the interaction request")
        return self._interaction_from_row(row)

    def load_interaction(self, interaction_id: str) -> dict[str, Any] | None:
        if not isinstance(interaction_id, str) or len(interaction_id) > 64:
            return None
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM interactions WHERE id=?", (interaction_id,)
            ).fetchone()
        return self._interaction_from_row(row) if row is not None else None

    def answer_interaction(
        self, interaction_id: str, response: dict[str, Any]
    ) -> dict[str, Any]:
        response_json = json.dumps(
            response, sort_keys=True, ensure_ascii=False, allow_nan=False
        )
        if len(response_json.encode("utf-8")) > 16_384:
            raise ValueError("interaction response exceeds its storage limit")
        status = "cancelled" if response.get("cancelled") is True else "answered"
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT * FROM interactions WHERE id=?", (interaction_id,)
            ).fetchone()
            if row is None:
                raise ValueError("interaction not found")
            if row["status"] != "pending":
                existing_response = (
                    json.loads(row["response_json"])
                    if row["response_json"] is not None
                    else None
                )
                if existing_response == response:
                    return self._interaction_from_row(row)
                raise ValueError("interaction has already been answered")
            self._connection.execute(
                "UPDATE interactions SET status=?, response_json=?, updated_at=? WHERE id=? AND status='pending'",
                (status, response_json, now, interaction_id),
            )
            row = self._connection.execute(
                "SELECT * FROM interactions WHERE id=?", (interaction_id,)
            ).fetchone()
        if row is None:
            raise RuntimeError("interaction disappeared while saving its response")
        return self._interaction_from_row(row)

    def list_interactions(
        self,
        *,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if status not in {None, "pending", "answered", "cancelled"}:
            raise ValueError("invalid interaction status filter")
        clauses: list[str] = []
        parameters: list[Any] = []
        if session_id is not None:
            clauses.append("session_id=?")
            parameters.append(session_id)
        if status is not None:
            clauses.append("status=?")
            parameters.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._connection.execute(
                f"SELECT * FROM interactions{where} ORDER BY updated_at DESC LIMIT ?",
                parameters,
            ).fetchall()
        return [self._interaction_from_row(row) for row in rows]

    @staticmethod
    def _terminal_from_row(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["use_pty"] = bool(result["use_pty"])
        result["timed_out"] = bool(result["timed_out"])
        return result

    def create_terminal_session(
        self,
        *,
        terminal_id: str,
        agent_session_id: str,
        tool_call_id: str,
        pid: int | None,
        supervisor_pid: int | None,
        socket_path: str,
        cwd: str,
        command_name: str,
        command_sha256: str,
        use_pty: bool,
        status: str,
    ) -> dict[str, Any]:
        if status not in {"starting", "running", "failed"}:
            raise ValueError("invalid initial terminal status")
        now = time.time()
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO managed_terminals
                   (terminal_id, agent_session_id, tool_call_id, pid, supervisor_pid, socket_path, cwd,
                    command_name, command_sha256, use_pty, status, exit_code, timed_out, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?)""",
                (
                    terminal_id,
                    agent_session_id,
                    tool_call_id,
                    pid,
                    supervisor_pid,
                    socket_path,
                    cwd,
                    command_name,
                    command_sha256,
                    int(use_pty),
                    status,
                    now,
                    now,
                ),
            )
            row = self._connection.execute(
                "SELECT * FROM managed_terminals WHERE terminal_id=?", (terminal_id,)
            ).fetchone()
        if row is None:
            raise RuntimeError("terminal session was not persisted")
        return self._terminal_from_row(row)

    def load_terminal_session(self, terminal_id: str) -> dict[str, Any] | None:
        if not isinstance(terminal_id, str) or len(terminal_id) > 64:
            return None
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM managed_terminals WHERE terminal_id=?", (terminal_id,)
            ).fetchone()
        return self._terminal_from_row(row) if row is not None else None

    def update_terminal_session(
        self, terminal_id: str, **updates: Any
    ) -> dict[str, Any] | None:
        allowed = {"pid", "supervisor_pid", "status", "exit_code", "timed_out"}
        if not updates or set(updates) - allowed:
            raise ValueError("invalid terminal session update")
        if "status" in updates and updates["status"] not in {
            "starting",
            "running",
            "exited",
            "timed_out",
            "stopped",
            "lost",
            "failed",
        }:
            raise ValueError("invalid terminal status")
        if "timed_out" in updates:
            updates["timed_out"] = int(bool(updates["timed_out"]))
        assignments = ", ".join(f"{name}=?" for name in updates)
        parameters = list(updates.values()) + [time.time(), terminal_id]
        with self._lock, self._connection:
            self._connection.execute(
                f"UPDATE managed_terminals SET {assignments}, updated_at=? WHERE terminal_id=?",
                parameters,
            )
            row = self._connection.execute(
                "SELECT * FROM managed_terminals WHERE terminal_id=?", (terminal_id,)
            ).fetchone()
        return self._terminal_from_row(row) if row is not None else None

    def list_terminal_sessions(
        self,
        *,
        agent_session_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        valid_statuses = {
            "starting",
            "running",
            "exited",
            "timed_out",
            "stopped",
            "lost",
            "failed",
        }
        if status is not None and status not in valid_statuses:
            raise ValueError("invalid terminal status filter")
        clauses: list[str] = []
        parameters: list[Any] = []
        if agent_session_id is not None:
            clauses.append("agent_session_id=?")
            parameters.append(agent_session_id)
        if status is not None:
            clauses.append("status=?")
            parameters.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._connection.execute(
                f"SELECT * FROM managed_terminals{where} ORDER BY updated_at DESC LIMIT ?",
                parameters,
            ).fetchall()
        return [self._terminal_from_row(row) for row in rows]
