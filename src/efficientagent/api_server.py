"""Optional authenticated FastAPI transport for :mod:`efficientagent.api`.

The transport is loopback-friendly by default. Cleartext binding to a non-loopback
interface is refused by ``run_api_server``; callers must supply TLS and a bearer
secret before exposing task or approval operations remotely.
"""

from __future__ import annotations

import ipaddress
import json
import secrets
from typing import Any

from .api import RuntimeAPI, RuntimeAPIError

_MAX_REQUEST_BYTES = 1_000_000


def _require_secret(token: str) -> None:
    if not isinstance(token, str) or len(token) < 32 or len(token) > 4096:
        raise ValueError("API bearer token must contain 32 to 4096 characters")


class _BearerAndBodyLimitMiddleware:
    """Authenticate before buffering a body and cap both fixed and chunked requests."""

    def __init__(self, app, *, token: str) -> None:
        self.app = app
        self.token = token

    async def _reject(self, send, status: int, detail: str) -> None:
        body = json.dumps({"detail": detail}, separators=(",", ":")).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
        if status == 401:
            headers.append((b"www-authenticate", b"Bearer"))
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers", ())
        authorization = [
            value for key, value in headers if key.lower() == b"authorization"
        ]
        if len(authorization) != 1:
            await self._reject(send, 401, "Authentication required")
            return
        scheme, separator, supplied = authorization[0].decode("latin-1").partition(" ")
        if (
            not separator
            or scheme.lower() != "bearer"
            or not secrets.compare_digest(supplied, self.token)
        ):
            await self._reject(send, 401, "Authentication required")
            return

        content_lengths = [
            value for key, value in headers if key.lower() == b"content-length"
        ]
        if len(content_lengths) > 1:
            await self._reject(send, 400, "Invalid Content-Length")
            return
        if content_lengths:
            raw_length = content_lengths[0]
            if not raw_length.isdigit():
                await self._reject(send, 400, "Invalid Content-Length")
                return
            if int(raw_length) > _MAX_REQUEST_BYTES:
                await self._reject(send, 413, "Request body is too large")
                return

        body = bytearray()
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            if message.get("type") != "http.request":
                continue
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > _MAX_REQUEST_BYTES:
                await self._reject(send, 413, "Request body is too large")
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": bytes(body),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, replay_receive, send)


def create_app(runtime: RuntimeAPI, *, token: str):
    """Create an authenticated FastAPI app; FastAPI is an optional dependency."""
    _require_secret(token)
    try:
        from fastapi import FastAPI, HTTPException, Request
        from fastapi.responses import JSONResponse, StreamingResponse
    except ImportError as exc:
        raise RuntimeAPIError(
            "FastAPI is required for the HTTP API; install efficientagent[api]"
        ) from exc

    # FastAPI resolves postponed endpoint annotations from module globals.
    globals()["Request"] = Request
    app = FastAPI(
        title="EfficientAgent Runtime API",
        version="0.1.0",
        description="Authenticated task, approval, session, and event API.",
    )

    app.add_middleware(_BearerAndBodyLimitMiddleware, token=token)

    @app.exception_handler(RuntimeAPIError)
    async def runtime_api_error(_request: Request, exc: RuntimeAPIError):
        message = str(exc)
        status = 404 if "not found" in message.lower() else 400
        return JSONResponse(status_code=status, content={"detail": message})

    def body_object(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise HTTPException(status_code=422, detail="JSON body must be an object")
        return value

    async def request_object(request: Request) -> dict[str, Any]:
        try:
            return body_object(await request.json())
        except (UnicodeDecodeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Invalid JSON body") from exc

    @app.get("/v1/providers")
    async def providers():
        return {"providers": [runtime.provider_info()]}

    @app.get("/v1/sessions")
    async def sessions(limit: int = 50):
        try:
            return {"sessions": runtime.list_sessions(limit=limit)}
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/sessions/{session_id}/resume", status_code=202)
    async def resume_session(session_id: str, request: Request):
        try:
            data = await request_object(request)
            skills = data.get("skills", [])
            return runtime.resume_session(session_id, skills=skills)
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid request body") from exc

    @app.post("/v1/tasks", status_code=202)
    async def create_task(request: Request):
        try:
            data = await request_object(request)
            if set(data) - {"task", "skills"}:
                raise HTTPException(status_code=422, detail="Unsupported task fields")
            return runtime.create_task(data.get("task"), skills=data.get("skills", []))
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid request body") from exc

    @app.get("/v1/tasks")
    async def tasks(session_id: str | None = None, limit: int = 100):
        try:
            return {"tasks": runtime.list_tasks(session_id=session_id, limit=limit)}
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/tasks/{task_id}")
    async def get_task(task_id: str):
        try:
            return runtime.get_task(task_id)
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str):
        try:
            return runtime.cancel_task(task_id)
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/tasks/{task_id}/events")
    async def task_events(
        task_id: str,
        request: Request,
        after_event_id: int = 0,
    ):
        header_cursor = request.headers.get("last-event-id")
        cursor = after_event_id
        if header_cursor:
            try:
                cursor = max(cursor, int(header_cursor))
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid Last-Event-ID"
                ) from exc
        try:
            event_stream = runtime.subscribe_events(task_id, after_event_id=cursor)
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        def encode_events():
            for event in event_stream:
                if event is None:
                    yield ": keep-alive\n\n"
                    continue
                data = json.dumps(
                    event.as_dict(), ensure_ascii=False, separators=(",", ":")
                )
                yield f"id: {event.id}\nevent: {event.event_type}\ndata: {data}\n\n"

        return StreamingResponse(
            encode_events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/v1/approvals")
    async def pending_approvals():
        return {"approvals": runtime.pending_approvals()}

    @app.post("/v1/approvals/{approval_id}")
    async def answer_approval(approval_id: str, request: Request):
        data = await request_object(request)
        if set(data) != {"approved"}:
            raise HTTPException(
                status_code=422, detail="Body must contain approved only"
            )
        try:
            return runtime.answer_approval(approval_id, approved=data["approved"])
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/v1/interactions/{interaction_id}")
    async def get_interaction(interaction_id: str):
        try:
            return runtime.get_interaction(interaction_id)
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/interactions/{interaction_id}/answer")
    async def answer_interaction(interaction_id: str, request: Request):
        try:
            data = await request_object(request)
            return runtime.answer_interaction(interaction_id, data)
        except RuntimeAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail="Invalid interaction response"
            ) from exc

    return app


def run_api_server(
    runtime: RuntimeAPI,
    *,
    token: str,
    host: str = "127.0.0.1",
    port: int = 8765,
    ssl_certfile: str | None = None,
    ssl_keyfile: str | None = None,
) -> None:
    """Run the optional API with Uvicorn and fail closed on cleartext remote binds."""
    _require_secret(token)
    if not isinstance(host, str) or not host or len(host) > 255:
        raise ValueError("host must be a valid interface name or address")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    if bool(ssl_certfile) != bool(ssl_keyfile):
        raise ValueError("both ssl_certfile and ssl_keyfile are required for TLS")
    loopback = host.lower() in {"localhost", "ip6-localhost"}
    if not loopback:
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
    if not loopback and not (ssl_certfile and ssl_keyfile):
        raise ValueError(
            "non-loopback API binding requires TLS and bearer authentication"
        )
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeAPIError(
            "Uvicorn is required to serve the HTTP API; install efficientagent[api]"
        ) from exc
    uvicorn.run(
        create_app(runtime, token=token),
        host=host,
        port=port,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
        log_config=None,
    )
