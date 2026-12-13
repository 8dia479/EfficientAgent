"""Human approval gates for operations with side effects."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .errors import PermissionDenied

ApprovalCallback = Callable[[str, Mapping[str, Any]], bool]


class PermissionManager:
    """Read-only tools may run; mutations/commands need an explicit callback."""

    def __init__(self, approval_callback: ApprovalCallback | None = None) -> None:
        self.approval_callback = approval_callback

    def require_approval(self, operation: str, details: Mapping[str, Any]) -> None:
        if self.approval_callback is None:
            raise PermissionDenied(
                f"Permission denied: {operation} requires explicit approval"
            )
        if not self.approval_callback(operation, details):
            raise PermissionDenied(f"Permission denied by user: {operation}")
