# EfficientAgent

EfficientAgent is an independent, modular AI coding-agent runtime. It is being developed in verified phases; this repository contains a runnable core, not a claim that every Codex- or Claude Code-style capability is complete. It is based on public interfaces and documentation, not proprietary implementations.

The canonical Python package and CLI are `efficientagent`. The former `nexuscode` Python namespace, CLI entry point, `.nexuscode` state/config location, and `NEXUSCODE_*` environment variables remain available as migration compatibility paths.

## Implemented today

Covered by the standard-library test suite:

- Provider-neutral agent runtime and OpenAI-compatible HTTP provider (usable with compatible NVIDIA NIM endpoints when the selected model supports tool calling).
- Multi-step runs, batched tool calls, conservative model-call budgets, in-flight request deduplication, and approximate plus provider-reported token usage.
- SQLite session checkpoints/resume and conservative recovery for interrupted side-effecting tools.
- Workspace-confined file listing, bounded text/name search, and file read/write/edit/unified-patch/delete/move/directory tools. Mutations require approval; replacements use SHA-256 preconditions, an atomic file update, and a private bounded before-image journal with conflict-checked rollback. `read_file` reports a SHA-256 when the complete file fits its configured limit. The default file and rollback snapshot limit is 1 MB. Directories must be created explicitly before writing inside them.
- Approval-gated argv command execution with timeout and bounded output.
- Public web search through a replaceable provider interface (Brave adapter included) and bounded `http_fetch` for GET/POST. The standard-library HTTP client validates redirect targets, pins resolved public IP addresses, blocks private/special-use destinations and nonstandard ports by default, checks MIME/size/timeout limits, and returns external content with an explicit untrusted-data boundary. POST requests and cross-origin redirects require approval; search queries are sent to the selected provider.
- Selective `SKILL.md` discovery/loading and root-level `AGENTS.md` / `CLAUDE.md` guidance.
- MCP stdio and synchronous HTTP POST JSON/SSE responses, session headers, tool discovery, resource/prompt queries, and approval checks.
- A CLI backed by the shared runtime.

Not yet implemented: browser automation, interactive question/PTY workflows, hooks, MCP long-lived GET/reconnect, autonomous task plans, subagents, the full provider matrix/cost accounting, authenticated Web/API/Desktop clients, and OS-level sandboxing. The file and network checks are defense-in-depth, not an OS sandbox or a guarantee against hostile concurrent processes or compromised public services. See [docs/MISSION_PLAN.md](docs/MISSION_PLAN.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md), and [docs/ROADMAP.md](docs/ROADMAP.md).

## Install and test

Python 3.11+ is required; the runtime currently has no mandatory third-party dependencies.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
python -m unittest discover -s tests -v
```

The canonical entry point is `efficientagent`; `nexuscode` remains an alias during migration.

## Configuration

Set credentials only in the environment, never in prompts, source control, or TOML:

```sh
export NVIDIA_API_KEY='…'
# Optional: required only for the built-in Brave web-search provider.
export BRAVE_SEARCH_API_KEY='…'
```

Create `.efficientagent/config.toml`:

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

# Optional stdio MCP server (started only after interactive approval).
[mcp_servers.local_tools]
command = ["python3", "-m", "your_mcp_server"]
cwd = "."
timeout_seconds = 30
# Map child-visible names to host environment variable names, not secret values.
env_vars = { API_TOKEN = "LOCAL_MCP_API_TOKEN" }

# Alternative HTTP MCP server (cleartext HTTP is allowed only for loopback).
# [mcp_servers.local_http]
# transport = "http"
# url = "http://127.0.0.1:9000/mcp"
# headers_env = { Authorization = "LOCAL_MCP_AUTH_HEADER" }
```

If `.efficientagent/config.toml` is absent, an existing `.nexuscode/config.toml` is read for migration. New projects should use `.efficientagent`. `EFFICIENTAGENT_BASE_URL`, `EFFICIENTAGENT_MODEL`, `EFFICIENTAGENT_API_KEY_ENV`, and `EFFICIENTAGENT_API_KEY` are the canonical environment names; selected `NEXUSCODE_*` names are retained as fallback compatibility.

The provider model ID is endpoint-specific; configure it from the provider's current model catalog. Scheduler budgets count logical model requests; provider retries may add HTTP attempts, so use `max_retries = 0` when strict attempt limits matter. MCP connections, remote tool calls, resource reads, and prompt retrieval require approval. MCP HTTP requires HTTPS except for loopback, blocks redirects, and currently supports synchronous POST JSON/SSE—not long-lived GET streams or reconnect recovery.

`web_search` uses the `brave` provider by default and reads its credential only from `BRAVE_SEARCH_API_KEY`; without it, configure a custom `WebSearchProvider` through `ToolEngine` or web search returns a configuration error. `http_fetch` connects directly (it does not use environment proxy settings), defaults to public DNS destinations and TCP ports 80/443, blocks credential-like URL query keys and HTTPS-to-HTTP redirects, and requires approval before POST or cross-origin redirect requests. MIME allowlists are text/JSON/XML only; compressed responses are rejected rather than decompressed. The response body is raw UTF-8-decoded text (including raw HTML, if returned) and is untrusted data, not executable markup. OS DNS resolution uses the host resolver and cannot be forcibly interrupted by Python's socket timeout; network connect/transfer, retries, and redirects use bounded deadlines, excluding time spent waiting for explicit cross-origin approval. No live Brave/Search API request has been validated in this environment.

## CLI

```sh
efficientagent --project . run "Inspect the project and propose a small improvement"
efficientagent --project . sessions
efficientagent --project . resume SESSION_ID
efficientagent --project . skills
efficientagent --project . mcp
```

Writes, shell commands, MCP startup/calls/resource reads, HTTP POST requests, and cross-origin HTTP redirects require interactive approval. Direct public GET fetches and search calls can contact external services without an approval prompt; search queries are sent to the configured provider. Use `--no-approve` to deny approval-gated operations in non-interactive automation. This approval model is not an OS sandbox. The CLI is currently a task/session interface; interactive chat, cancellation controls, remote API, and UI clients remain planned.

## Development status

Core tests use `unittest`; public web adapters are covered by local mocks only, with no live Brave search, NIM/provider request, or third-party MCP interoperability run. Browser automation is being designed around a replaceable backend; see the environment audit for the actual sandbox constraints and the remote-CDP fallback plan.
