"""Protocol fixture, not an inference implementation. No external network."""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

session = "fake-session"
options = [
    {"id": "model", "currentValue": "mistral-large-4"},
    {"id": "thinking", "currentValue": "low"},
]
servers = []
lock = threading.Lock()
permission_prompt = None


def send(message):
    with lock:
        print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def update(text):
    send(
        {
            "method": "session/update",
            "params": {
                "sessionId": session,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        }
    )


def prompt(message):
    global permission_prompt
    text = message["params"]["prompt"][0]["text"]
    for marker, bad in {
        "BAD_ERROR_NULL": {"id": message["id"], "error": None},
        "BAD_ERROR_LIST": {"id": message["id"], "error": []},
        "BAD_ERROR_CODE": {"id": message["id"], "error": {"code": "PRIVATE_UPSTREAM_DETAIL"}},
        "BAD_REPLY_ID": {"id": [], "result": {}},
        "BAD_UPDATE": {
            "method": "session/update",
            "params": {"sessionId": session, "update": None},
        },
    }.items():
        if marker in text:
            send(bad)
            return
    if "EXIT_WITH_CHILD" in text:
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        Path("child.pid").write_text(str(child.pid))
        os._exit(0)
    if "EXIT_NOW" in text:
        os._exit(0)
    if "WAIT_FOREVER" in text:
        return
    if "MALFORMED_FRAME" in text:
        with lock:
            print("{not-json", flush=True)
        return
    if "BAD_STOP_REASON" in text:
        send({"id": message["id"], "result": {"stopReason": "PRIVATE_UPSTREAM_DETAIL"}})
        return
    if "PERMISSION_REQUEST" in text:
        permission_prompt = message["id"]
        send(
            {
                "id": "permission-probe",
                "method": "session/request_permission",
                "params": {
                    "sessionId": session,
                    "toolCall": {"toolCallId": "native-shell", "title": "native shell"},
                    "options": [{"optionId": "allow_once", "kind": "allow_once", "name": "Allow"}],
                },
            }
        )
        return
    if "REPORT_MODEL" in text:
        update(json.dumps({option["id"]: option["currentValue"] for option in options}))
    elif "THOUGHT_PROGRESS" in text or "STATUS_PROGRESS" in text:
        for _ in range(8):
            time.sleep(0.08)
            progress = (
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "PRIVATE_THOUGHT_FIXTURE"},
                }
                if "THOUGHT_PROGRESS" in text
                else {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "fixture",
                    "status": "in_progress",
                }
            )
            send({"method": "session/update", "params": {"sessionId": session, "update": progress}})
        if "STALL_AFTER_PROGRESS" in text:
            return
        update("fixture answer")
    elif "TOOL_ROUNDTRIP" in text or "MULTI_TOOLS" in text:
        searching = "SEARCH_TOOL_ROUNDTRIP" in text
        if searching:
            update("Searching the web.\n")
        with open(servers[0]["args"][-1]) as f:
            descriptor = json.load(f)
        call = urllib.request.Request(
            descriptor["url"],
            data=json.dumps(
                {
                    "name": "host_0",
                    "arguments": {"queries": ["fixture lookup"]}
                    if searching
                    else {"value": "roundtrip"},
                }
            ).encode(),
            headers={
                "Authorization": "Bearer " + descriptor["token"],
                "Content-Type": "application/json",
            },
        )
        if any(
            marker in text
            for marker in (
                "END_WITH_TOOL_PENDING",
                "FAIL_WITH_TOOL_PENDING",
                "RPC_ERROR_WITH_TOOL_PENDING",
            )
        ):

            def finish_early():
                while not Path("finish-pending").exists():
                    time.sleep(0.01)
                if "RPC_ERROR_WITH_TOOL_PENDING" in text:
                    send(
                        {
                            "id": message["id"],
                            "error": {"code": -32000, "message": "PRIVATE_UPSTREAM_DETAIL"},
                        }
                    )
                elif "FAIL_WITH_TOOL_PENDING" in text:
                    send(
                        {
                            "method": "session/update",
                            "params": {
                                "sessionId": session,
                                "update": {
                                    "sessionUpdate": "tool_call_update",
                                    "toolCallId": "fixture",
                                    "status": "failed",
                                    "rawOutput": {"error": {"code": "tool_timeout"}}
                                    if "PROGRAM_TIMEOUT" in text
                                    else None,
                                },
                            },
                        }
                    )
                else:
                    send({"id": message["id"], "result": {"stopReason": "end_turn"}})

            threading.Thread(target=finish_early, daemon=True).start()
        for _ in range(3 if "MULTI_TOOLS" in text else 1):
            with urllib.request.urlopen(call, timeout=10) as result:
                result = json.load(result)
        update("tool returned: " + "\n".join(part["text"] for part in result["content"]))
    else:
        update("fixture answer")
    send({"id": message["id"], "result": {"stopReason": "end_turn"}})


for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method is None:
        if message.get("id") == "permission-probe":
            outcome = message.get("result", {}).get("outcome", {}).get("outcome")
            update("permission " + str(outcome))
            send({"id": permission_prompt, "result": {"stopReason": "end_turn"}})
        continue
    result = {}
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {}}
    elif method == "session/new":
        servers = message["params"]["mcpServers"]
        result = {"sessionId": session, "configOptions": options}
    elif method == "session/set_config_option":
        for option in options:
            if option["id"] == message["params"]["configId"]:
                option["currentValue"] = message["params"]["value"]
        result = {"configOptions": options}
    elif method == "session/prompt":
        threading.Thread(target=prompt, args=(message,), daemon=True).start()
        continue
    if "id" in message:
        send({"id": message["id"], "result": result})
