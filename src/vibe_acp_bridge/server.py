import asyncio
import contextlib
import hmac
import ipaddress
import json
import time

from aiohttp import web

from .acp import BridgeError
from .models import MODELS
from .session import Manager

MANAGER = web.AppKey("manager", Manager)
SSE_KEEPALIVE_SECONDS = 10


def create_app(manager: Manager, token: str) -> web.Application:
    if len(token) < 32:
        raise ValueError("Use a random bearer token of at least 32 characters.")

    @web.middleware
    async def boundary(request, handler):
        try:
            if not ipaddress.ip_address(request.remote or "0.0.0.0").is_loopback:
                raise BridgeError("Loopback clients only.", 403)
            if request.headers.get("Origin") is not None:
                raise BridgeError("Browser origins are not accepted.", 403)
            if request.host not in {
                manager.origin.removeprefix("http://"),
                "localhost:" + manager.origin.rsplit(":", 1)[1],
            }:
                raise BridgeError("Unexpected Host header.", 403)
            expected = token
            if request.path.startswith("/internal/"):
                session = manager.sessions.get(request.path.rsplit("/", 1)[-1])
                expected = session.token if session else ""
            supplied = request.headers.get("Authorization", "")
            if not expected or not hmac.compare_digest(supplied, "Bearer " + expected):
                raise BridgeError("Authentication required.", 401)
            return await handler(request)
        except BridgeError as exc:
            return web.json_response(
                {"error": {"message": str(exc), "type": "bridge_error", "code": exc.code}},
                status=exc.status,
            )
        except (json.JSONDecodeError, UnicodeDecodeError):
            return web.json_response(
                {"error": {"message": "Invalid JSON.", "type": "invalid_request_error"}}, status=400
            )

    app = web.Application(middlewares=[boundary], client_max_size=8 * 1024 * 1024)
    app[MANAGER] = manager

    async def health(request):
        return web.json_response(
            {
                "status": "ok",
                "version": "0.1.0",
                "runtime": "vibe-acp",
                "sessions": len(manager.sessions),
                "max_sessions": manager.max_sessions,
            }
        )

    async def sessions(request):
        await manager.reap()
        return web.json_response(
            {
                "max_sessions": manager.max_sessions,
                "idle_timeout_seconds": manager.idle_timeout,
                "sessions": [
                    {
                        "id": s.id,
                        "model": s.model,
                        "state": "closing"
                        if s.closed
                        else "starting"
                        if s.starting
                        else "busy"
                        if s.lock.locked()
                        else "waiting_for_tool"
                        if s.answers
                        else "idle",
                        "idle_seconds": round(time.monotonic() - s.updated, 1),
                        "host_tool_calls": s.sequence,
                        "runtime_tool_updates": s.runtime_tool_updates,
                        "denied_native_permissions": s.acp.denied_permissions,
                    }
                    for s in manager.sessions.values()
                ],
                "diagnostics": list(manager.diagnostics),
            }
        )

    async def close_session(request):
        session = manager.sessions.get(request.match_info["session"])
        if session is not None:
            await manager.release(session)
        return web.json_response({"closed": True})

    async def models(request):
        return web.json_response(
            {
                "object": "list",
                "data": [
                    {
                        "id": model.id,
                        "object": "model",
                        "owned_by": "mistral-vibe",
                        "context_window": model.context_window,
                        "input_modalities": ["text"],
                        "reasoning_efforts": list(model.efforts),
                    }
                    for model in MODELS.values()
                ],
            }
        )

    async def relay(request):
        session = manager.sessions.get(request.match_info["session"])
        if not session:
            raise BridgeError("Session expired.", 409)
        body = await request.json()
        if not isinstance(body, dict):
            raise BridgeError("Invalid tool request.", 400)
        result = await session.relay_tool(body.get("name"), body.get("arguments", {}))
        return web.json_response(result)

    async def chat(request):
        body = await request.json()
        if not isinstance(body, dict):
            raise BridgeError("Expected a JSON object.", 400)
        if not body.get("stream"):
            return web.json_response(await manager.complete(body))
        response = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            }
        )
        task = asyncio.create_task(manager.complete(body))
        try:
            # Admission/validation failures must retain their HTTP 4xx status.
            # Once a long operation needs keepalives, later failures use SSE.
            await asyncio.wait({task}, timeout=SSE_KEEPALIVE_SECONDS)
            if task.done():
                task.result()
            await response.prepare(request)
            while not task.done():
                await asyncio.wait({task}, timeout=SSE_KEEPALIVE_SECONDS)
                if not task.done():
                    await response.write(b": keepalive\n\n")
            result = await task
            choice = result["choices"][0]
            delta = dict(choice["message"])
            if "tool_calls" in delta:
                delta["tool_calls"] = [
                    {"index": index, **call} for index, call in enumerate(delta["tool_calls"])
                ]
            base = {key: result[key] for key in ("id", "created", "model")}
            base["object"] = "chat.completion.chunk"
            for fragment, finish in ((delta, None), ({}, choice["finish_reason"])):
                chunk = {
                    **base,
                    "choices": [{"index": 0, "delta": fragment, "finish_reason": finish}],
                }
                await response.write(
                    ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode()
                )
            await response.write(b"data: [DONE]\n\n")
        except BridgeError as exc:
            if not response.prepared:
                raise
            await response.write(
                (
                    "data: "
                    + json.dumps(
                        {
                            "error": {
                                "message": str(exc),
                                "type": "bridge_error",
                                "code": exc.code,
                                "status": exc.status,
                            }
                        }
                    )
                    + "\n\n"
                ).encode()
            )
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        return response

    async def lifecycle(_):
        async def reap_idle():
            while True:
                await asyncio.sleep(30)
                await manager.reap()

        reaper = asyncio.create_task(reap_idle())
        try:
            yield
        finally:
            reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reaper
            await manager.close()

    app.router.add_get("/health", health)
    app.router.add_get("/v1/models", models)
    app.router.add_get("/v1/sessions", sessions)
    app.router.add_delete("/v1/sessions/{session}", close_session)
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/internal/{session}", relay)
    app.cleanup_ctx.append(lifecycle)
    return app
