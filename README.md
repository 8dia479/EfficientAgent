# NexusCode

NexusCode is an independent, modular coding-agent project. It is being built in verified stages; this repository currently contains the first runnable core slice, not a claim that every target feature is complete.

## Current stage

Implemented and covered by the standard-library test suite:

- Provider abstraction with an OpenAI-compatible HTTP implementation (usable with NVIDIA NIM and other compatible endpoints).
- A multi-step agent loop that executes all tool calls returned in one model response as one batch.
- Model-call budgets, per-task in-flight request deduplication, and configurable pacing.
- Context compression with tool-schema-aware approximate token budgeting and provider usage tracking.
- Workspace-confined file tools and explicitly approved writes/commands.
- SQLite session checkpoints, resume, and conservative handling of interrupted side-effecting tools.
- Selective `SKILL.md` discovery/loading and root-level `AGENTS.md` / `CLAUDE.md` guidance compatibility.
- MCP stdio plus HTTP POST JSON/SSE response handling, session headers, paginated tool discovery, per-call approval, and resource/prompt queries.
- A CLI that uses the same runtime as future interfaces.

See [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md) for the environment audit, [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for component contracts and risks, and [docs/ROADMAP.md](docs/ROADMAP.md) for stage status. MCP long-lived GET event streams/reconnect, subagents, hooks, web/desktop clients, and stronger isolation remain future work.

## Run from a checkout

Python 3.11+ is required; the runtime has no mandatory third-party dependencies.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
python -m unittest discover -s tests -v
```

Set an API key through the environment (never commit it):

```sh
export NVIDIA_API_KEY='…'
```

Create `.nexuscode/config.toml`:

```toml
[provider]
base_url = "https://integrate.api.nvidia.com/v1"
api_key_env = "NVIDIA_API_KEY"
model = "YOUR_NIM_MODEL_ID"
context_window = 32768
max_output_tokens = 4096
max_retries = 2

[agent]
max_model_calls = 24
max_total_calls = 100
max_context_chars = 80000
max_tool_result_chars = 16000

# Optional: configured MCP servers start only after an interactive approval.
[mcp_servers.local_tools]
command = ["python3", "-m", "your_mcp_server"]
cwd = "."
timeout_seconds = 30
# Map server-visible names to host environment variable names; do not put secret values here.
env_vars = { API_TOKEN = "LOCAL_MCP_API_TOKEN" }

# Alternative HTTP server (local HTTP is allowed only for loopback hosts):
# [mcp_servers.local_http]
# transport = "http"
# url = "http://127.0.0.1:9000/mcp"
# headers_env = { Authorization = "LOCAL_MCP_AUTH_HEADER" }
```

The model ID is endpoint-specific; configure it from the provider's current model catalog. For an OpenAI-compatible endpoint, set `base_url`, `api_key_env`, and `model` accordingly. A local endpoint may leave `api_key_env` empty. Scheduler budgets count logical model requests; transient provider retries can issue additional HTTP attempts, so use `max_retries = 0` when strict attempt limits matter. MCP server connections are established for each `run` / `resume`; stdio process startup, HTTP connection, remote tool invocations, and resource/prompt reads require approval. MCP HTTP endpoints require HTTPS except for loopback, and redirects are not followed; the current HTTP transport supports synchronous POST JSON/SSE responses, not long-lived GET streams or reconnect recovery. `nexuscode --project . mcp` lists configured server names without launching them.

```sh
nexuscode --project . run "Inspect the project and propose a small improvement"
nexuscode --project . sessions
nexuscode --project . resume SESSION_ID
```

Writes, shell commands, MCP server startup, each MCP tool invocation, and MCP resource/prompt reads require interactive approval. Use `--no-approve` to deny these operations in non-interactive automation. Do not expose a provider key in prompts or tool arguments.

## Development note

The current sandbox does not have pytest, FastAPI, or tkinter, and its system Python follows PEP 668. Tests therefore use `unittest`; optional web and desktop implementations are not represented as complete or tested here. A virtual environment can be used for optional dependencies in later stages.
