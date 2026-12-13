# Initial environment report

Captured at project start; values describe the implementation sandbox, not minimum production requirements.

| Area | Observed |
|---|---|
| OS / architecture | Linux x86_64 (`e2b.local`, kernel 6.1.158) |
| Python | CPython 3.11.2; `python3`, `pip3` available |
| Node.js | v22.22.3; npm 10.9.8 |
| Resources | 2 CPU cores, about 3.8 GiB RAM, about 20 GiB free on the working filesystem |
| GitHub / shell utilities | `git`, `gh`, `curl`, `jq` available |
| Initially available Python UI/test packages | pytest, FastAPI, Uvicorn, tkinter unavailable |
| System pip | PEP 668 managed; global package installation is intentionally not used |
| Virtual environment | `.venv` created successfully; editable package install and CLI entry point verified |
| Provider credentials | None supplied; no real NIM/OpenAI/Anthropic request was sent |

## Consequences for the design

- The runtime and automated tests use only the Python standard library. `unittest` is the baseline test runner.
- Build tools are isolated in a virtual environment. Optional Web dependencies are declared separately and are not required to run the CLI/core.
- tkinter cannot be used in this sandbox, so a Desktop UI is deferred until the runtime API is stable and a supported packaging/display environment is available.
- FastAPI/Uvicorn were unavailable at start. The Web UI/API is a later optional-dependency stage and must include authentication before any non-loopback exposure.
- Provider contract tests use a local loopback HTTP server and deterministic test doubles. They validate local serialization/control flow only; they are not live-provider validation.
