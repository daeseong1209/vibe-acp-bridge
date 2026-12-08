import asyncio
import contextlib
import hashlib
import json
import math
import os
import secrets
import shutil
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

from .acp import ACP, BridgeError
from .models import get_model
from .runtime import runtime_environment
from .search_history import reconcile_search_history, search_queries


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def text_content(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(
        isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
        for item in value
    ):
        return "\n".join(item["text"] for item in value)
    raise BridgeError(
        "Only text content is supported in this preview; images are not silently dropped.", 400
    )


def normalize_messages(messages) -> list[dict]:
    if not isinstance(messages, list) or not messages or len(messages) > 2048:
        raise BridgeError("messages must contain 1–2048 messages.", 400)
    normalized = []
    for message in messages:
        if (
            not isinstance(message, dict)
            or not isinstance(message.get("role"), str)
            or message["role"]
            not in {
                "system",
                "developer",
                "user",
                "assistant",
                "tool",
            }
        ):
            raise BridgeError("Invalid message role.", 400)
        item = {"role": message["role"], "content": text_content(message.get("content"))}
        if item["role"] == "tool":
            identifier = message.get("tool_call_id")
            if not isinstance(identifier, str) or not identifier:
                raise BridgeError("A tool result requires tool_call_id.", 400)
            item["tool_call_id"] = identifier
        if message.get("tool_calls"):
            if not isinstance(message["tool_calls"], list):
                raise BridgeError("Invalid tool calls.", 400)
            item["tool_calls"] = []
            for call in message["tool_calls"]:
                try:
                    item["tool_calls"].append(
                        {
                            "id": call["id"],
                            "type": "function",
                            "function": {
                                "name": call["function"]["name"],
                                "arguments": compact(json.loads(call["function"]["arguments"])),
                            },
                        }
                    )
                except (KeyError, ValueError, TypeError) as exc:
                    raise BridgeError("Invalid assistant function call.", 400) from exc
        normalized.append(item)
    return normalized


def normalize_tools(tools) -> list[dict]:
    if tools is None:
        return []
    if not isinstance(tools, list) or len(tools) > 128:
        raise BridgeError("At most 128 function tools are supported.", 400)
    result, names = [], set()
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise BridgeError("Only function tools are supported.", 400)
        function = tool.get("function", {})
        if not isinstance(function, dict):
            raise BridgeError("Invalid function definition.", 400)
        name = function.get("name")
        schema = function.get("parameters", {"type": "object", "properties": {}})
        if not isinstance(name, str) or not name or len(name) > 128 or name in names:
            raise BridgeError(
                "Tool names must be unique nonempty strings of at most 128 characters.", 400
            )
        if not isinstance(schema, dict) or schema.get("type", "object") != "object":
            raise BridgeError("Tool input schemas must be JSON objects.", 400)
        description = function.get("description", "")
        if not isinstance(description, str):
            raise BridgeError("Invalid tool description.", 400)
        names.add(name)
        result.append({"name": name, "description": description, "parameters": schema})
    return result


class Session:
    def __init__(
        self, manager, model: str, tools: list[dict], effort: str | None, key: str = "doctor"
    ):
        self.manager, self.model, self.tools = manager, model, tools
        self.effort = get_model(model).resolve_effort(effort)
        self.key = key
        self.id = secrets.token_hex(12)
        self.token = secrets.token_urlsafe(32)
        self.history: list[dict] = []
        self.events = asyncio.Queue(maxsize=128)
        self.answers: dict[str, asyncio.Future] = {}
        self.delivered: set[str] = set()
        self.task: asyncio.Task | None = None
        self.startup: asyncio.Task | None = None
        self.starting = True
        self.closer: asyncio.Task | None = None
        self.close_error: BridgeError | None = None
        self.last_fingerprint: str | None = None
        self.lock = asyncio.Lock()
        self.updated = time.monotonic()
        self.response_activity = self.updated
        self.runtime_events = 0
        self.last_runtime_event: str | None = None
        self.sequence = 0
        self.session_id: str | None = None
        self.directory = Path(tempfile.mkdtemp(prefix="session-", dir=manager.root))
        self.acp = ACP(
            manager.command,
            str(self.directory),
            runtime_environment(manager.root / "vibe-home"),
            self.on_update,
        )
        self.closed = False
        self.text_size = 0
        self.runtime_tool_updates = 0

    async def start(self):
        mcp_tools = [
            {
                "name": f"host_{index}",
                "description": f"Host tool {tool['name']}. {tool['description']}",
                "inputSchema": tool["parameters"],
            }
            for index, tool in enumerate(self.tools)
        ]
        descriptor = self.directory / "relay.json"
        descriptor.write_text(
            compact(
                {
                    "url": f"{self.manager.origin}/internal/{self.id}",
                    "token": self.token,
                    "tools": mcp_tools,
                    "timeout_seconds": self.manager.tool_timeout + 10,
                }
            )
        )
        descriptor.chmod(0o600)
        await self.acp.start()
        result = await self.acp.call(
            "session/new",
            {
                "cwd": str(self.directory),
                "mcpServers": [
                    {
                        "name": "bridge",
                        "command": sys.executable,
                        "args": [str(Path(__file__).with_name("host_tools.py")), str(descriptor)],
                        "env": [],
                    }
                ]
                if self.tools
                else [],
            },
            timeout=60,
        )
        self.session_id = result.get("sessionId")
        if not isinstance(self.session_id, str):
            raise BridgeError("Vibe did not return a session ID.")
        self.options = result.get("configOptions", [])
        await self.set_option("model", self.model)
        await self.set_option("thinking", "off" if self.effort == "none" else self.effort)
        self.starting = False

    async def set_option(self, option_id: str, value: str):
        if not isinstance(self.options, list) or not all(
            isinstance(option, dict) for option in self.options
        ):
            raise BridgeError("Invalid Vibe config options.", 502, "malformed_acp")
        offered = next((option for option in self.options if option.get("id") == option_id), None)
        if offered is None:
            raise BridgeError(f"Vibe does not expose the required {option_id} option.")
        result = await self.acp.call(
            "session/set_config_option",
            {"sessionId": self.session_id, "configId": option_id, "value": value},
            timeout=30,
        )
        options = result.get("configOptions", [])
        if not isinstance(options, list) or not all(isinstance(option, dict) for option in options):
            raise BridgeError("Invalid Vibe config acknowledgement.", 502, "malformed_acp")
        actual = next(
            (option.get("currentValue") for option in options if option.get("id") == option_id),
            None,
        )
        if actual != value:
            raise BridgeError(
                f"Vibe did not acknowledge the requested {option_id}; refusing substitution."
            )
        self.options = options

    async def on_update(self, params: dict):
        if self.session_id and params.get("sessionId") != self.session_id:
            raise BridgeError("ACP notification belongs to another session.")
        update = params.get("update", {})
        if not isinstance(update, dict):
            raise BridgeError("Invalid ACP update.", 502, "malformed_acp")
        event = update.get("sessionUpdate")
        if event in {"agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"}:
            # Reasoning/status progress is activity even when it is not user-visible
            # text. Retain only its type/count, never the reasoning content.
            self.response_activity = time.monotonic()
            self.runtime_events += 1
            self.last_runtime_event = event
        if update.get("sessionUpdate") in {"tool_call", "tool_call_update"}:
            self.runtime_tool_updates += 1
            if update.get("status") == "failed" and any(
                not future.done() for future in self.answers.values()
            ):
                output = update.get("rawOutput")
                error = output.get("error") if isinstance(output, dict) else None
                timed_out = isinstance(error, dict) and error.get("code") == "tool_timeout"
                self.begin_close(
                    BridgeError(
                        (
                            "Official Vibe timed out a tool program (60-second limit in 3.2.1). "
                            "Use short host-tool waits and check existing work before starting a new conversation."
                            if timed_out
                            else "Vibe failed while waiting for the host tool. Start a new conversation; do not replay the tool."
                        ),
                        502,
                        "runtime_tool_timeout" if timed_out else "runtime_tool_failed",
                    )
                )
        if update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content", {})
            if not isinstance(content, dict):
                raise BridgeError("Invalid ACP content.", 502, "malformed_acp")
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                self.text_size += len(content["text"])
                if self.text_size > 2_000_000:
                    raise BridgeError("Vibe output exceeded the bridge limit.")
                await self.events.put(("text", content["text"]))

    async def run_prompt(self, prompt: str):
        try:
            result = await self.acp.call(
                "session/prompt",
                {"sessionId": self.session_id, "prompt": [{"type": "text", "text": prompt}]},
                # This RPC spans all host tool rounds. Response inactivity is
                # bounded in complete(); each host result has its own deadline.
                timeout=None,
            )
            if any(not future.done() for future in self.answers.values()):
                self.begin_close(
                    BridgeError(
                        "Vibe stopped before receiving the host tool result. Start a new conversation; do not replay the tool.",
                        502,
                        "runtime_stopped_with_pending_tool",
                    )
                )
                return
            await self.events.put(("done", result))
        except Exception as exc:
            # The host can be executing a tool with no completion request open.
            # A terminal RPC error must release the runtime immediately, rather
            # than sit in an event queue until the next host request or reaper.
            self.begin_close(
                exc if isinstance(exc, BridgeError) else BridgeError("Vibe session failed.")
            )

    async def relay_tool(self, name: str, arguments: dict) -> dict:
        if self.closed or self.task is None or self.task.done():
            raise BridgeError("No active prompt accepts tool calls.", 409)
        if not isinstance(name, str) or not name.startswith("host_") or not name[5:].isdigit():
            raise BridgeError("Unknown host tool.", 400)
        index = int(name[5:])
        if index >= len(self.tools) or not isinstance(arguments, dict):
            raise BridgeError("Invalid host tool call.", 400)
        if self.answers:
            raise BridgeError("Concurrent tool calls are not supported by this preview.", 409)
        self.sequence += 1
        call_id = f"call_vab_{self.id}_{self.sequence}"
        future = asyncio.get_running_loop().create_future()
        self.answers[call_id] = future
        await self.events.put(
            (
                "tool",
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": self.tools[index]["name"],
                        "arguments": compact(arguments),
                    },
                },
            )
        )
        try:
            return await asyncio.wait_for(asyncio.shield(future), self.manager.tool_timeout)
        except TimeoutError as exc:
            error = BridgeError("Host tool result timed out; session closed.", 504, "tool_timeout")
            await self.close(error)
            raise error from exc
        except asyncio.CancelledError:
            self.begin_close(
                BridgeError("Host tool relay disconnected.", 409, "relay_disconnected")
            )
            raise
        finally:
            self.answers.pop(call_id, None)

    async def complete(self, messages: list[dict]) -> tuple[dict, str]:
        if self.lock.locked():
            raise BridgeError(
                "This conversation already has an active request.", 409, "conversation_busy"
            )
        async with self.lock:
            if self.closed:
                raise self.close_error or BridgeError(
                    "Session expired. Start a new conversation.", 409
                )
            if self.acp.closed:
                raise self.acp.failure or BridgeError("Vibe session exited.", 409, "runtime_exited")
            previous = len(self.history)
            if self.history and messages[:previous] != self.history:
                self.manager.note_history_difference(self, messages)
                raise BridgeError(
                    "Conversation history changed; explicit new conversation required.",
                    409,
                    "history_mismatch",
                )
            additions = messages[previous:]
            if not additions:
                raise BridgeError("No new message in the conversation.", 409)
            if self.answers:
                results = [item for item in additions if item["role"] == "tool"]
                updates = [item for item in additions if item["role"] != "tool"]
                if len(results) != 1 or any(
                    item["role"] not in {"system", "developer", "user"} for item in updates
                ):
                    raise BridgeError(
                        "The pending tool call requires one matching result and optional host messages.",
                        409,
                        "tool_result_mismatch",
                    )
                answer = results[0]
                call_id = answer["tool_call_id"]
                future = self.answers.get(call_id)
                if future is None or future.done() or call_id not in self.delivered:
                    raise BridgeError("Unknown, undelivered, or duplicate tool result.", 409)
                content = [{"type": "text", "text": answer["content"]}]
                if updates:
                    # Keep actual tool stdout in its own block. These messages come from the
                    # authenticated host, not from the executed tool or an upstream model.
                    content.append(
                        {"type": "text", "text": "[Host conversation updates]\n" + compact(updates)}
                    )
                future.set_result({"content": content})
            else:
                if any(item["role"] == "tool" for item in additions):
                    raise BridgeError("No pending tool call accepts these results.", 409)
                if self.task and not self.task.done():
                    raise BridgeError("Previous Vibe prompt is still active.", 409)
                self.text_size = 0
                tool_map = "\n".join(
                    f"- mcp_bridge.host_{index} calls host function {tool['name']} "
                    f"(MCP server bridge, tool host_{index})."
                    for index, tool in enumerate(self.tools)
                )
                prompt = (
                    "You are answering for a host coding client. Follow the conversation below. "
                    "Use only the supplied bridge host tools when tools are needed; the host executes them. "
                    "Tool descriptions identify the original host function names. "
                    "Invoke the mapped mcp_bridge.host_N tool from Vibe's program environment. "
                    "The bridge_host_N spelling is a Vibe configuration name, not a callable "
                    "program function. Host function names in the transcript are also not "
                    "Vibe native tools. There are two separate JavaScript environments: "
                    "Vibe's program has mcp_bridge; the host's exec input has tools, ALL_TOOLS, "
                    "text and other helpers described by the host. For an exec/code-mode host "
                    "function, send JavaScript as a STRING in the mapped MCP tool's input "
                    "argument. Discover and call host helpers INSIDE that string, never in "
                    "Vibe's program. Their absence from Vibe's globals does not mean they are "
                    "missing on the host. For example, if exec maps to mcp_bridge.host_0, "
                    'call await mcp_bridge.host_0({"input":"text(ALL_TOOLS.filter(t => '
                    '/exec_command$/.test(t.name)));"}); to discover the host shell helper. '
                    "Use the actual mapping and input schema below. Vibe's file_system, "
                    "process and other native shell/file tools are disabled even if their "
                    "names appear in the program environment. Do not use them as a fallback "
                    "or request broader Vibe permissions; workspace access goes through "
                    "the supplied host tools under the host's permissions. "
                    "A separate [Host conversation updates] tool-result block carries new host "
                    "messages with explicit roles; preserve their order and follow their instructions. "
                    "Return the answer to the user, without discussing this transport.\n\n"
                    + "Callable tool mapping:\n"
                    + (tool_map or "No host tools supplied.")
                    + "\n\n"
                    + "\n\n".join(f"[{item['role']}]\n{item['content']}" for item in additions)
                )
                self.task = asyncio.create_task(self.run_prompt(prompt))
            parts = []
            self.response_activity = time.monotonic()
            while True:
                remaining = self.manager.turn_timeout - (time.monotonic() - self.response_activity)
                try:
                    kind, value = await asyncio.wait_for(self.events.get(), max(0.001, remaining))
                except TimeoutError as exc:
                    if time.monotonic() - self.response_activity < self.manager.turn_timeout:
                        # Non-text ACP notifications can refresh the deadline while
                        # this request waits for a deliverable message/tool/result.
                        continue
                    error = BridgeError(
                        "No ACP response before the inactivity deadline.", 504, "response_timeout"
                    )
                    await self.close(error)
                    raise error from exc
                if self.closed:
                    raise self.close_error or BridgeError(
                        "Session was closed. Start a new conversation.", 409, "session_closed"
                    )
                if kind == "text":
                    parts.append(value)
                elif kind == "error":
                    await self.close(value)
                    raise value
                elif kind in {"tool", "done"}:
                    message = {"role": "assistant", "content": "".join(parts)}
                    reason = "stop"
                    if kind == "tool":
                        self.delivered.add(value["id"])
                        message["tool_calls"] = [value]
                        reason = "tool_calls"
                    elif value.get("stopReason") != "end_turn":
                        stop = value.get("stopReason")
                        known = isinstance(stop, str) and stop in {
                            "max_tokens",
                            "max_turn_requests",
                            "refusal",
                            "cancelled",
                        }
                        error = BridgeError(
                            f"Vibe ended the turn with {stop}; no completion fabricated."
                            if known
                            else "Invalid Vibe completion reason; session closed.",
                            502,
                            "runtime_incomplete" if known else "malformed_acp",
                        )
                        await self.close(error)
                        raise error
                    self.history = [*messages, *normalize_messages([message])]
                    self.updated = time.monotonic()
                    return message, reason

    def begin_close(self, reason: BridgeError | None = None) -> asyncio.Task:
        if self.closer is None:
            self.closed = True
            reason = reason or BridgeError("Session explicitly closed.", 409, "session_closed")
            self.close_error = reason
            self.manager.note_closed(self, reason)
            with contextlib.suppress(asyncio.QueueFull):
                self.events.put_nowait(("error", reason))
            self.closer = asyncio.create_task(self._close())
        return self.closer

    async def close(self, reason: BridgeError | None = None):
        # Cleanup belongs to the session, not to a possibly disconnected HTTP caller.
        await asyncio.shield(self.begin_close(reason))

    async def _close(self):
        try:
            if self.startup and not self.startup.done():
                self.startup.cancel()
                await asyncio.gather(self.startup, return_exceptions=True)
            for future in list(self.answers.values()):
                if not future.done():
                    future.cancel()
            await self.acp.close(self.session_id)
        finally:
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            shutil.rmtree(self.directory, ignore_errors=True)
            self.manager.sessions.pop(self.id, None)


