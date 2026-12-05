import asyncio
import contextlib
import hashlib
import json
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
        if not isinstance(message, dict) or message.get("role") not in {
            "system",
            "developer",
            "user",
            "assistant",
            "tool",
        }:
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
        self.lock = asyncio.Lock()
        self.updated = time.monotonic()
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
                }
            )
        )
        descriptor.chmod(0o600)
        await self.acp.start()
        mcp_servers = []
        if self.tools:
            mcp_servers.append(
                {
                    "name": "bridge",
                    "command": sys.executable,
                    "args": [str(Path(__file__).with_name("host_tools.py")), str(descriptor)],
                    "env": [],
                }
            )
        result = await self.acp.call(
            "session/new", {"cwd": str(self.directory), "mcpServers": mcp_servers}, timeout=60
        )
        self.session_id = result.get("sessionId")
        if not isinstance(self.session_id, str):
            raise BridgeError("Vibe did not return a session ID.")
        self.options = result.get("configOptions", [])
        await self.set_option("model", self.model)
        await self.set_option("thinking", "off" if self.effort == "none" else self.effort)

    async def set_option(self, option_id: str, value: str):
        offered = next((option for option in self.options if option.get("id") == option_id), None)
        if offered is None:
            raise BridgeError(f"Vibe does not expose the required {option_id} option.")
        result = await self.acp.call(
            "session/set_config_option",
            {"sessionId": self.session_id, "configId": option_id, "value": value},
            timeout=30,
        )
        options = result.get("configOptions", [])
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
        if update.get("sessionUpdate") in {"tool_call", "tool_call_update"}:
            self.runtime_tool_updates += 1
        if update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content", {})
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
                timeout=self.manager.turn_timeout,
            )
            await self.events.put(("done", result))
        except Exception as exc:
            await self.events.put(
                (
                    "error",
                    exc if isinstance(exc, BridgeError) else BridgeError("Vibe session failed."),
                )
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
            return await asyncio.wait_for(asyncio.shield(future), 600)
        except TimeoutError as exc:
            await self.close()
            raise BridgeError("Host tool result timed out; session closed.", 504) from exc
        finally:
            self.answers.pop(call_id, None)

    async def complete(self, messages: list[dict]) -> tuple[dict, str]:
        if self.lock.locked():
            raise BridgeError(
                "This conversation already has an active request.", 409, "conversation_busy"
            )
        async with self.lock:
            if self.closed or self.acp.closed:
                raise BridgeError("Session expired. Start a new conversation.", 409)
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
                    f"- bridge_host_{index} is the callable MCP tool for host function {tool['name']}."
                    for index, tool in enumerate(self.tools)
                )
                prompt = (
                    "You are answering for a host coding client. Follow the conversation below. "
                    "Use only the supplied bridge host tools when tools are needed; the host executes them. "
                    "Tool descriptions identify the original host function names. "
                    "Names in the host transcript are NOT callable Vibe native tools. "
                    "Always invoke the mapped bridge MCP tool instead. For an exec/code-mode host "
                    "function, put JavaScript in its input argument; nested helpers run on the host. "
                    "Native Vibe shell/file tools are unavailable here. "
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
            while True:
                try:
                    kind, value = await asyncio.wait_for(
                        self.events.get(), self.manager.turn_timeout
                    )
                except TimeoutError as exc:
                    await self.close()
                    raise BridgeError("No ACP response before the deadline.", 504) from exc
                if kind == "text":
                    parts.append(value)
                elif kind == "error":
                    await self.close()
                    raise value
                elif kind in {"tool", "done"}:
                    message = {"role": "assistant", "content": "".join(parts)}
                    reason = "stop"
                    if kind == "tool":
                        self.delivered.add(value["id"])
                        message["tool_calls"] = [value]
                        reason = "tool_calls"
                    elif value.get("stopReason") != "end_turn":
                        await self.close()
                        raise BridgeError(
                            f"Vibe ended the turn with {value.get('stopReason', 'unknown')}; no completion fabricated."
                        )
                    self.history = [*messages, *normalize_messages([message])]
                    self.updated = time.monotonic()
                    return message, reason

    async def close(self):
        if self.closed:
            return
        self.closed = True
        for future in self.answers.values():
            if not future.done():
                future.cancel()
        await self.acp.close(self.session_id)
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        shutil.rmtree(self.directory, ignore_errors=True)


class Manager:
    def __init__(
        self,
        root: Path,
        command: list[str],
        origin: str,
        turn_timeout: float = 600,
        max_sessions: int = 8,
        idle_timeout: float = 900,
    ):
        self.root, self.command, self.origin = root, command, origin
        self.turn_timeout = turn_timeout
        if not 1 <= max_sessions <= 32 or idle_timeout <= 0:
            raise ValueError("max_sessions must be 1–32 and idle_timeout must be positive")
        self.max_sessions, self.idle_timeout = max_sessions, idle_timeout
        self.sessions: dict[str, Session] = {}
        self.create_lock = asyncio.Lock()
        self.replies: dict[str, dict] = {}
        self.diagnostics: deque[dict] = deque(maxlen=32)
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
        self.diagnostics.append(
            {
                "code": "history_mismatch",
                "session_id": session.id,
                "model": session.model,
                "index": index,
                "expected": shape(session.history[index]),
                "received": shape(messages[index]) if index < len(messages) else None,
            }
        )

    async def reap(self):
        async with self.create_lock:
            await self._reap_locked()

    async def _reap_locked(self):
        for session in list(self.sessions.values()):
            idle = (
                not session.lock.locked()
                and not session.answers
                and (not session.task or session.task.done())
            )
            if (
                session.closed
                or session.acp.closed
                or (idle and time.monotonic() - session.updated > self.idle_timeout)
            ):
                await self.release(session)

    async def release(self, session: Session):
        await session.close()
        self.sessions.pop(session.id, None)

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
        async with self.create_lock:
            await self._reap_locked()
            candidates = [session for session in self.sessions.values() if session.key == key]
            if len(candidates) > 1:
                raise BridgeError(
                    "Ambiguous conversation; refusing to join unrelated sessions.", 409
                )
            if candidates:
                session = candidates[0]
                if session.model != model or session.tools != tools or session.effort != effort:
                    raise BridgeError(
                        "Model, tools, or effort changed within this conversation; start a new conversation.",
                        409,
                    )
            else:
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
                try:
                    await session.start()
                except BaseException:
                    await session.close()
                    self.sessions.pop(session.id, None)
                    raise
        try:
            message, reason = await session.complete(messages)
        except asyncio.CancelledError:
            await self.release(session)
            raise
        except BridgeError as exc:
            if exc.code != "conversation_busy":
                await self.release(session)
            raise
        reply = {
            "id": "chatcmpl_vab_" + secrets.token_hex(12),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
        }
        self.replies[fingerprint] = reply
        if len(self.replies) > 64:
            self.replies.pop(next(iter(self.replies)))
        return reply

    async def close(self):
        await asyncio.gather(*(session.close() for session in self.sessions.values()))
