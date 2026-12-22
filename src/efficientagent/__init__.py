"""EfficientAgent's provider-independent coding-agent runtime."""

from .agent import AgentEvent, AgentResult, AgentRuntime
from .api import RuntimeAPI, RuntimeAPIError, RuntimeEvent
from .config import AgentConfig, AppConfig, ProviderConfig
from .factory import RuntimeBundle, create_provider, create_runtime

__version__ = "0.1.0"

__all__ = [
    "AgentConfig",
    "AgentEvent",
    "AgentResult",
    "AgentRuntime",
    "AppConfig",
    "ProviderConfig",
    "RuntimeAPI",
    "RuntimeAPIError",
    "RuntimeBundle",
    "RuntimeEvent",
    "create_provider",
    "create_runtime",
]
