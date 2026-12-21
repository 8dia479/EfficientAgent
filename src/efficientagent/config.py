"""Small TOML configuration loader with secrets kept in the environment."""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ConfigurationError
from .mcp import MCPServerConfig


@dataclass(frozen=True)
class ProviderConfig:
    base_url: str = ""
    api_key_env: str = "EFFICIENTAGENT_API_KEY"
    model: str = ""
    context_window: int = 32768
    max_output_tokens: int = 4096
    timeout_seconds: float = 120.0
    max_retries: int = 2
    retry_base_seconds: float = 0.5

    def api_key(self) -> str | None:
        if not self.api_key_env:
            return None
        value = os.environ.get(self.api_key_env)
        if value is None and self.api_key_env == "EFFICIENTAGENT_API_KEY":
            return os.environ.get("NEXUSCODE_API_KEY")
        return value


@dataclass(frozen=True)
class AgentConfig:
    max_model_calls: int = 24
    max_total_calls: int = 100
    max_concurrency: int = 1
    min_call_interval_seconds: float = 0.0
    max_pending_requests: int = 32
    queue_timeout_seconds: float = 120.0
    adaptive_concurrency: bool = True
    adaptive_success_threshold: int = 4
    max_context_chars: int = 80000
    max_tool_result_chars: int = 16000
    tool_workers: int = 4
    tool_timeout_seconds: int = 60


@dataclass(frozen=True)
class AppConfig:
    provider: ProviderConfig
    agent: AgentConfig
    mcp_servers: tuple[MCPServerConfig, ...] = ()
    config_path: Path | None = None


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigurationError(f"[{key}] must be a TOML table")
    return value


