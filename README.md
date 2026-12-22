# EfficientAgent

EfficientAgent is an independent, modular AI coding-agent runtime. It is being developed in verified phases; this repository contains a runnable core, not a claim that every Codex- or Claude Code-style capability is complete. It is based on public interfaces and documentation, not proprietary implementations.

The canonical Python package and CLI are `efficientagent`. The former `nexuscode` Python namespace, CLI entry point, `.nexuscode` state/config location, and `NEXUSCODE_*` environment variables remain available as migration compatibility paths.

## Implemented today

Covered by the automated test suite (primarily local fixtures; live external compatibility is stated separately):

- Provider-neutral, resumable multi-step `AgentRuntime`, OpenAI-compatible HTTP provider, and public provider/runtime factories (usable with NVIDIA NIM endpoints when the selected model supports tool calling). The transport-neutral `RuntimeAPI` manages asynchronous tasks, cancellation, approvals, user interactions, event replay, sessions, and usage.
- Batched tool calls, task/process model-call budgets, cross-task exact in-flight deduplication, bounded per-provider/model queues, adaptive concurrency, request pacing, retry jitter, `Retry-After` handling, provider rate-limit headers, latency/queue/throughput metrics, and provider-reported token usage.
- Task-focused tool schemas: the Agent starts with a small coding toolset and can call `discover_tools` to load additional built-in/MCP definitions on demand. Older tool outputs are compacted in request context; context has character/token caps and recent results are preserved.
- SQLite session checkpoints/resume, persisted user questions/answers, audit/progress events, a durable model-request ledger, and conservative non-replay of ambiguous requests and interrupted side effects.
- Workspace-confined file listing, bounded text/name search, and file read/write/edit/unified-patch/delete/move/directory tools. Mutations require approval; replacements use SHA-256 preconditions, atomic updates, and a private bounded before-image journal with conflict-checked rollback. The default file and rollback snapshot limit is 1 MB.
- Approval-gated one-shot argv execution and managed background processes with optional POSIX PTYs. Timeouts, process-group cleanup, bounded stdout/stderr rings, environment credential filtering, reconnectable session records, and explicit user approval for start/write/stop are implemented.
- Replaceable browser backend contract and local CDP implementation with loopback-only DevTools endpoints, per-request public-URL interception, ownership/state persistence, bounded extraction/screenshots, untrusted page-data notices, and approval gates for state-changing actions. CDP protocol tests use a mock; no real browser is installed here.
- Public web search through a replaceable provider interface (Brave adapter included) and bounded `http_fetch` for GET/POST. The standard-library HTTP client validates redirects, pins public IPs, blocks private/special-use destinations and nonstandard ports, bounds MIME/size/time/retry, and labels returned content untrusted. POST and cross-origin redirects require approval.
- Safe, selective Claude `SKILL.md` discovery/loading and bounded asset reads; root/ancestor `AGENTS.md` and `CLAUDE.md` guidance with deterministic precedence and context-budget checks.
- MCP stdio and Streamable HTTP (JSON/SSE POST plus optional long-lived GET/SSE), negotiated protocol versions, session headers, replay via `Last-Event-ID`, correlated progress and cancellation notifications, and approved tool/resource/prompt operations. HTTP endpoints are DNS-pinned after public-address validation; redirects are not followed.
- CLI commands for task/session usage, event/scheduler metrics, pending user questions, and managed terminal list/start/read/write/resize/stop.

Still incomplete: a durable structured planner, Git inspection/change operations, true subagent orchestration with conflict isolation, a broader provider matrix (including Anthropic-native), lifecycle hooks, Web/Desktop clients, per-user multi-project authorization, and OS-level sandboxing. The filesystem/network/process checks are defense-in-depth, not an OS sandbox or a guarantee against hostile concurrent processes or compromised public services. Real-browser and third-party MCP/provider interoperability remain unverified. See [docs/MISSION_PLAN.md](docs/MISSION_PLAN.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md), and [docs/ROADMAP.md](docs/ROADMAP.md).

## Install and test

Python 3.11+ is required; the runtime has no mandatory third-party dependencies. The optional authenticated HTTP transport uses FastAPI and Uvicorn.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
# Optional: install the authenticated FastAPI/Uvicorn transport.
python -m pip install -e '.[api]'
python -m unittest discover -s tests -v
```

The canonical entry point is `efficientagent`; `nexuscode` remains an alias during migration.

## Authenticated API

`RuntimeAPI` is transport-neutral and is available from `create_runtime`. The optional FastAPI transport provides task creation/resume/status/cancel, approval responses, interaction answers, provider/session summaries, and replayable task events over SSE. To serve it, install `efficientagent[api]` and configure a provider in `.efficientagent/config.toml`:

```python
import os
from pathlib import Path

from efficientagent.api_server import run_api_server
from efficientagent.config import load_config
from efficientagent.factory import create_runtime

project = Path(".").resolve()
bundle = create_runtime(project, load_config(project))
try:
    run_api_server(
        bundle.api,
        token=os.environ["EFFICIENTAGENT_API_TOKEN"],
        host="127.0.0.1",
    )
finally:
    bundle.close()
