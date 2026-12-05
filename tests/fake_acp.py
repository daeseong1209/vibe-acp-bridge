"""Protocol fixture, not an inference implementation. No external network."""

import json
import sys
import threading
import urllib.request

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
    if "EXIT_NOW" in text:
        import os

        os._exit(0)
    if "WAIT_FOREVER" in text:
        return
    if "MALFORMED_FRAME" in text:
        with lock:
            print("{not-json", flush=True)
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
    elif "TOOL_ROUNDTRIP" in text:
        with open(servers[0]["args"][-1]) as f:
            descriptor = json.load(f)
        call = urllib.request.Request(
            descriptor["url"],
            data=json.dumps({"name": "host_0", "arguments": {"value": "roundtrip"}}).encode(),
            headers={
                "Authorization": "Bearer " + descriptor["token"],
                "Content-Type": "application/json",
            },
        )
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
