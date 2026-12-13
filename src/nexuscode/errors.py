"""Errors shared across the runtime."""


class NexusCodeError(Exception):
    """Base class for user-facing runtime errors."""


class ConfigurationError(NexusCodeError):
    """Raised for invalid local configuration."""


class ProviderError(NexusCodeError):
    """Raised when a model provider request fails."""


class ModelCallLimitExceeded(NexusCodeError):
    """Raised when a configured model-call budget is exhausted."""


class PermissionDenied(NexusCodeError):
    """Raised when an operation has not been explicitly approved."""


class ToolExecutionError(NexusCodeError):
    """Raised for a tool failure that can be returned to the model."""


class SessionError(NexusCodeError):
    """Raised when a saved session cannot be safely resumed."""
