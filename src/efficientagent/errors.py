"""Errors shared across the runtime."""


class EfficientAgentError(Exception):
    """Base class for user-facing runtime errors."""


# Backwards-compatible name retained for integrations using the old namespace.
NexusCodeError = EfficientAgentError


class ConfigurationError(EfficientAgentError):
    """Raised for invalid local configuration."""


class ProviderError(EfficientAgentError):
    """Raised when a model provider request fails."""


class ModelCallLimitExceeded(EfficientAgentError):
    """Raised when a configured model-call budget is exhausted."""


class PermissionDenied(EfficientAgentError):
    """Raised when an operation has not been explicitly approved."""


class ToolExecutionError(EfficientAgentError):
    """Raised for a tool failure that can be returned to the model."""


class SessionError(EfficientAgentError):
    """Raised when a saved session cannot be safely resumed."""
