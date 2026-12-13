"""SQLite-backed sessions and conservative tool-execution checkpoints."""

from __future__ import annotations

import json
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
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                event_type TEXT NOT NULL,
                detail_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );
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

    def add_event(
        self, session_id: str, event_type: str, detail: dict[str, Any]
    ) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO events(session_id, event_type, detail_json, created_at) VALUES(?, ?, ?, ?)",
                (
                    session_id,
                    event_type,
                    json.dumps(detail, ensure_ascii=False),
                    time.time(),
                ),
            )
