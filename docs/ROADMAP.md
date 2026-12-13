# EfficientAgent roadmap

A phase is complete only when working code, tests and matching docs exist. Mock/local tests are not live-provider, live-browser, production-security or third-party interoperability evidence. See [MISSION_PLAN.md](MISSION_PLAN.md) for the initial inventory and environment decision.

## Phase 1 — repository and identity (complete)

- [x] Confirm current branch, local/remote HEAD and source inventory.
- [x] Record capability gaps and the nine-phase implementation plan.
- [x] Make `efficientagent` the canonical Python package, installed project and CLI.
- [x] Preserve the former `nexuscode` import/CLI, config, state and Skills paths as compatibility fallbacks.
- [x] Run existing tests plus identity/migration tests; build/install and CLI smoke checks.

## Phase 2 — ToolEngine and interactive tools (in progress)

- [x] Bounded JSON Schema argument validation shared by built-in and registered MCP tools (common object/array/string/numeric constraints, local references, combinators, and fail-closed handling of malformed arguments).
- [x] Filesystem tools: edit/delete/name search/patch/move/mkdir; hash preconditions/conflict handling, bounded files and before-images, atomic replacement, approval, private recoverable change history/rollback.
- [x] SSRF-resistant `http_fetch` with GET/POST, bounded MIME/size/deadline/retry/cache controls, DNS-pinned public destinations, manual redirects, POST/cross-origin approval, and local adversarial tests.
- [x] Replaceable `web_search` providers (Brave adapter by default), sourced result URLs, environment-only API credentials, and explicit untrusted-result boundaries; provider behavior is mock-tested, not live-verified.
- [ ] Replaceable browser backend; remote-CDP target, mock protocol tests, gated state-changing actions; live browser remains unverified here.
- [ ] `ask_user` request/answer persistence without model polling.
- [ ] Managed background commands and optional PTY (`terminal_start/write/read/resize/stop`) with process cleanup and separate output streams.

## Phase 3 — Skills, hooks and MCP completion

- [ ] YAML-compatible Skill metadata, version/permission enforcement, automatic selection and token-cost tracking.
- [ ] Bounded, non-recursive lifecycle hooks with approvals and audit results.
- [ ] MCP Streamable HTTP GET/SSE, cancellation/progress, session reconnect and error recovery.
- [ ] Server-specific MCP policies and third-party interoperability fixtures; live tests only when a real external endpoint is available.

## Phase 4 — Codex-style workflow

- [ ] Durable plans/subtasks, progress, retries, cancellation and task budgets.
- [ ] Diff/patch history, Git status/diff/branch/commit tools and review before risky Git changes.
- [ ] Code review for bugs, regressions, security and test gaps.
- [ ] Shared-budget subagents with isolated contexts, bounded concurrency, file reservations and conflict resolution.

## Phase 5 — Claude Code-style workflow

- [ ] Parent/project/user `CLAUDE.md` and `AGENTS.md` hierarchy, precedence and deduplication under context budgets.
- [ ] Interactive planning, tool approval, follow-up questions and resume, all on the shared runtime.
- [ ] Skills, hooks and project understanding integrated with enforced permissions.

## Phase 6 — provider and efficiency systems

- [ ] Capability-based adapters for OpenAI-compatible APIs, Anthropic, NIM, OpenRouter and local compatible servers.
- [ ] Streaming, rate-limit telemetry, retry/fallback policies and token/context capabilities.
- [ ] Durable provider usage, cost estimates, cache-hit metrics, completion/tool-result caching and invalidation.
- [ ] Measured token/call savings without quality regressions; maintain conservative sequential model scheduling by default.

## Phase 7 — API and interfaces

- [ ] Authenticated local API with Session/Message/Task/Tool/Approval/Provider/Skill/MCP/Event operations.
- [ ] Web UI using the shared runtime, with project authorization, diff/approval/event/usage views.
- [ ] Desktop client uses the same runtime; no duplicate agent loop.
- [ ] No unauthenticated non-loopback exposure; test authentication and authorization boundaries.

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
- Current full suite: 77 `unittest` cases pass, including ToolEngine schema validation, bounded file changes/rollback, local SSRF/redirect/MIME/cache/deadline tests, IPv4/IPv6 policy, pinned Host/TLS identity, provider HTTP failure/size bounds, provider injection, untrusted web-result boundaries, and MCP registration through the shared validator. Ruff, `compileall`, `pip check`, and `git diff --check` pass. The web adapters are mock/local tested only; no live Brave search request is claimed. Python's synchronous host DNS resolver cannot be interrupted by the configured socket deadline. Phase 2 remains in progress: browser, ask-user, and managed terminal/PTY work is not yet complete.
- No live NIM/OpenAI/Anthropic request or third-party MCP server has been validated; current MCP HTTP supports synchronous POST JSON/SSE, not long-lived GET/reconnect.
- The worker is Linux x86_64, not Android/Termux, and has no installed browser binary. CDP remote browser support will be local-mock-tested first; real browser operation remains unverified.
- No Web/Desktop API exists yet; no OS-level sandbox is provided. Authentication is mandatory before any future non-loopback service is exposed.