class Manager:
    def __init__(
        self,
        root: Path,
        command: list[str],
        origin: str,
        turn_timeout: float = 600,
        max_sessions: int = 8,
        idle_timeout: float = 86400,
        tool_timeout: float = 600,
    ):
        self.root, self.command, self.origin = root, command, origin
        self.turn_timeout = turn_timeout
        if not 1 <= max_sessions <= 32 or any(
            not math.isfinite(value) or value <= 0
            for value in (idle_timeout, turn_timeout, tool_timeout)
        ):
            raise ValueError("max_sessions must be 1–32 and timeouts must be finite and positive")
        self.max_sessions, self.idle_timeout = max_sessions, idle_timeout
        self.tool_timeout = tool_timeout
        self.sessions: dict[str, Session] = {}
        self.create_lock = asyncio.Lock()
        self.start_lock = asyncio.Lock()
        self.replies: dict[str, dict] = {}
        self.diagnostics: deque[dict] = deque(maxlen=32)
        self.closed_reasons: dict[str, str] = {}
        self.ledger = root / "seen-conversations.json"
        if self.ledger.is_symlink():
            raise BridgeError("Conversation ledger must not be a symlink.", 500)
        self.seen = set(json.loads(self.ledger.read_text())) if self.ledger.exists() else set()
        if len(self.seen) > 10000 or any(
            not isinstance(key, str) or len(key) != 64 for key in self.seen
        ):
            raise BridgeError("Invalid conversation ledger.", 500)

    def note_history_difference(self, session: Session, messages: list[dict]):
        def shape(item):
            if item is None:
                return None
            return {
                "role": item["role"],
                "text_chars": len(item["content"]),
                "tool_calls": len(item.get("tool_calls", [])),
                "content_hash": hashlib.sha256(compact(item).encode()).hexdigest()[:16],
            }

        index = next(
            (
                i
                for i, old in enumerate(session.history)
                if i >= len(messages) or messages[i] != old
            ),
            0,
        )
        old = session.history[index]
        new = messages[index] if index < len(messages) else {}
        old_calls, new_calls = old.get("tool_calls", []), new.get("tool_calls", [])
        search_details = {}
        if len(old_calls) == len(new_calls) == 1 and search_queries(old_calls[0]) is not None:
            old_id, new_id = old_calls[0]["id"], new_calls[0]["id"]
            old_result = session.history[index + 1] if index + 1 < len(session.history) else None
            new_result = messages[index + 1] if index + 1 < len(messages) else None
            search_details = {
                "search_queries_equal": search_queries(old_calls[0])
                == search_queries(new_calls[0]),
                "search_ids_equal": old_id == new_id,
                "received_search_id_kind": next(
                    (
                        prefix
                        for prefix in ("ws_ocxt1_", "ws_", "call_vab_")
                        if isinstance(new_id, str) and new_id.startswith(prefix)
                    ),
                    "other",
                ),
                "search_result_body_equal": bool(
                    old_result
                    and new_result
                    and old_result.get("content") == new_result.get("content")
                ),
                "expected_next": shape(old_result),
                "received_next": shape(new_result),
            }
        self.diagnostics.append(
            {
                "code": "history_mismatch",
                "session_id": session.id,
                "model": session.model,
                "index": index,
                "expected": shape(session.history[index]),
                "received": shape(messages[index]) if index < len(messages) else None,
                **search_details,
            }
        )

    def note_closed(self, session: Session, reason: BridgeError):
        digest = hashlib.sha256(session.key.encode()).hexdigest()
        self.closed_reasons[digest] = reason.code
        if len(self.closed_reasons) > 128:
            self.closed_reasons.pop(next(iter(self.closed_reasons)))
        self.diagnostics.append(
            {
                "code": "session_closed",
                "reason": reason.code,
                "session_id": session.id,
                "model": session.model,
                "response_idle_seconds": round(time.monotonic() - session.response_activity, 1),
                "runtime_events": session.runtime_events,
                "last_runtime_event": session.last_runtime_event,
            }
        )

    async def reap(self):
        retiring = []
        async with self.create_lock:
            for session in list(self.sessions.values()):
                idle = (
                    not session.starting
                    and not session.lock.locked()
                    and not session.answers
                    and (not session.task or session.task.done())
                )
                if session.closed or session.acp.closed:
                    retiring.append(session.begin_close(session.acp.failure))
                elif idle and time.monotonic() - session.updated > self.idle_timeout:
                    retiring.append(
                        session.begin_close(
                            BridgeError(
                                "Completed session expired after inactivity.", 409, "idle_expired"
                            )
                        )
                    )
        # Never hold admission while a subprocess exits or a caller disconnects.
        if retiring:
            await asyncio.gather(*(asyncio.shield(task) for task in retiring))

    async def release(self, session: Session, reason: BridgeError | None = None):
        await session.close(reason)

    async def _start(self, session: Session):
        # Vibe persists model selections in a shared profile. Serialize only
        # startup, not requests for established conversations.
        async with self.start_lock:
            if session.closed:
                raise BridgeError("Session closed during startup.", 409, "session_closed")
            await session.start()

    def record_conversation(self, key: str):
        digest = hashlib.sha256(key.encode()).hexdigest()
        if digest in self.seen:
            raise BridgeError(
                "This conversation belonged to a closed or interrupted runtime. Start a new conversation.",
                409,
            )
        if len(self.seen) >= 10000:
            raise BridgeError(
                "Conversation ledger reached its limit; rotate the state directory explicitly.", 429
            )
        new_seen = self.seen | {digest}
        with tempfile.NamedTemporaryFile(mode="w", dir=self.root, delete=False) as output:
            json.dump(sorted(new_seen), output)
            output.flush()
            os.fsync(output.fileno())
            temporary = output.name
        os.replace(temporary, self.ledger)
        self.seen = new_seen

    async def complete(self, body: dict) -> dict:
        key = body.get("prompt_cache_key")
        if not isinstance(key, str) or not 1 <= len(key) <= 256:
            raise BridgeError(
                "prompt_cache_key must be a stable, exclusive conversation ID (1–256 characters).",
                400,
            )
        model = body.get("model")
        spec = get_model(model)
        if body.get("n", 1) != 1 or body.get("tool_choice", "auto") not in ("auto", None):
            raise BridgeError("Only n=1 and automatic tool selection are supported.", 400)
        messages = normalize_messages(body.get("messages"))
        tools = normalize_tools(body.get("tools"))
        effort = spec.resolve_effort(body.get("reasoning_effort"))
        existing = [session for session in self.sessions.values() if session.key == key]
        if len(existing) == 1:
            # Canonicalize before cache lookup as well as strict prefix checking:
            # equivalent retries reuse the reply instead of consuming a tool twice.
            messages = reconcile_search_history(messages, existing[0].history)
        fingerprint = hashlib.sha256(
            compact([key, model, tools, effort, messages]).encode()
        ).hexdigest()
        if fingerprint in self.replies:
            cached = self.replies[fingerprint]
            calls = cached["choices"][0]["message"].get("tool_calls", [])
            if calls and not any(
                session.key == key
                and not session.closed
                and not session.acp.closed
                and all(
                    call["id"] in session.answers and not session.answers[call["id"]].done()
                    for call in calls
                )
                for session in self.sessions.values()
            ):
                raise BridgeError(
                    "This tool call has already completed or its session was lost; refusing to re-emit it.",
                    409,
                )
            return cached
        if not any(session.key == key for session in self.sessions.values()):
            await self.reap()
        created = False
        async with self.create_lock:
            candidates = [session for session in self.sessions.values() if session.key == key]
            if len(candidates) > 1:
                raise BridgeError(
                    "Ambiguous conversation; refusing to join unrelated sessions.", 409
                )
            if candidates:
                session = candidates[0]
                if session.starting and not session.closed:
                    raise BridgeError(
                        "This conversation is still starting.", 409, "conversation_busy"
                    )
                if session.model != model or session.tools != tools or session.effort != effort:
                    raise BridgeError(
                        "Model, tools, or effort changed within this conversation; start a new conversation.",
                        409,
                    )
            else:
                digest = hashlib.sha256(key.encode()).hexdigest()
                if digest in self.closed_reasons:
                    raise BridgeError(
                        f"Previous Vibe session closed ({self.closed_reasons[digest]}). Start a new conversation; no work was replayed.",
                        409,
                        "session_closed",
                    )
                if any(item["role"] in {"assistant", "tool"} for item in messages):
                    raise BridgeError(
                        "A missing Vibe session cannot safely resume this transcript. Start a new conversation.",
                        409,
                    )
                if any(
                    item.get("tool_call_id", "").startswith("call_vab_")
                    or any(
                        call.get("id", "").startswith("call_vab_")
                        for call in item.get("tool_calls", [])
                    )
                    for item in messages
                ):
                    raise BridgeError(
                        "Bridge session was lost or its tools/history changed. Start a new conversation.",
                        409,
                    )
                if len(self.sessions) >= self.max_sessions:
                    raise BridgeError(
                        f"All {self.max_sessions} session slots are allocated. Close a session through /v1/sessions or wait for idle cleanup.",
                        429,
                        "session_capacity",
                    )
                self.record_conversation(key)
                session = Session(self, model, tools, effort, key)
                self.sessions[session.id] = session
                session.startup = asyncio.create_task(self._start(session))
                created = True
        try:
            if created:
                try:
                    await asyncio.shield(session.startup)
                except asyncio.CancelledError:
                    if session.closed:
                        raise session.close_error or BridgeError(
                            "Session closed during startup.", 409, "session_closed"
                        ) from None
                    raise
            message, reason = await session.complete(messages)
        except asyncio.CancelledError:
            await self.release(
                session, BridgeError("Client disconnected.", 409, "client_disconnected")
            )
            raise
        except BridgeError as exc:
            if exc.code != "conversation_busy":
                await self.release(session, exc)
            raise
        except Exception as exc:
            error = BridgeError(
                "Bridge session failed; start a new conversation.", 502, "session_error"
            )
            await self.release(session, error)
            raise error from exc
        reply = {
            "id": "chatcmpl_vab_" + secrets.token_hex(12),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
        }
        session.last_fingerprint = fingerprint
        self.replies[fingerprint] = reply
        if len(self.replies) > 64:
            # A busy neighbor must not evict the only retry response for a live
            # conversation. At most 32 sessions pin one entry each, so this
            # 64-entry cache always has an unpinned eviction candidate.
            pinned = {s.last_fingerprint for s in self.sessions.values() if not s.closed}
            self.replies.pop(next(key for key in self.replies if key not in pinned))
        return reply

    async def close(self):
        await asyncio.gather(*(session.close() for session in list(self.sessions.values())))
