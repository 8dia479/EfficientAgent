# EfficientAgent — Architecture and feasibility

**Status:** verified core baseline; the autonomous-development mission is in progress. Interfaces remain Python 3.11 / standard-library compatible unless an optional adapter is explicitly enabled. This document distinguishes implemented behavior from planned work.

The canonical import package is `efficientagent`; the old `nexuscode` namespace and CLI remain compatibility shims. New project state/configuration uses `.efficientagent/`. Existing `.nexuscode/` state/configuration is still read where available so the rename does not discard user sessions.

## 1. Feasibility and constraints

The core runtime, JSON-RPC framing, SQLite persistence, filesystem tools, subprocess supervision, and an OpenAI-compatible HTTP client can all be implemented with Python's standard library. This avoids mandatory dependency installation and keeps the CLI usable in constrained environments. Optional UI frameworks are isolated behind interfaces.

No provider credentials were available during the initial build, so external API behavior is not claimed as live-verified. Provider serialization and failure behavior are tested locally; a separately configured endpoint must be smoke-tested before deployment. NVIDIA NIM is compatible through the provider configuration when the chosen NIM model supports the requested tool-calling format. That model-specific capability must be verified per deployment.

MCP stdio and synchronous HTTP POST with JSON/SSE responses are implemented and locally tested. Long-lived HTTP GET event streams/reconnect, multi-user web authentication, OS-level sandboxing, and desktop packaging are materially larger security and integration tasks and remain explicitly staged below.

## 2. Component architecture

```text
CLI / future Desktop / future Web API
                    │
                    ▼
       AgentRuntime (task/session state machine)
          │          │             │
          │          │             └── ContextManager (budgets, stale-result compaction)
          │          └── ToolEngine ── permission gate ── files/process/web/browser/MCP tools
          └── ModelScheduler ── bounded provider/model lanes ── Provider protocol
                    │                                  └── OpenAI-compatible HTTP adapter
                    └── SessionStore (SQLite checkpoints, events, tool/interactions/terminal records)

SkillManager: discovers lightweight metadata; loads only selected SKILL.md content.
MCPManager: approved stdio/HTTP lifecycle; discovers/registers namespaced tools and exposes resource/prompt operations.
Future extension boundary: long-lived HTTP event streams / SubagentScheduler / authenticated API.
```

The UI is a client of the same runtime; it must not implement its own agent loop. Model calls remain sequential within a task by default. Tool calls within one model response are executed as one batch; read-only calls may run concurrently, while batches containing mutations run in order.

The scheduler partitions work into provider/model lanes, limits pending leaders, coalesces exact in-flight requests across task IDs, and tracks queue wait, latency percentiles, throughput, failures, retries, and reported tokens. Adaptive lanes start at one active request, increase by one after a configurable success window, and halve on overload. The OpenAI-compatible adapter performs bounded retry with jitter, parses numeric/date `Retry-After`, and reports request/rate-limit headers when available. This is local behavior only: NIM-specific queue headers and improved end-to-end completion latency have not been verified against a live endpoint.

## 3. Module contracts (stages 1–2)

