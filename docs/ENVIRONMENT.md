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
| Browser/UI Python packages | Playwright, Selenium, `websocket-client`, `websockets`, FastAPI, Uvicorn, pytest unavailable in the current worker |
| Android/Termux indicators | No `TERMUX_*` or `ANDROID_*` environment variables; this worker is not an Android/Termux test device |
| System pip | PEP 668 managed; use a project virtual environment for optional tooling |
| Provider credentials | None supplied; no real NIM/OpenAI/Anthropic request was sent |

## Browser-backend decision

- Do not add Playwright or a browser binary to the required core. It is absent here, browser downloads are large, and Termux compatibility was not established.
- Android WebView automation needs a real Android application and Java/Kotlin bridge, which this worker cannot execute.
- Selenium also needs a compatible browser and driver, neither installed here.
- The replaceable backend contract will target remote Chrome DevTools Protocol (CDP). Node 22 has a built-in WebSocket implementation; a configured browser can expose the public CDP HTTP/WebSocket endpoint. Local mock protocol tests can validate framing/control flow, but they do not prove real browser interoperability.
- A remote CDP target must be explicitly configured, authenticated where applicable, restricted by URL/TLS policy, and approved before use. CDP access is effectively browser-control authority. Page text, screenshots, links, and DOM values are untrusted data. Browser actions that may alter accounts or remote state require separate approval.
- Browser support stays marked unverified until the backend passes both local protocol tests and a separately configured real-browser smoke test.

## Consequences for development

- Keep the core runtime/test suite in the Python standard library. Optional backend dependencies must be isolated and tested in a venv.
- The current test suite uses `unittest`. Provider and MCP tests use local fixtures; they are not live-service validation.
- tkinter is unavailable; no Desktop UI is claimed. Web UI/API work must be optional and must enforce authentication and project authorization before any non-loopback exposure.
- Browser automation cannot be validated against a real engine in this worker. Tests must clearly distinguish fake CDP protocol fixtures from real browser smoke tests.
