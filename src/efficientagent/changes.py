"""Private, bounded metadata and preimage storage for reversible file changes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

_CHANGE_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_MAX_METADATA_BYTES = 64 * 1024


class ChangeJournalError(Exception):
    """Raised when change history cannot be safely read or written."""


class ChangeJournal:
    """Store mutation metadata and bounded before-images under private project state."""

    def __init__(self, project_root: Path, max_snapshot_bytes: int) -> None:
        self.project_root = Path(project_root).resolve(strict=True)
        self.max_snapshot_bytes = max_snapshot_bytes
        self.state_root = self.project_root / ".efficientagent"
        self.changes_root = self.state_root / "changes"

    def _ensure_directory(self, path: Path) -> None:
        if path.is_symlink():
            raise ChangeJournalError(
                "private change-history directory must not be a symlink"
            )
        try:
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.chmod(0o700)
        except OSError as exc:
            raise ChangeJournalError(
                f"cannot access private change history ({exc.__class__.__name__})"
            ) from exc

    def _check_directories(self) -> bool:
        if self.state_root.is_symlink() or self.changes_root.is_symlink():
            raise ChangeJournalError(
                "private change-history directory must not be a symlink"
            )
        return self.state_root.is_dir() and self.changes_root.is_dir()

    @staticmethod
    def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
        temp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temp_name = stream.name
                os.chmod(temp_name, mode)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
            temp_name = None
            if os.name == "posix":
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except OSError as exc:
            if temp_name:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
            raise ChangeJournalError(
                f"cannot persist change history ({exc.__class__.__name__})"
            ) from exc

    @staticmethod
    def _read_bounded_regular(path: Path, limit: int) -> bytes:
        flags = (
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        descriptor: int | None = None
        try:
            descriptor = os.open(path, flags)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ChangeJournalError(
                    "private change-history entry is not a regular file"
                )
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = None
                data = stream.read(limit + 1)
        except ChangeJournalError:
            raise
        except OSError as exc:
            raise ChangeJournalError(
                f"cannot read private change history ({exc.__class__.__name__})"
            ) from exc
        finally:
            if descriptor is not None:
                os.close(descriptor)
        if len(data) > limit:
            raise ChangeJournalError(
                "private change-history entry exceeds the size limit"
            )
        return data

    def _metadata_path(self, change_id: str) -> Path:
        if not isinstance(change_id, str) or not _CHANGE_ID_RE.fullmatch(change_id):
            raise ChangeJournalError("invalid change ID")
        return self.changes_root / f"{change_id}.json"

    @staticmethod
    def _safe_relative_path(value: Any) -> bool:
        if not isinstance(value, str) or not value or "\\" in value or "\0" in value:
            return False
        path = PurePosixPath(value)
        return (
            not path.is_absolute()
            and ".." not in path.parts
            and value not in {".", ""}
            and path.as_posix() == value
        )

    @staticmethod
    def _valid_entry(value: Any, change_id: str | None = None) -> bool:
        if not isinstance(value, dict):
            return False
        if not isinstance(value.get("id"), str) or not _CHANGE_ID_RE.fullmatch(
            value["id"]
        ):
            return False
        if change_id is not None and value["id"] != change_id:
            return False
        if value.get("operation") not in {
            "write_file",
            "edit_file",
            "apply_patch",
            "delete_file",
            "move_file",
            "create_directory",
        }:
            return False
        if not ChangeJournal._safe_relative_path(value.get("path")):
            return False
        if value.get("status") not in {"prepared", "applied", "failed", "rolled_back"}:
            return False
        if value.get("entry_kind", "file") not in {"file", "directory"}:
            return False
        if not isinstance(value.get("before_exists"), bool) or not isinstance(
            value.get("after_exists"), bool
        ):
            return False
        if not isinstance(value.get("created_at"), (int, float)):
            return False
        destination = value.get("destination")
        if value.get("operation") == "move_file":
            if not ChangeJournal._safe_relative_path(destination):
                return False
            if destination == value.get("path"):
                return False
        elif destination is not None:
            return False
        for field in ("before_sha256", "after_sha256"):
            digest = value.get(field)
            if digest is not None and (
                not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            ):
                return False
        if value.get("before_exists"):
            if (
                value.get("before_sha256") is None
                or value.get("backup") != f"{value['id']}.before"
            ):
                return False
        elif value.get("before_sha256") is not None or value.get("backup") is not None:
            return False
        if (
            value.get("entry_kind", "file") == "file"
            and value.get("after_exists")
            and value.get("after_sha256") is None
        ):
            return False
        operation = value.get("operation")
        entry_kind = value.get("entry_kind", "file")
        if operation == "create_directory":
            if entry_kind != "directory":
                return False
        elif entry_kind != "file":
            return False
        if operation == "delete_file" and not (
            value.get("before_exists") and not value.get("after_exists")
        ):
            return False
        if operation in {"edit_file", "apply_patch", "move_file"} and not (
            value.get("before_exists") and value.get("after_exists")
        ):
            return False
        if operation == "write_file" and not value.get("after_exists"):
            return False
        return not (
            entry_kind == "directory"
            and (value.get("before_exists") or not value.get("after_exists"))
        )

    def prepare(
        self,
        *,
        operation: str,
        path: str,
        before_exists: bool,
        before_data: bytes | None,
        after_exists: bool,
        after_data: bytes | None,
        destination: str | None = None,
        entry_kind: str = "file",
        before_identity: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        if not self._safe_relative_path(path):
            raise ChangeJournalError("change path must be workspace-relative")
        if operation not in {
            "write_file",
            "edit_file",
            "apply_patch",
            "delete_file",
            "move_file",
            "create_directory",
        }:
            raise ChangeJournalError("unsupported change operation")
        if destination is not None and not self._safe_relative_path(destination):
            raise ChangeJournalError("change destination must be workspace-relative")
        if operation == "move_file" and (destination is None or destination == path):
            raise ChangeJournalError("move record has an invalid destination")
        if operation == "create_directory" and entry_kind != "directory":
            raise ChangeJournalError("directory change has an invalid entry kind")
        if operation != "create_directory" and entry_kind != "file":
            raise ChangeJournalError("file change has an invalid entry kind")
        if before_exists != (before_data is not None):
            raise ChangeJournalError("before-image existence flag is inconsistent")
        if entry_kind == "file" and after_exists != (after_data is not None):
            raise ChangeJournalError("after-image existence flag is inconsistent")
        if before_exists:
            if before_data is None:
                raise ChangeJournalError("before-image is missing")
            if len(before_data) > self.max_snapshot_bytes:
                raise ChangeJournalError(
                    "before-image exceeds the change-history limit"
                )
        self._ensure_directory(self.state_root)
        self._ensure_directory(self.changes_root)
        change_id = os.urandom(16).hex()
        backup_name = f"{change_id}.before" if before_exists else None
        if backup_name and before_data is not None:
            self._atomic_write(self.changes_root / backup_name, before_data)
        entry: dict[str, Any] = {
            "id": change_id,
            "operation": operation,
            "path": path,
            "destination": destination,
            "entry_kind": entry_kind,
            "before_exists": before_exists,
            "before_sha256": (
                hashlib.sha256(before_data).hexdigest()
                if before_data is not None
                else None
            ),
            "before_identity": dict(before_identity) if before_identity else None,
            "after_exists": after_exists,
            "after_identity": None,
            "after_sha256": (
                hashlib.sha256(after_data).hexdigest()
                if after_data is not None
                else None
            ),
            "backup": backup_name,
            "created_at": time.time(),
            "status": "prepared",
        }
        try:
            serialized = json.dumps(entry, ensure_ascii=False, sort_keys=True).encode(
                "utf-8"
            )
            self._atomic_write(self._metadata_path(change_id), serialized)
        except (OSError, TypeError, ValueError) as exc:
            if isinstance(exc, ChangeJournalError):
                raise
            raise ChangeJournalError("cannot serialize change metadata") from exc
        return entry

    def update_status(self, entry: dict[str, Any], status: str) -> dict[str, Any]:
        self._ensure_directory(self.state_root)
        self._ensure_directory(self.changes_root)
        updated = dict(entry)
        updated["status"] = status
        try:
            serialized = json.dumps(updated, ensure_ascii=False, sort_keys=True).encode(
                "utf-8"
            )
        except (TypeError, ValueError) as exc:
            raise ChangeJournalError("cannot serialize change metadata") from exc
        self._atomic_write(self._metadata_path(str(entry.get("id", ""))), serialized)
        return updated

    def get(self, change_id: str) -> dict[str, Any]:
        if not self._check_directories():
            raise ChangeJournalError("change record not found")
        path = self._metadata_path(change_id)
        if path.is_symlink():
            raise ChangeJournalError("change record not found")
        try:
            data = self._read_bounded_regular(path, _MAX_METADATA_BYTES)
            value = json.loads(data.decode("utf-8"))
        except ChangeJournalError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ChangeJournalError("cannot read change record") from exc
        if not self._valid_entry(value, change_id):
            raise ChangeJournalError("change record is invalid")
        return value

    def backup(self, entry: dict[str, Any]) -> bytes:
        if not self._check_directories() or not self._valid_entry(entry):
            raise ChangeJournalError("change before-image record is invalid")
        name = entry.get("backup")
        if not isinstance(name, str) or name != f"{entry.get('id')}.before":
            raise ChangeJournalError("change record has no valid before-image")
        path = self.changes_root / name
        if path.is_symlink():
            raise ChangeJournalError("change before-image not found")
        data = self._read_bounded_regular(path, self.max_snapshot_bytes)
        if hashlib.sha256(data).hexdigest() != entry.get("before_sha256"):
            raise ChangeJournalError("change before-image checksum mismatch")
        return data

    def list(self, limit: int = 50) -> tuple[dict[str, Any], ...]:
        if not self._check_directories():
            return ()
        records: list[dict[str, Any]] = []
        for path in self.changes_root.glob("*.json"):
            if path.is_symlink():
                continue
            try:
                data = self._read_bounded_regular(path, _MAX_METADATA_BYTES)
                value = json.loads(data.decode("utf-8"))
            except (ChangeJournalError, OSError, UnicodeError, json.JSONDecodeError):
                continue
            if self._valid_entry(value, path.stem) and isinstance(
                value.get("created_at"), (int, float)
            ):
                records.append(value)
        records.sort(key=lambda item: float(item["created_at"]), reverse=True)
        return tuple(records[: max(1, min(int(limit), 200))])
