"""Errors shared across the runtime."""


class EfficientAgentError(Exception):
    """Base class for user-facing runtime errors."""


# Backwards-compatible name retained for integrations using the old namespace.
NexusCodeError = EfficientAgentError


class ConfigurationError(EfficientAgentError):
    """Raised for invalid local configuration."""


class ProviderError(EfficientAgentError):
    """Raised when a model provider request fails, with sanitized retry hints."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        retry_count: int = 0,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.retry_count = max(0, int(retry_count))
        self.retryable = bool(retryable)


class ModelCallLimitExceeded(EfficientAgentError):
    """Raised when a configured model-call budget is exhausted."""


class PermissionDenied(EfficientAgentError):
    """Raised when an operation has not been explicitly approved."""


class ToolExecutionError(EfficientAgentError):
    """Raised for a tool failure that can be returned to the model."""


class SessionError(EfficientAgentError):
    """Raised when a saved session cannot be safely resumed."""
