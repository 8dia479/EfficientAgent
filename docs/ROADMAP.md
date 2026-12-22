# EfficientAgent roadmap

A phase is complete only when working code, tests and matching docs exist. Mock/local tests are not live-provider, live-browser, production-security or third-party interoperability evidence. See [MISSION_PLAN.md](MISSION_PLAN.md) for the initial inventory and environment decision.

## Phase 1 — repository and identity (complete)

- [x] Confirm current branch, local/remote HEAD and source inventory.
- [x] Record capability gaps and the nine-phase implementation plan.
- [x] Make `efficientagent` the canonical Python package, installed project and CLI.
- [x] Preserve the former `nexuscode` import/CLI, config, state and Skills paths as compatibility fallbacks.
- [x] Run existing tests plus identity/migration tests; build/install and CLI smoke checks.

## Phase 2 — ToolEngine and interactive tools (implemented; live browser unverified)

- [x] Bounded JSON Schema argument validation shared by built-in and registered MCP tools (common object/array/string/numeric constraints, local references, combinators, and fail-closed handling of malformed arguments).
- [x] Filesystem tools: edit/delete/name search/patch/move/mkdir; hash preconditions/conflict handling, bounded files and before-images, atomic replacement, approval, private recoverable change history/rollback.
- [x] SSRF-resistant `http_fetch` with GET/POST, bounded MIME/size/deadline/retry/cache controls, DNS-pinned public destinations, manual redirects, POST/cross-origin approval, and local adversarial tests.
- [x] Replaceable `web_search` providers (Brave adapter by default), sourced result URLs, environment-only API credentials, and explicit untrusted-result boundaries; provider behavior is mock-tested, not live-verified.
- [x] Replaceable browser backend with loopback CDP transport, Fetch interception/public URL policy, owned-target persistence, mock protocol tests, untrusted-content boundary, and approval-gated state-changing actions; real browser remains unverified here.
- [x] Persistent `ask_user` request/answer flow, choices/approval/cancel, CLI response, Agent batch barrier, and same-session resume without polling.
- [x] Managed background argv commands and optional POSIX PTY (`terminal_start/write/read/resize/stop`) with timeouts, process-group cleanup, bounded output, separate pipe streams, persisted state, CLI control, and explicit approvals.

## Phase 3 — Skills, hooks and MCP completion

- [x] Safe, bounded YAML-compatible Skill frontmatter parsing; selective body/asset loading; symlink/path/size checks; scripts are indexed for inspection and never executed implicitly.
- [ ] Skill permission/version enforcement, automatic selection/token-cost tracking, and bounded non-recursive lifecycle hooks with approvals and audit results.
- [x] MCP Streamable HTTP POST JSON/SSE plus optional long-lived GET/SSE, negotiated protocol versions, correlated progress, cancellation notifications, session headers and Last-Event-ID reconnect/replay; local fixtures cover both transports.
- [ ] Server-specific MCP policies and third-party interoperability fixtures; live tests only when a real external endpoint is available.

## Phase 4 — Codex-style workflow

- [ ] Durable structured plans/subtasks and retry graphs; task budgets and cancellation are available through the runtime API but are not yet modeled as planner state.
- [ ] Diff/patch history, Git status/diff/branch/commit tools and review before risky Git changes.
- [ ] Code review for bugs, regressions, security and test gaps.
- [ ] Shared-budget subagents with isolated contexts, bounded concurrency, file reservations and conflict resolution.

## Phase 5 — Claude Code-style workflow

- [x] Project/ancestor `AGENTS.md` and `CLAUDE.md` hierarchy, deterministic precedence, deduplication and bounded instruction loading; user-global instruction lookup remains future work.
- [x] Persistent `ask_user`, API approvals/interactions, task resume and cancellation use the shared runtime; interactive planning UX remains future work.
- [ ] Skill permission enforcement, automatic selection, hooks and full project-understanding workflows.

## Phase 6 — provider and efficiency systems

