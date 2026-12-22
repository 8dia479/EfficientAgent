# Environment report

Captured in the current coding-agent worker on 2026-12-13 UTC. Values describe this Linux worker, not a Termux/Android device or minimum production requirements.

| Area | Observed |
|---|---|
| OS / architecture | Linux x86_64 (`e2b.local`, kernel 6.1.158) |
| Python | CPython 3.11.2; standard-library `unittest` available |
| Node.js | v22.22.3; built-in global `WebSocket` exists |
| Resources | About 20 GiB free on the workspace filesystem |
| Repository utilities | `git`, `gh` available; current branch and remote ref can be inspected/pushed |
| Browser executables | No `chromium`, `chromium-browser`, Chrome, Firefox, `adb`, or Termux utility found |
| Browser/UI Python packages | Playwright, Selenium, `websocket-client`, `websockets` are absent. FastAPI, Uvicorn, httpx, pytest and Ruff were installed only in the project `.venv` for optional API/testing; they are not global runtime dependencies. |
| Android/Termux indicators | No `TERMUX_*` or `ANDROID_*` environment variables; this worker is not an Android/Termux test device |
| System pip | PEP 668 managed; use a project virtual environment for optional tooling |
| Provider credentials | None supplied; no real NIM/OpenAI/Anthropic request was sent |

## Browser-backend decision

- Do not add Playwright or a browser binary to the required core. It is absent here, browser downloads are large, and Termux compatibility was not established.
- Android WebView automation needs a real Android application and Java/Kotlin bridge, which this worker cannot execute.
- Selenium also needs a compatible browser and driver, neither installed here.
- The replaceable backend contract and stdlib CDP implementation are in `src/efficientagent/browser.py`. The CDP HTTP/WebSocket transport accepts loopback only; expose a remote browser through a separately secured adb/SSH tunnel that binds on loopback, not by allowing remote CDP hosts directly.
- Every HTTP(S) navigation/subresource request is intercepted and validated against the public URL/DNS/IP/port policy. CDP access is effectively browser-control authority. Page text, screenshots, links, and DOM values are untrusted data. State-changing/sensitive browser actions require explicit approval.
- The mock CDP endpoint validates framing, target ownership, request interception, extraction and reconnect behavior. Browser support remains live-unverified until a separately configured real browser passes a smoke test.

## Consequences for development

- Keep the core runtime/test suite in the Python standard library. Optional backend dependencies must be isolated and tested in a venv.
- Tests are written primarily with `unittest` and run under pytest in the project `.venv`. Provider, HTTP API and MCP tests use local fixtures; they are not live-service validation.
- tkinter is unavailable; no Desktop or Web UI is claimed. The optional FastAPI task API requires bearer authentication and TLS for non-loopback binds, but does not implement per-user/project authorization or multi-tenant isolation.
- Browser automation cannot be validated against a real engine in this worker. Tests must clearly distinguish fake CDP protocol fixtures from real browser smoke tests.
