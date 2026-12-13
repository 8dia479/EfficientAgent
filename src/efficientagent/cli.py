"""CLI entry point; interactive interfaces delegate all execution to AgentRuntime."""

from __future__ import annotations

import argparse
import sys
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .agent import AgentRuntime
from .config import AppConfig, load_config
from .context import ContextManager
from .errors import ConfigurationError, EfficientAgentError
from .mcp import MCPManager
from .providers.openai_compatible import OpenAICompatibleProvider
from .scheduler import ModelScheduler
from .skills import SkillManager
from .storage import SessionStore
from .tools import ToolEngine


def _approval(operation: str, details: Mapping[str, Any]) -> bool:
    if not sys.stdin.isatty():
        print(f"Denied {operation}: interactive approval is required.", file=sys.stderr)
        return False
    print(f"\nApproval required: {operation}")
    for key, value in details.items():
        print(f"  {key}: {value}")
    try:
        answer = input("Allow once? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in {"y", "yes"}


def _session_store(project: Path) -> SessionStore:
    current_state = project / ".efficientagent"
    legacy_state = project / ".nexuscode"
    state_dir = (
        current_state
        if current_state.exists()
        or not (legacy_state.exists() or legacy_state.is_symlink())
        else legacy_state
    )
    if state_dir.is_symlink():
        raise ConfigurationError(f"{state_dir.name} must not be a symlink")
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        state_dir.chmod(0o700)
    except OSError:
        pass
    return SessionStore(state_dir / "sessions.sqlite3")


def _build_runtime(
    project: Path, config: AppConfig, approve: bool
) -> tuple[AgentRuntime, SessionStore, MCPManager]:
    provider = OpenAICompatibleProvider(config.provider)
    store = _session_store(project)
    callback = _approval if approve else None
    tools = ToolEngine(
        project,
        approval_callback=callback,
        max_tool_result_chars=config.agent.max_tool_result_chars,
        tool_workers=config.agent.tool_workers,
        command_timeout_seconds=config.agent.tool_timeout_seconds,
    )
    scheduler = ModelScheduler(
        provider,
        max_calls_per_task=config.agent.max_model_calls,
        max_total_calls=config.agent.max_total_calls,
        max_concurrency=config.agent.max_concurrency,
        min_call_interval_seconds=config.agent.min_call_interval_seconds,
    )
    provider_context_chars = max(
        1024, (config.provider.context_window - config.provider.max_output_tokens) * 3
    )
    context_chars = min(config.agent.max_context_chars, provider_context_chars)
    context = ContextManager(
        context_chars,
        config.agent.max_tool_result_chars,
        max_context_tokens=(
            config.provider.context_window - config.provider.max_output_tokens
        ),
    )
    mcp_manager = MCPManager(tools, project)
    try:
        for server_config in config.mcp_servers:
            mcp_manager.register(server_config)
    except BaseException:
        mcp_manager.close()
        store.close()
        raise
    skills = SkillManager(SkillManager.default_roots(project))
    runtime = AgentRuntime(
        project_root=project,
        scheduler=scheduler,
        tools=tools,
        store=store,
        context=context,
        model_name=config.provider.model,
        max_model_calls=config.agent.max_model_calls,
        skill_manager=skills,
        event_callback=lambda event: print(
            f"[{event.type}] {event.detail}", file=sys.stderr
        ),
    )
    return runtime, store, mcp_manager


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="efficientagent", description="EfficientAgent coding-agent CLI"
    )
    parser.add_argument(
        "--project",
        type=Path,
        default=Path.cwd(),
        help="project workspace (default: current directory)",
    )
    parser.add_argument("--config", type=Path, help="alternative TOML config path")
    parser.add_argument(
        "--no-approve",
        action="store_true",
        help="deny writes, commands, and MCP operations without prompting",
    )
    parser.add_argument(
        "--skill",
        action="append",
        default=[],
        help="select a skill by name (may be repeated)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run", help="start a task")
    run.add_argument("task", nargs="+", help="task instruction")
    resume = subparsers.add_parser("resume", help="resume a saved session")
    resume.add_argument("session_id")
    subparsers.add_parser("sessions", help="list saved sessions")
    subparsers.add_parser("skills", help="list discovered skill metadata")
    subparsers.add_parser("mcp", help="list configured MCP servers")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    project = args.project.expanduser().resolve()
    if not project.is_dir():
        print(f"Project directory does not exist: {project}", file=sys.stderr)
        return 2
    try:
        config = load_config(project, args.config)
        if args.command == "skills":
            manager = SkillManager(SkillManager.default_roots(project))
            for item in manager.discover():
                print(f"{item.name}\t{item.description}\t{item.version}")
            return 0
        if args.command == "sessions":
            store = _session_store(project)
            for item in store.list_sessions():
                print(
                    f"{item['id']}\t{item['status']}\t{item['call_count']} calls\t{item['task']}"
                )
            store.close()
            return 0
        if args.command == "mcp":
            if not config.mcp_servers:
                print("(no MCP servers configured)")
                return 0
            for server in config.mcp_servers:
                if server.transport == "stdio":
                    target = Path(server.command[0]).name
                    detail = f"{target}\t{len(server.command) - 1} args"
                else:
                    host = urllib.parse.urlparse(server.url).hostname or "invalid-host"
                    detail = f"http\t{host}"
                print(f"{server.name}\tconfigured\t{detail}")
            return 0
        runtime, store, mcp_manager = _build_runtime(
            project, config, not args.no_approve
        )
        try:
            if args.command == "run":
                result = runtime.run(" ".join(args.task), skills=tuple(args.skill))
            else:
                result = runtime.resume(args.session_id)
            print(result.text)
            print(
                f"\nSession: {result.session_id} | status: {result.status} | model calls: {result.model_calls}",
                file=sys.stderr,
            )
            print(
                f"Usage reported by provider: input={result.usage.input_tokens}, output={result.usage.output_tokens}, total={result.usage.total_tokens}",
                file=sys.stderr,
            )
            return 0 if result.status == "completed" else 1
        finally:
            mcp_manager.close()
            store.close()
    except (ConfigurationError, EfficientAgentError, ValueError) as exc:
        print(f"efficientagent: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(
            "\nInterrupted. The latest checkpoint is saved; resume the session from the session list.",
            file=sys.stderr,
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
