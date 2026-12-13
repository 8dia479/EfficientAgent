# EfficientAgent autonomous development mission

**Audit date:** 2026-12-13 UTC. **Branch:** `arena/67f5ac32-efficientagent`. **Remote:** verified at `9e5156a` before this phase; current Phase 1 changes are being validated before their own commit/push. Preserve the existing baseline; each increment is tested before commit/push.

## Repository inventory and current baseline

| Area | Existing implementation | Important gaps in the requested mission |
|---|---|---|
| Runtime/package | Canonical `src/efficientagent/`; provider-neutral `AgentRuntime`; CLI; SQLite sessions; `src/nexuscode/` migration shim | No GUI/API; task plan/work graph is not persisted. |
| Tools | `ToolEngine` has `read_file`, `write_file`, `list_files`, `search_text`, `run_command`; root confinement, sensitive-file checks, approval, output/time caps | Missing edit/delete/name search/patch/move/mkdir, schema validation, recoverable diff history, fetch/search/browser/question and managed terminals. |
| Network/MCP | OpenAI-compatible provider; MCP stdio and synchronous HTTP POST JSON/SSE; MCP tools share registry | No general fetch/search, long-lived MCP GET/reconnect/cancel/progress, provider-native Anthropic adapter, or live compatibility tests. |
| Skills/guidance | Selective `SKILL.md` metadata/body loading and dependencies; root `AGENTS.md`/`CLAUDE.md` | No hierarchical/global guidance precedence, auto-selection, enforced skill permissions, composition/version policy, or hooks. |
| Efficiency | Per-task/process call budgets, in-flight exact-request dedupe, tool-batch dedupe, read-only parallelism, token estimates and provider usage | No completed-result cache/invalidation, cost rates, durable per-provider/cache telemetry, subagent-specific quotas, or measured benchmark. |
| Safety/recovery | Approval gates, root checks, bounded operations, checkpoint/tool-run ledger; interrupted mutations are not replayed | No OS sandbox, comprehensive symlink/TOCTOU hardening, SSRF policy, hooks/subagent controls, authenticated remote UI. |
| Tests/docs | 42 `unittest` cases pass after Phase 1, local provider/MCP fixtures, README/architecture/roadmap/mission plan | No third-party MCP/provider or browser interoperability test; Ruff runs in the project venv, but no live browser exists here. |

## Browser environment assessment

The actual worker is Linux x86_64, Python 3.11.2, Node 22.22.3. It has no `TERMUX_*`/`ANDROID_*` environment, no Chromium/Chrome/Firefox executable, and no Playwright, Selenium, `websocket-client`, or `websockets` Python package. Node exposes its built-in `WebSocket` global. This is **not** a Termux or Android-device validation environment.

| Candidate | Dependency / compatibility | Decision |
|---|---|---|
| Playwright | Not installed; browser binaries are large and Android/Termux support cannot be assumed | Do not make it a core dependency or claim this environment supports it. |
| Android WebView | Requires an Android app and Java/Kotlin bridge; not available in this Linux worker | Keep as a possible future Desktop/Mobile adapter, not the current backend. |
| Local Chromium / lightweight browser | No browser executable present; native browser packages may not exist in Termux | Do not silently launch or install one. |
| Selenium | Not installed and still needs a compatible browser/driver | Not selected. |
| CDP remote browser | Public DevTools Protocol over HTTP + WebSocket; can be reached through a user-configured local or remote endpoint. Node 22 supplies WebSocket without an extra Python wheel | Selected replaceable backend target; implement safety/timeout and mock-protocol tests. Real browser execution remains unverified until a CDP endpoint is supplied. |
| Browser extension/native messaging | Needs a user-installed extension plus a local companion and origin/auth pairing | Later integration option; broader install/security surface. |

The browser design will expose a `BrowserBackend` interface and keep CDP transport optional/configurable. It will not claim browser operations work until a mock endpoint passes and a real configured CDP browser is separately smoke-tested. Remote browser endpoints must be explicitly configured and approved; page text and DOM content are untrusted input.

## Phase plan and acceptance checkpoints

1. **Foundation and repository identity (complete):** inventory, gap analysis, preserved tests, `EfficientAgent` package/CLI/config identity with compatibility aliases, and an honest mission plan. Imports through both package names, legacy config/state loading, both CLI aliases, all 42 tests, Ruff, compile checks, and dependency checks pass. Commit and push this phase before proceeding.
2. **Tool runtime:** validate tool JSON schemas; add bounded file search/edit/patch/delete/move/mkdir with approvals, precondition/conflict checks, atomic writes and reversible change records; then add separately tested fetch/search, user interaction, and managed process/PTY tools. Every network path needs SSRF/redirect/size/timeout defenses.
3. **Skills and MCP:** hierarchy/precedence and skill permission enforcement; bounded hooks; complete MCP Streamable HTTP GET/SSE, progress/cancel/session recovery and server-specific policy, with local fixtures first and external interoperability only when safely reachable.
4. **Codex-style workflow:** durable plans/subtasks, progress/retry state, Git status/diff/change review, commit/branch safety, and shared-budget subagents with file reservations/conflict handling.
5. **Claude-style workflow:** project/global `CLAUDE.md` precedence, automatic/selective Skills and interactive approval/question events, integrated with `AGENTS.md` without silent instruction conflicts.
6. **Provider and efficiency:** capability-based adapters (OpenAI-compatible, Anthropic, NIM, OpenRouter, vLLM/Ollama-compatible endpoints), retries/rate limits/fallback, durable usage/cost telemetry, content/config-aware caches and invalidation, tests and measurements.
7. **API and interfaces:** authenticated local API/Web UI sharing the same runtime; Desktop remains a client, not a second agent loop. No non-loopback exposure without auth/authorization tests.
8. **Integrated hardening:** adversarial tests for paths/symlinks/SSRF/injection/secrets/loops/races/process cleanup/recovery; optional OS isolation and provider/MCP contract suites.
9. **Release readiness:** installation/upgrade migration, compatibility documentation, regression suite, benchmark evidence, packaging, final status matrix and pushed release-ready branch.

A checkbox is completed only after working code, tests and matching docs exist. Live API/browser/MCP behavior is always reported separately from local/mock tests. This plan does not mark the overall product complete while any required acceptance checkpoint remains open.