```

The bearer token must be 32–4096 characters and should be stored only in the environment or a secret manager. Authentication is checked before request bodies are buffered, and each body is limited to 1,000,000 bytes. The default loopback binding uses HTTP; any non-loopback binding is refused without both a bearer token and TLS certificate/key. One `RuntimeBundle` is scoped to one project workspace; multi-user identity, per-user project authorization, Web UI, and Desktop clients are not included.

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
max_concurrency = 4              # adaptive window starts at 1 and grows after successes
adaptive_concurrency = true
adaptive_success_threshold = 4
max_pending_requests = 32
queue_timeout_seconds = 120
min_call_interval_seconds = 0.2 # optional provider/model pacing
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

The provider model ID is endpoint-specific; configure it from the provider's current model catalog. Scheduler budgets count logical model requests; bounded provider retries may add HTTP attempts. The scheduler uses additive concurrency increase/multiplicative decrease, a bounded queue, exact in-flight deduplication, and request pacing. OpenAI-compatible retries honor numeric or HTTP-date `Retry-After` values within a bounded policy, use jittered backoff otherwise, and feed 429/overload feedback to the active scheduler. Rate-limit headers and request IDs are exposed in bounded local metrics. These behaviors are tested with local fixtures; no live NIM response or NIM queue-time improvement is claimed. Inspect persisted events with `efficientagent --project . events SESSION_ID`.

MCP connections, remote tool calls, resource reads, and prompt retrieval require approval. MCP HTTP requires HTTPS except for loopback, blocks redirects, resolves and pins public IP addresses, supports JSON/SSE POST responses and an optional long-lived GET/SSE stream, and replays from the last SSE event ID after disconnects. Progress is correlated to the active request; task cancellation sends `notifications/cancelled` without automatically killing the server connection. Expired HTTP sessions and uncertain side effects are not silently replayed. The runtime does not claim full MCP interoperability; no third-party MCP endpoint has been validated.

`web_search` uses the `brave` provider by default and reads its credential only from `BRAVE_SEARCH_API_KEY`; without it, configure a custom `WebSearchProvider` through `ToolEngine` or web search returns a configuration error. `http_fetch` connects directly (it does not use environment proxy settings), defaults to public DNS destinations and TCP ports 80/443, blocks credential-like URL query keys and HTTPS-to-HTTP redirects, and requires approval before POST or cross-origin redirect requests. MIME allowlists are text/JSON/XML only; compressed responses are rejected rather than decompressed. The response body is raw UTF-8-decoded text (including raw HTML, if returned) and is untrusted data, not executable markup. OS DNS resolution uses the host resolver and cannot be forcibly interrupted by Python's socket timeout; network connect/transfer, retries, and redirects use bounded deadlines, excluding time spent waiting for explicit cross-origin approval. No live Brave/Search API request has been validated in this environment.

Browser tools use `EFFICIENTAGENT_CDP_ENDPOINT` (default `http://127.0.0.1:9222`) and require a locally reachable CDP-enabled Chromium/Chrome instance. The backend rejects non-loopback CDP endpoints; remote devices should be exposed through an explicit adb/SSH tunnel bound to loopback. Keep the CDP port private: it grants browser-control authority. HTTP(S) page/subresource requests are intercepted and allowed only after public DNS/IP/port validation; private/special-use destinations fail closed. State-changing clicks, form submissions, typing, and sensitive workflow URLs require approval. Page text, links, DOM values, screenshots, and terminal output are untrusted data. Local mock CDP tests pass, but real browser interoperability has not been tested.

`run_command` never invokes a shell itself, but an approved argv can explicitly launch a shell or another arbitrary program and runs with the current OS account. Managed `terminal_start` sessions are POSIX-only, live under a private Unix socket directory, have a 1-hour maximum lifetime and bounded output buffers, and are persisted with their owning Agent session. PTY output merges stdout/stderr; pipe mode tracks them separately. Credential-like environment variable names are removed and common command/header/URL secrets are redacted from approval prompts, but this is not a general secret scrubber or OS sandbox. After process exit the local supervisor remains available for up to five idle minutes for status/output inspection; `terminal-stop` closes it immediately.

## CLI

```sh
efficientagent --project . run "Inspect the project and propose a small improvement"
efficientagent --project . sessions
efficientagent --project . events SESSION_ID
efficientagent --project . resume SESSION_ID
efficientagent --project . skills
efficientagent --project . mcp
efficientagent --project . interactions
efficientagent --project . respond INTERACTION_ID --text "Use Python 3.11"
efficientagent --project . terminal-start --timeout-seconds 1800 -- python3 -m http.server 8000
efficientagent --project . terminals
efficientagent --project . terminal-read TERMINAL_ID
efficientagent --project . terminal-stop TERMINAL_ID
```

Workspace writes, argv command execution, managed terminal start/write/stop, sensitive browser actions, MCP startup/calls/resource reads, HTTP POST requests, and cross-origin HTTP redirects require explicit approval. Direct public GET fetches and search calls can contact external services without an approval prompt; search queries are sent to the configured provider. Use `--no-approve` to deny approval-gated operations in non-interactive automation. This approval model is not an OS sandbox. Persistent `ask_user` questions pause the Agent; answer with `respond` to continue the same saved session. CLI progress and scheduler snapshots are persisted and readable with `events`; the Runtime API additionally supports task cancellation and replayable SSE events. Durable planning, Git operations, and UI clients remain planned.

## Development status

Core tests use `unittest`; public web adapters, scheduler retries, managed terminals, and CDP framing are covered by local fixtures only. There is no live Brave/NIM/provider request, real-browser smoke test, third-party MCP interoperability run, Termux/Android validation, or measured NIM queue latency claim. Browser/terminal functionality requires the local environments described above.
