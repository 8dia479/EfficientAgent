"""Public factories for composing providers, agents, tools, stores, and API tasks."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .agent import AgentEvent, AgentRuntime
from .api import RuntimeAPI
from .config import AppConfig, ProviderConfig
from .context import ContextManager
from .errors import ConfigurationError
from .interactions import InteractionManager
from .mcp import MCPManager
from .permissions import ApprovalCallback
from .providers.openai_compatible import OpenAICompatibleProvider
from .scheduler import ModelScheduler
from .skills import SkillManager
from .storage import SessionStore
from .tools import ToolEngine


def create_provider(config: ProviderConfig) -> OpenAICompatibleProvider:
    """Construct the supported OpenAI-compatible provider from safe config.

    Credentials are resolved by ``ProviderConfig`` from the configured environment
    variable; secret values are never accepted as API arguments or written to disk.
    """
    if not isinstance(config, ProviderConfig):
        raise TypeError("config must be a ProviderConfig")
    return OpenAICompatibleProvider(config)


@dataclass
class RuntimeBundle:
    """Owned components created by :func:`create_runtime`; close as one unit."""

    agent: AgentRuntime
    api: RuntimeAPI
    store: SessionStore
    tools: ToolEngine
    mcp: MCPManager

    def close(self) -> None:
        self.api.close()
        self.mcp.close()
        self.tools.close()
        self.store.close()


def create_runtime(
    project_root: Path,
    config: AppConfig,
    *,
    approval_callback: ApprovalCallback | None = None,
    event_callback: Callable[[AgentEvent], None] | None = None,
    max_task_workers: int = 4,
    max_tasks: int = 32,
    approval_timeout_seconds: float = 600.0,
) -> RuntimeBundle:
    """Create a provider, AgentRuntime, and asynchronous public task API.

    Configured MCP servers are started only after ``approval_callback`` explicitly
    approves each connection. Task-time side effects are gated by ``RuntimeAPI``'s
    separate approval-response mechanism. The store lives below a private,
    non-symlinked project state directory.
    """
    if not isinstance(config, AppConfig):
        raise TypeError("config must be an AppConfig")
    root = Path(project_root).resolve(strict=True)
    if not root.is_dir():
        raise ConfigurationError("project_root must be a directory")
    state_dir = root / ".efficientagent"
    if state_dir.is_symlink():
        raise ConfigurationError(
            ".efficientagent state directory must not be a symlink"
        )
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass

    store = SessionStore(state_dir / "sessions.sqlite3")
    tools = ToolEngine(
        root,
        approval_callback=approval_callback,
        max_tool_result_chars=config.agent.max_tool_result_chars,
        tool_workers=config.agent.tool_workers,
        command_timeout_seconds=config.agent.tool_timeout_seconds,
        interaction_manager=InteractionManager(store),
        session_store=store,
    )
    mcp_manager = MCPManager(tools, root)
    try:
        provider = create_provider(config.provider)
        scheduler = ModelScheduler(
            provider,
            max_calls_per_task=config.agent.max_model_calls,
            max_total_calls=config.agent.max_total_calls,
            max_concurrency=config.agent.max_concurrency,
            min_call_interval_seconds=config.agent.min_call_interval_seconds,
            max_pending_requests=config.agent.max_pending_requests,
            queue_timeout_seconds=config.agent.queue_timeout_seconds,
            adaptive_concurrency=config.agent.adaptive_concurrency,
            adaptive_success_threshold=config.agent.adaptive_success_threshold,
        )
        provider_context_chars = max(
            1024,
            (config.provider.context_window - config.provider.max_output_tokens) * 3,
        )
        context = ContextManager(
            min(config.agent.max_context_chars, provider_context_chars),
            config.agent.max_tool_result_chars,
            max_context_tokens=(
                config.provider.context_window - config.provider.max_output_tokens
            ),
        )
        agent = AgentRuntime(
            project_root=root,
            scheduler=scheduler,
            tools=tools,
            store=store,
            context=context,
            model_name=config.provider.model,
            max_model_calls=config.agent.max_model_calls,
            skill_manager=SkillManager(SkillManager.default_roots(root)),
            event_callback=event_callback,
        )

        def forward_mcp_progress(
            server: str,
            context: Mapping[str, object],
            progress: Mapping[str, object],
        ) -> None:
            session_id = context.get("session_id")
            if not isinstance(session_id, str):
                return
            agent.emit_external_event(
                "mcp_progress",
                session_id,
                server=server,
                tool_call_id=context.get("tool_call_id", ""),
                **progress,
            )

        mcp_manager.set_progress_callback(forward_mcp_progress)
        for server_config in config.mcp_servers:
            mcp_manager.register(server_config)
        api = RuntimeAPI(
            agent,
            max_workers=max_task_workers,
            max_tasks=max_tasks,
            approval_timeout_seconds=approval_timeout_seconds,
        )
        return RuntimeBundle(
            agent=agent, api=api, store=store, tools=tools, mcp=mcp_manager
        )
    except BaseException:
        mcp_manager.close()
        tools.close()
        store.close()
        raise
