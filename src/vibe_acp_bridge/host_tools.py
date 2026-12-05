"""MCP stdio endpoint spawned by Vibe. Tools relay to the host; never execute here."""

import json
import sys
import urllib.error
import urllib.request


def main():
    # The descriptor path is private; no tokens occur in process arguments.
    with open(sys.argv[1], encoding="utf-8") as stream:
        descriptor = json.load(stream)
    url, token = descriptor["url"], descriptor["token"]
    tools = descriptor["tools"]
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if "id" not in request:
                continue
            method = request.get("method")
            result = None
            error = None
            if method == "initialize":
                requested = request.get("params", {}).get("protocolVersion")
                supported = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
                result = {
                    "protocolVersion": requested if requested in supported else "2025-11-25",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "vibe-acp-bridge-host-tools", "version": "0.1.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": tools}
            elif method == "tools/call":
                params = request.get("params", {})
                if params.get("name") not in {tool["name"] for tool in tools}:
                    error = {"code": -32602, "message": "Unknown tool"}
                else:
                    call = urllib.request.Request(
                        url,
                        data=json.dumps(params).encode(),
                        headers={
                            "Authorization": "Bearer " + token,
                            "Content-Type": "application/json",
                        },
                    )
                    try:
                        # Ignore inherited proxy variables for this local-only channel.
                        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                        with opener.open(
                            call, timeout=descriptor.get("timeout_seconds", 610)
                        ) as response:
                            result = json.load(response)
                    except (OSError, ValueError, urllib.error.URLError):
                        result = {
                            "isError": True,
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Host tool result unavailable. Do not retry automatically.",
                                }
                            ],
                        }
            else:
                error = {"code": -32601, "message": "Unsupported MCP method"}
            response = {"jsonrpc": "2.0", "id": request["id"]}
            response["error" if error else "result"] = error or result
            print(json.dumps(response), flush=True)
        except (ValueError, TypeError, KeyError):
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Invalid JSON-RPC"},
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    main()