| Module | Contract | Invariant |
|---|---|---|
| `models` | `Message`, `ToolCall`, `ToolDefinition`, `ModelRequest`, `ModelResponse`, `Usage` | Provider-independent typed data; tool arguments are JSON objects. |
| `providers.base` | `LLMProvider.complete(ModelRequest) -> ModelResponse` | Provider implementations do not own task/session state. |
| `providers.openai_compatible` | HTTP serialization/parsing for chat completions and tool calls | API keys come only from an environment variable; errors never echo the secret. |
| `scheduler` | `ModelScheduler.complete(task_id, request, on_submitted=...)` | Enforces per-task/process budgets, exact cross-task in-flight dedupe, bounded per-provider/model queues, request pacing, additive-increase/multiplicative-decrease concurrency, Retry-After cooldown, and bounded latency/queue/usage telemetry; it calls submission hooks before provider I/O and never caches completed generations. |
| `tools` | register definitions; validate argument schemas; `execute_batch(calls)` | Common JSON Schema constraints are checked before a handler runs. Only task-focused core schemas are sent initially; `discover_tools` adds selected built-in/MCP definitions on a later model call. File mutations stay inside the workspace, block private/secret paths and symlink components, require explicit approval, and are recorded in a bounded before-image journal. External content is labeled untrusted. |
| `terminal` | bounded one-shot argv and persisted managed process/PTY sessions | No shell is invoked implicitly. Managed commands require approval; POSIX supervisor owns process groups, timeouts, bounded output rings, private Unix sockets, and persisted session state. PTY output is merged; pipe streams are separate. This is not an OS sandbox. |
| `browser` | replaceable `BrowserBackend`; local CDP implementation | CDP endpoint is loopback-only, owned targets are persisted, every HTTP(S) request is intercepted and public-address checked, and content is untrusted. Sensitive navigation/actions require approval; real browser behavior remains unverified here. |
| `interactions` | persistent `ask_user` requests and typed answers | A pending question is a batch barrier; the runtime saves `waiting_for_user` and makes no further model/tool call until a stored answer is submitted, then resumes the original tool call. |
| `web` | `WebSearchProvider`, Brave adapter, `SafeHttpClient` | Search provider adapters are replaceable. Direct HTTP(S) uses DNS validation/pinning, public-address and port restrictions, bounded response/MIME handling, manual redirect checks, and an in-memory opt-in GET cache. |
| `context` | prepare/prune messages and tool schemas; load project guidance; estimate input tokens | Compression is deterministic, Unicode-aware heuristic budgeting includes tool schemas, and tool-call/result structure remains intact. |
| `storage` | create/load checkpoints, model-request and tool-run ledgers, interactions, terminal sessions, events | Model requests and responses are durably journaled; a pending request can be retried, but submitted requests with unknown outcomes require review. A pending non-read-only operation is never silently replayed after a crash. |
| `agent` | `run(task)` / `resume(session_id)` | One model response can trigger many tool executions; a new model call occurs only after the batch result is appended. Resume restores a durably completed model response, retries only requests known not to have been submitted, and pauses ambiguous submissions for review. Pending `ask_user` calls stop the whole batch and resume only after persisted response. |
| `skills` | discover metadata and load selected skill/dependencies | Skill bodies are not inserted into every prompt; no skill script is executed implicitly. |
| `mcp` | `MCPManager.register/unregister`; stdio and HTTP POST JSON/SSE discovery plus tool/resource/prompt calls | Connection and each remote operation require approval; external HTTP must use HTTPS; untrusted `readOnlyHint` never grants permission. |

## 4. Call and persistence flow

1. Create a session with a stable UUID; persist system/task messages and mark it running.
2. Prepare a bounded context, persist a `pending` model-request record with a SHA-256 fingerprint, then submit through the scheduler. The scheduler durably marks it `submitted` before provider I/O.
3. Persist the response and post-call usage/call-count checkpoint in the ledger before updating session messages or executing tools.
4. If it contains N tool calls, register all N calls in the tool-run ledger, execute the batch, append N tool-result messages, then checkpoint.
5. Make the next model call only after the complete batch is represented in state.
6. On resume, a pending request (known not submitted) can be retried, a durably completed response is restored without another provider call, and an interrupted/submitted request with no saved response becomes `needs_review` rather than being replayed. Completed tool results are reused; interrupted read-only calls may be retried, while interrupted writes/commands are reported for inspection and are not replayed automatically.

The model ledger narrows but cannot eliminate the uncertainty window at the remote provider boundary. A crash after the provider accepts a request but before its response is durably committed is reported for manual review; the runtime does not claim exactly-once provider execution or automatically retry that ambiguous request.

The scheduler only deduplicates identical requests while they are in flight. It deliberately does not return stale/cached model generations. Tool execution deduplication is limited to exact duplicate calls in a single batch. Filesystem-derived cache entries must be keyed by content/version fingerprints before persistent reuse is introduced.

## 5. Optimization policy

- **Batching:** execute every tool call emitted by a response before requesting further model judgment.
- **Prompt size:** cap tool output; deduplicate project guidance; proactively compact older tool observations to a bounded head/tail while preserving the two newest results and all message/tool-call structure.
- **Tool schemas:** expose a coding-focused base set and a small `discover_tools` meta-tool; selected additional schemas are enabled on the following model request. MCP/plugin tools are discovered rather than sent unconditionally. This is deterministic keyword selection, not a semantic capability guarantee.
- **Context:** approximate token estimates are a budgeting aid, not provider billing truth; use provider-reported usage when present. Every model request records estimated input tokens and scheduler telemetry; CLI events persist scheduler snapshots.
- **Caching:** no cross-session model-output cache in stage 1. Session tool results are reusable only within the same execution ledger. Future file-result caching must include content hashes and configuration versions.
- **Call reduction:** no extra model call for planning is imposed. The selected model may plan and return multiple tool calls in a single response. Additional calls are allowed when the model needs new observations. Scheduler budgets count logical generation requests; provider retries can make additional HTTP attempts. CLI scheduler snapshots persist retry totals at each model response, but provider cost and per-attempt traces are not stored.
- **NIM queueing:** tool calls can be concurrent locally, but model calls within a task remain serialized by default; unbounded parallel model requests are explicitly avoided.

## 6. Security model and known limitations

