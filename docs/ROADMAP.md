# NexusCode — staged roadmap

Status is intentionally conservative. **Done** means code exists and the listed local tests pass; it does not imply live provider or production security validation.

## Stage 0 — environment, architecture, feasibility

- [x] Inspect OS, Python/Node, available tools, package installation constraints, and repository state.
- [x] Establish module contracts, security assumptions, optimization policy, dependency strategy, and risk boundaries in `ARCHITECTURE.md`.
- [x] Record staged implementation and validation plan here.

## Stage 1 — minimal verified runtime (locally complete)

- [x] Typed provider contract and OpenAI-compatible HTTP adapter, including configurable NIM-compatible endpoints.
- [x] Agent loop with multi-tool batching, SQLite checkpoints, resume, and interrupted-side-effect handling.
- [x] Call-budget/in-flight deduplication scheduler, context pruning, approximate and provider-reported token accounting.
- [x] Permission-gated workspace tools and command-based CLI; output and execution time are bounded.
- [x] Selective SKILL.md discovery/loading and root-level AGENTS.md / CLAUDE.md compatibility.
- [x] Standard-library unit tests, compile check, editable install, CLI entry-point/session/skills smoke tests.
- [ ] Optional live-provider smoke test; no provider credentials/model were supplied, so this remains unverified.

## Stage 2 — extension runtime (in progress)

- [x] MCP stdio lifecycle, paginated discovery, registration/unregistration, resources/prompts and per-server/tool permissions.
- [x] MCP HTTP POST JSON/SSE responses, session/protocol headers, auth-by-environment reference, and redirect/TLS checks (local fixture only).
- [ ] Long-lived HTTP GET event streams, reconnect/session recovery, and third-party server interoperability.
- [ ] Rich skill metadata/versioning/composition and safe custom-command mapping.
- [ ] Hook lifecycle, permission policy rules and auditable event log.
- [ ] Provider-specific rate limits/retry telemetry, prompt-cache hints, and persistent usage accounting.

## Stage 3 — autonomous coding workflow

- [ ] Stronger project/repository analysis, diff-aware edits, review/debug/test recovery.
- [ ] Git status/diff/branch safety policies and task checkpoints for long-running work.
- [ ] File-context fingerprints, reusable result cache with content/config invalidation.
- [ ] Subagent roles (research/coding/testing/review/debugging), isolated contexts and shared call budget.
- [ ] Priority scheduler and bounded, provider-aware agent concurrency.
- [ ] OS-level sandbox option and explicit risk validation.

## Stage 4 — user interfaces

- [ ] Authenticated local Web UI/API sharing the same runtime, with project authorization and live event stream.
- [ ] Desktop client sharing the runtime API; assess available packaging/display dependencies.
- [ ] CLI session/provider/MCP/skill management, usage report and resume ergonomics.
- [ ] UI/API integration and security tests; never claim external exposure safe without auth tests.

## Stage 5 — compatibility, hardening, release

- [ ] Provider matrix: NVIDIA NIM, OpenAI, Anthropic, OpenRouter, generic OpenAI-compatible, local server.
- [ ] AGENTS.md / CLAUDE.md / skill compatibility fixtures and documented deviations.
- [ ] Threat modeling, fuzz/error tests, interruption testing, migration/versioning, packaging.
- [ ] Per-provider live contract tests, measured token/call reduction benchmarks, release checklist.

## Current validation caveats

- The initial sandbox has Python 3.11.2, no pytest/FastAPI/tkinter, and system pip is PEP-668-managed. Core tests use `unittest` and avoid third-party packages.
- No API credentials were supplied; live NIM/OpenAI/Anthropic requests are not validated by local unit tests.
- MCP stdio and HTTP are tested only against local fixtures; interoperability with third-party servers and long-lived GET event streams are not yet verified. Hooks, subagents, Desktop/Web UI, isolation sandbox, and production authentication remain unimplemented.