def _positive_number(value: Any, name: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigurationError(f"{name} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ConfigurationError(f"{name} must be finite")
    if result < 0 or (result == 0 and not allow_zero):
        raise ConfigurationError(
            f"{name} must be {'non-negative' if allow_zero else 'positive'}"
        )
    return result


def load_config(project_root: Path, config_path: Path | None = None) -> AppConfig:
    """Load `.efficientagent/config.toml`, then apply documented environment overrides."""
    root = project_root.resolve()
    if config_path is not None:
        path = config_path
    else:
        current_config = root / ".efficientagent" / "config.toml"
        legacy_config = root / ".nexuscode" / "config.toml"
        path = (
            current_config
            if current_config.exists() or not legacy_config.exists()
            else legacy_config
        )
    raw: dict[str, Any] = {}
    if path.exists():
        try:
            with path.open("rb") as stream:
                raw = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigurationError(f"Cannot read config {path}: {exc}") from exc

    p = _section(raw, "provider")
    a = _section(raw, "agent")
    mcp_table = _section(raw, "mcp_servers")
    mcp_servers: list[MCPServerConfig] = []
    for server_name, values in mcp_table.items():
        if not isinstance(values, dict):
            raise ConfigurationError(f"mcp_servers.{server_name} must be a TOML table")
        transport = values.get("transport", "stdio")
        command = values.get("command", [])
        cwd = values.get("cwd", ".")
        url = values.get("url", "")
        env_vars = values.get("env_vars", {})
        headers_env = values.get("headers_env", {})
        if not isinstance(command, list) or not all(
            isinstance(part, str) for part in command
        ):
            raise ConfigurationError(
                f"mcp_servers.{server_name}.command must be an argv array of strings"
            )
        if (
            not isinstance(transport, str)
            or not isinstance(cwd, str)
            or not isinstance(url, str)
            or not isinstance(env_vars, dict)
            or not isinstance(headers_env, dict)
            or not all(
                isinstance(key, str) and isinstance(value, str)
                for mapping in (env_vars, headers_env)
                for key, value in mapping.items()
            )
        ):
            raise ConfigurationError(
                f"mcp_servers.{server_name} has invalid transport, cwd, url, or environment mapping"
            )
        try:
            timeout = _positive_number(
                values.get("timeout_seconds", 30),
                f"mcp_servers.{server_name}.timeout_seconds",
            )
            mcp_servers.append(
                MCPServerConfig(
                    name=server_name,
                    command=tuple(command),
                    cwd=Path(cwd),
                    env_vars=env_vars,
                    timeout_seconds=timeout,
                    transport=transport,
                    url=url,
                    headers_env=headers_env,
                )
            )
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(
                f"Invalid MCP server configuration {server_name!r}: {exc}"
            ) from exc

    base_url = os.environ.get("EFFICIENTAGENT_BASE_URL")
    if base_url is None:
        base_url = os.environ.get("NEXUSCODE_BASE_URL", str(p.get("base_url", "")))
    model = os.environ.get("EFFICIENTAGENT_MODEL")
    if model is None:
        model = os.environ.get("NEXUSCODE_MODEL", str(p.get("model", "")))
    api_key_env = os.environ.get("EFFICIENTAGENT_API_KEY_ENV")
    if api_key_env is None:
        api_key_env = os.environ.get(
            "NEXUSCODE_API_KEY_ENV",
            str(p.get("api_key_env", "EFFICIENTAGENT_API_KEY")),
        )
    base_url = base_url.strip()
    model = model.strip()
    api_key_env = api_key_env.strip()
    if api_key_env and not api_key_env.replace("_", "").isalnum():
        raise ConfigurationError(
            "provider.api_key_env must be an environment variable name"
        )

    try:
        provider = ProviderConfig(
            base_url=base_url,
            api_key_env=api_key_env,
            model=model,
            context_window=int(p.get("context_window", 32768)),
            max_output_tokens=int(p.get("max_output_tokens", 4096)),
            timeout_seconds=_positive_number(
                p.get("timeout_seconds", 120), "provider.timeout_seconds"
            ),
            max_retries=int(p.get("max_retries", 2)),
            retry_base_seconds=_positive_number(
                p.get("retry_base_seconds", 0.5),
                "provider.retry_base_seconds",
                allow_zero=True,
            ),
        )
        agent = AgentConfig(
            max_model_calls=int(a.get("max_model_calls", 24)),
            max_total_calls=int(a.get("max_total_calls", 100)),
            max_concurrency=int(a.get("max_concurrency", 1)),
            min_call_interval_seconds=_positive_number(
                a.get("min_call_interval_seconds", 0),
                "agent.min_call_interval_seconds",
                allow_zero=True,
            ),
            max_pending_requests=int(a.get("max_pending_requests", 32)),
            queue_timeout_seconds=_positive_number(
                a.get("queue_timeout_seconds", 120), "agent.queue_timeout_seconds"
            ),
            adaptive_concurrency=a.get("adaptive_concurrency", True),
            adaptive_success_threshold=int(a.get("adaptive_success_threshold", 4)),
            max_context_chars=int(a.get("max_context_chars", 80000)),
            max_tool_result_chars=int(a.get("max_tool_result_chars", 16000)),
            tool_workers=int(a.get("tool_workers", 4)),
            tool_timeout_seconds=int(a.get("tool_timeout_seconds", 60)),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"Invalid numeric configuration: {exc}") from exc

    if (
        provider.context_window <= 0
        or provider.max_output_tokens <= 0
        or provider.max_retries < 0
    ):
        raise ConfigurationError(
            "Provider token limits must be positive and max_retries non-negative"
        )
    if provider.max_output_tokens >= provider.context_window:
        raise ConfigurationError(
            "provider.max_output_tokens must be smaller than provider.context_window"
        )
    if (
        agent.max_model_calls <= 0
        or agent.max_total_calls <= 0
        or agent.max_concurrency <= 0
        or agent.max_pending_requests < 0
        or agent.adaptive_success_threshold <= 0
    ):
        raise ConfigurationError(
            "Agent call budgets/concurrency must be positive; pending requests cannot be negative"
        )
    if not isinstance(agent.adaptive_concurrency, bool):
        raise ConfigurationError("agent.adaptive_concurrency must be a boolean")
    if agent.queue_timeout_seconds > 3600:
        raise ConfigurationError("agent.queue_timeout_seconds cannot exceed 3600")
    if (
        agent.max_context_chars <= 0
        or agent.max_tool_result_chars <= 0
        or agent.tool_workers <= 0
    ):
        raise ConfigurationError("Agent context/tool limits must be positive")
    if agent.tool_timeout_seconds <= 0:
        raise ConfigurationError("agent.tool_timeout_seconds must be positive")
    return AppConfig(
        provider=provider,
        agent=agent,
        mcp_servers=tuple(mcp_servers),
        config_path=path if path.exists() else None,
    )