- [x] Provider/model-aware bounded inference lanes, cross-task in-flight deduplication, configurable pacing/queue limits, additive-increase/multiplicative-decrease concurrency, 429/5xx/connection retry handling, numeric/date `Retry-After`, jitter, rate-limit header capture, and local latency/queue/throughput/token metrics. No live NIM queue-latency gain is claimed.
- [x] Task-focused tool-schema selection with on-demand discovery, strict context budgets, proactive compaction of stale tool observations, approximate input estimates, and provider-reported usage accounting.
- [ ] Capability-based adapters for OpenAI-compatible APIs, Anthropic, NIM, OpenRouter and local compatible servers.
- [ ] Streaming, provider capability negotiation, fallback/multi-provider routing and token/context capability discovery.
- [ ] Durable provider usage, cost estimates, cache-hit metrics, completion/tool-result caching and invalidation.
- [ ] Measured token/call savings without quality regressions; maintain conservative sequential model scheduling by default.

## Phase 7 — API and interfaces

- [x] Optional authenticated local task API with create/resume/status/cancel, approvals, interactions, provider/session summaries, usage and replayable SSE events.
- [ ] API expansion for direct Message/Tool/Skill/MCP administration and per-user project authorization.
- [ ] Web UI using the shared runtime, with project authorization, diff/approval/event/usage views.
- [ ] Desktop client uses the same runtime; no duplicate agent loop.
- [x] Bearer authentication is mandatory; cleartext non-loopback binding is refused and the TLS/bind boundary has local tests. Multi-user authorization is not implemented.

## Phase 8 — integrated hardening

- [ ] Adversarial path/symlink/TOCTOU, SSRF/redirect, secret-leak, prompt-injection, loop, race and process-cleanup tests.
- [ ] Interruption/resume and cache-invalidation tests.
- [ ] Optional OS sandbox investigation/validation; human approval is not a sandbox.
- [ ] Browser/MCP/provider live contracts only where environment and credentials permit.

## Phase 9 — release readiness

- [ ] Compatibility/migration guides, install/upgrade testing, packaging and release checklist.
- [ ] Full integration/security suite and cost/performance benchmark evidence.
- [ ] Final acceptance matrix with each unsupported capability and its reason clearly stated.
- [ ] All implementation commits pushed to the active branch.

## Current validation caveats

- Phase 1 baseline: 42 `unittest` cases passed; Ruff format/lint, `compileall`, `pip check`, editable install, and canonical/legacy CLI smoke checks passed in `.venv`.
- Current full suite: **165 tests passed, plus 39 `unittest` subtests** with `.venv/bin/python -m pytest -q`. One Starlette deprecation warning is emitted because the installed TestClient integration still uses `httpx`. `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`, `compileall`, `pip check`, source-path CLI `--help`, and `git diff --check` pass. Local fixtures cover MCP stdio and HTTP, including long-lived GET/SSE, Last-Event-ID reconnect, correlated progress, and cancellation; API tests cover authentication and request-body limits. Browser, provider and web-adapter behavior is local/mock tested only.
- Local heuristic token probe: for the current built-in tool registry, a coding/read task selected 11 of 34 schemas, reducing the estimator from 3,312 to 942 input tokens (2,370 / 71.6%). In a separate synthetic context with three tool results, proactive stale-result compaction reduced estimated input from 4,048 to 2,995 tokens (1,053 / 26.0%) while preserving the two newest results. These are rough character-based estimates, not provider-reported/billed token counts or a quality evaluation.
- No live NIM/OpenAI/Anthropic request, NIM queue-latency benchmark, third-party MCP server, or real-browser smoke test has been run. Local MCP coverage does not establish third-party interoperability. Python's synchronous host DNS resolver cannot be forcibly interrupted by the socket deadline.
- The worker is Linux x86_64, not Android/Termux, and has no installed browser binary. Real CDP browser operation remains unverified. No Web/Desktop API or OS-level sandbox is provided; authentication is mandatory before any future non-loopback service is exposed.