Stages 1–2 provide project-root path checks, block `.git`, private agent state, and common secret-like paths through built-in file tools, cap file/search/output sizes and command timeouts, and deny mutations and commands without approval. File replacement uses SHA-256 preconditions for existing targets, a same-directory atomic update, and a private before-image journal under `.efficientagent/changes/`; default individual file/snapshot bounds are 1 MB. New files use an exclusive create path, directories are created explicitly, and rollback checks current content and file identity before restoring. File moves use a no-overwrite hard link and therefore do not support cross-filesystem moves. MCP schemas are validated by the same ToolEngine before registered handlers run; connection, every remote tool call, and resource/prompt reads still require explicit approval. Provider/MCP secrets stay out of TOML (MCP child environment values are referenced by variable name).

The public-web client makes direct connections without environment proxies, allows standard ports 80/443 by default, rejects special-use hostnames/query keys, resolves all destination addresses and rejects a host if any answer is non-global, then connects to one of the pinned addresses to avoid DNS-rebinding between validation and connect. Redirects are followed manually with per-hop validation; HTTPS downgrades are blocked, cross-origin hops require approval, sensitive headers are stripped, and POST is approval-gated without automatic retry. Responses are bounded, compression is rejected, and only allowlisted text/JSON/XML MIME types are returned. GET results can be cached only when explicitly requested, without sensitive headers, redirects, `no-cache`/`no-store`, or `Vary: *`. Search/fetched page content is serialized as untrusted external data; no HTML/script is executed. Search queries leave the process for the configured provider. Python cannot interrupt the platform's synchronous DNS resolver, so its own socket deadline does not bound that lookup; connect/transfer and retry/redirect work are bounded after resolution, excluding time spent waiting for explicit cross-origin approval. These checks are defense-in-depth, not a general-purpose network sandbox, and no live third-party search API has been verified.

Browser CDP is restricted to loopback HTTP/WebSocket endpoints; remote Android/Linux browser access must use a separately secured local adb/SSH tunnel. Fetch interception validates each HTTP(S) subresource URL against public DNS/IP/port policy and fails closed for private destinations, while `data:`, `blob:`, and `about:` are allowed as browser-local resources. CDP is browser-control authority and must not be exposed on an untrusted interface. Sensitive navigation, form/click actions, and typing are approval-gated; page/DOM/link/screenshot data remains untrusted. The mock CDP tests do not prove interoperability with Chrome/Chromium.

Managed terminal sessions are POSIX-only. A small supervisor process owns a process group, PTY or pipe streams, timeout, private Unix socket, and bounded ring buffers; stop closes the supervisor, while completed processes remain inspectable for a bounded idle period. Environment variable names containing common credential markers are removed, and known command/header/URL secret patterns are redacted from approval summaries. These filters are incomplete by design; do not pass secrets to commands unless necessary. A command can explicitly launch a shell and still has the user's OS privileges.

File path checks reject traversal and static symlink components, and regular-file reads use `O_NOFOLLOW` where the platform provides it. Parent-path checks are still path-based and have not been adversarially verified against a hostile concurrent process. These measures are defense-in-depth, **not** an OS sandbox. An approved command or MCP process executes with the user's OS account and may still access resources outside the project. The CLI's approval prompt is a human gate, not a process isolation boundary. Production deployment needs a restricted container/namespace or equivalent, resource limits, secret isolation, audit policy, and adversarial testing.

Project instruction files, tool output, and skill content can contain prompt injection. The runtime labels these as project data and keeps permission checks outside the model. A prompt cannot grant itself filesystem or process permission. MCP servers will be treated as executable third-party code and require explicit registration and per-tool permission.

The future web service must bind/authenticate intentionally, use secure session handling, CSRF/origin controls where cookies are used, enforce per-user project authorization, and never expose unauthenticated arbitrary shell access. A local-only prototype is not a production multi-user service.

## 7. Extension strategy

- Provider adapter protocol remains independent of task state. Provider settings include endpoint, model, context/output limits, timeout/retry and caller-controlled pacing.
- Tools are registered through `ToolEngine`, with JSON schemas, read-only classification, and permission mode. MCP stdio/HTTP tools use the same registry and are conservatively treated as side-effecting. HTTP supports POST JSON/SSE request responses and session headers; long-lived GET streams and reconnect recovery remain planned.
- Public search adapters implement `WebSearchProvider`; the default Brave adapter reads its API key from the environment. `SafeHttpClient` is independently injectable for tests or a more restrictive deployment, and callers can register/replace provider implementations.
- Skills are instruction bundles with metadata, dependencies and permissions. Executable skill hooks require a separate sandbox and are not implied by `SKILL.md` support.
- Subagents share a scheduler/budget ledger and receive isolated contexts. On NIM-like queued providers, their model requests are prioritized/serialized rather than blindly fanned out.
- CLI, Desktop, and Web clients call the same `AgentRuntime` API and receive events; UI-specific code is not permitted in the runtime.
