"""Bounded ACP v1 JSON-RPC transport. No credentials or HTTP inference here."""

import asyncio
import contextlib
import json
import os
import signal
from collections.abc import Awaitable, Callable
from typing import Any


class BridgeError(Exception):
    def __init__(self, message: str, status: int = 502, code: str = "bridge_error"):
        super().__init__(message)
        self.status = status
        self.code = code


class ACP:
    def __init__(
        self,
        command: list[str],
        cwd: str,
        env: dict[str, str],
        update: Callable[[dict], Awaitable[None]],
    ):
        self.command, self.cwd, self.env, self.update = command, cwd, env, update
        self.process: asyncio.subprocess.Process | None = None
        self.pending: dict[int, asyncio.Future] = {}
        self.serial = 0
        self.reader: asyncio.Task | None = None
        self.drain: asyncio.Task | None = None
        self.spawn: asyncio.Task | None = None
        self.closer: asyncio.Task | None = None
        self.closed = False
        self.failure: BridgeError | None = None
        self.denied_permissions = 0

    async def start(self) -> dict:
        self.spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *self.command,
                cwd=self.cwd,
                env=self.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=8 * 1024 * 1024,
                start_new_session=True,
            )
        )
        # A cancelled caller must not lose ownership of a process still being spawned.
        self.process = await asyncio.shield(self.spawn)
        self.reader = asyncio.create_task(self._read())
        self.drain = asyncio.create_task(self._drain_stderr())
        result = await self.call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": "vibe-acp-bridge", "version": "0.1.0"},
                "clientCapabilities": {},
            },
            timeout=45,
        )
        if result.get("protocolVersion") != 1:
            raise BridgeError("Unsupported ACP version; this bridge requires ACP v1.")
        return result

    async def _drain_stderr(self):
        # Runtime logs can contain private inputs. Drain without recording or forwarding them.
        assert self.process and self.process.stderr
        while await self.process.stderr.read(8192):
            pass

    async def _read(self):
        assert self.process and self.process.stdout
        failure = BridgeError(
            "Vibe exited. Start a new conversation; no prompt was replayed.", 409, "runtime_exited"
        )
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise ValueError("Invalid RPC frame")
                if "id" in message and type(message["id"]) not in (int, str):
                    raise ValueError("Invalid RPC identifier")
                if "method" in message:
                    if not isinstance(message["method"], str) or not isinstance(
                        message.get("params", {}), dict
                    ):
                        raise ValueError("Invalid RPC method or params")
                    if "id" in message:
                        if message["method"] == "session/request_permission":
                            self.denied_permissions += 1
                            await self.send(
                                {
                                    "jsonrpc": "2.0",
                                    "id": message["id"],
                                    "result": {"outcome": {"outcome": "cancelled"}},
                                }
                            )
                        else:
                            await self.send(
                                {
                                    "jsonrpc": "2.0",
                                    "id": message["id"],
                                    "error": {
                                        "code": -32601,
                                        "message": "Unsupported client method",
                                    },
                                }
                            )
                    elif message["method"] == "session/update":
                        await self.update(message.get("params", {}))
                elif "id" in message:
                    # Validate before removing the pending future. Malformed responses
                    # must settle it through the failure path, never strand it.
                    if "error" in message:
                        error = message["error"]
                        if not isinstance(error, dict) or type(error.get("code")) is not int:
                            raise ValueError("Invalid RPC error")
                    elif not isinstance(message.get("result"), dict):
                        raise ValueError("Invalid RPC result")
                    future = self.pending.get(message["id"])
                    if future is not None and not future.done():
                        if "error" in message:
                            # Do not relay upstream exception text: it can contain credentials.
                            code = message["error"]["code"]
                            future.set_exception(
                                BridgeError(
                                    f"Vibe ACP rejected the request (code {code}).",
                                    502,
                                    "acp_error",
                                )
                            )
                        else:
                            future.set_result(message["result"])
                        self.pending.pop(message["id"], None)
        except Exception:
            # Neither malformed upstream fields nor callback exceptions may leak
            # upstream text or escape cleanup through the reader task.
            failure = BridgeError(
                "Malformed or oversized Vibe ACP output; session closed.", 502, "malformed_acp"
            )
        except asyncio.CancelledError:
            pass
        finally:
            self.closed = True
            self.failure = failure
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(failure)
            self.pending.clear()

    async def send(self, message: dict):
        if self.closed or not self.process or not self.process.stdin:
            raise BridgeError("Vibe session is closed. Start a new conversation.", 409)
        try:
            self.process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
            await self.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise BridgeError("Vibe process disconnected; no automatic replay.", 409) from exc

    async def call(self, method: str, params: dict, timeout: float | None = 600) -> dict[str, Any]:  # noqa: ASYNC109 -- per-RPC deadline
        self.serial += 1
        identifier = self.serial
        future = asyncio.get_running_loop().create_future()
        self.pending[identifier] = future
        try:
            await self.send(
                {"jsonrpc": "2.0", "id": identifier, "method": method, "params": params}
            )
            return await asyncio.wait_for(future, timeout)
        except TimeoutError as exc:
            raise BridgeError(
                "Vibe request timed out; session must be closed, not replayed.", 504
            ) from exc
        finally:
            self.pending.pop(identifier, None)

    async def close(self, session_id: str | None = None):
        if self.closer is None:
            self.closer = asyncio.create_task(self._close(session_id))
        await asyncio.shield(self.closer)

    async def _close(self, session_id: str | None):
        if session_id and not self.closed:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    self.send(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/cancel",
                            "params": {"sessionId": session_id},
                        }
                    ),
                    0.5,
                )
        self.closed = True
        if self.spawn is not None:
            with contextlib.suppress(Exception):
                self.process = await self.spawn
        process = self.process
        if process:
            # Descendants can outlive the ACP parent, including a blocked MCP relay.
            # Signal the owned group even when the parent has already exited.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                pass
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
        for task in (self.reader, self.drain):
            if task and task is not asyncio.current_task():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        for future in self.pending.values():
            if not future.done():
                future.set_exception(BridgeError("Vibe session closed.", 409, "session_closed"))
        self.pending.clear()
