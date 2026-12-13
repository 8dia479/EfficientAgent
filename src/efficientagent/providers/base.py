"""Provider interface. Provider adapters must not own agent/session state."""

from typing import Protocol

from ..models import ModelRequest, ModelResponse


class LLMProvider(Protocol):
    def complete(self, request: ModelRequest) -> ModelResponse:
        """Complete one model request or raise a sanitized provider error."""
        ...
