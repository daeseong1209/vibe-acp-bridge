"""Opt-in paid probe: sequential host-tool rounds spanning more than ten minutes.

Uses only the loopback bridge and its local token. No provider credentials are
read. The official Vibe runtime performs inference; the fixture tools do nothing.
Never run this automatically in CI.
"""

import argparse
import json
import math
import re
import secrets
import time
import urllib.request
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model", required=True, choices=["deepseek-v4-1-flash-1017", "zai-glm-5-3"]
    )
    parser.add_argument(
        "--state-dir", type=Path, default=Path.home() / ".local/state/vibe-acp-bridge"
    )
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--hold-seconds", type=float, default=620)
    parser.add_argument("--rounds", type=int, default=24)
    args = parser.parse_args()
    if (
        not 1024 <= args.port <= 65535
        or not math.isfinite(args.hold_seconds)
        or args.hold_seconds <= 600
        or not 1 <= args.rounds <= 64
    ):
        parser.error("port must be 1024–65535, rounds 1–64, and hold-seconds must exceed 600")
    headers = {
        "Authorization": "Bearer " + (args.state_dir / "bridge.token").read_text().strip(),
        "Content-Type": "application/json",
    }
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(path, body=None, method=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{args.port}" + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
            method=method,
        )
        with opener.open(req, timeout=180) as response:
            return json.load(response)

    started = time.monotonic()

    def report(event, **fields):
        print(
            json.dumps(
                {
                    "event": event,
                    "model": args.model,
                    "elapsed_seconds": round(time.monotonic() - started, 1),
                    **fields,
                }
            ),
            flush=True,
        )

    body = {
        "model": args.model,
        "reasoning_effort": "none" if args.model.startswith("deepseek-") else "low",
        "prompt_cache_key": "long-turn-fixture-" + secrets.token_hex(16),
        "messages": [
            {
                "role": "user",
                "content": (
                    f"This is a bounded tool-transport test. Call probe exactly {args.rounds} times, "
                    f"sequentially, with step=1 through step={args.rounds}. "
                    "Use a separate program containing exactly one probe call for each step. "
                    "Never loop multiple probe calls in one program. Wait for each result before "
                    "the next call. After all results, reply with exactly LONG_TURN_OK. "
                    "The host intentionally delays each result; do not retry a tool or use any other tool."
                ),
            }
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "probe",
                    "description": "Returns a harmless fixed test value after a host-side delay.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "step": {"type": "integer", "minimum": 1, "maximum": args.rounds}
                        },
                        "required": ["step"],
                        "additionalProperties": False,
                    },
                },
            }
        ],
    }
    session_id = None
    try:
        reply = request("/v1/chat/completions", body)
        for step in range(1, args.rounds + 1):
            message = reply["choices"][0]["message"]
            calls = message.get("tool_calls", [])
            if len(calls) != 1 or calls[0]["function"]["name"] != "probe":
                raise RuntimeError("Expected exactly one fixture probe")
            call = calls[0]
            match = re.fullmatch(r"call_vab_([a-f0-9]{24})_\d+", call["id"])
            if not match:
                raise RuntimeError("Unexpected bridge call identifier")
            session_id = match[1]
            if json.loads(call["function"]["arguments"]) != {"step": step}:
                raise RuntimeError("Unexpected fixture step")
            deadline = time.monotonic() + args.hold_seconds / args.rounds
            report("holding_tool_result", step=step)
            while remaining := max(0, deadline - time.monotonic()):
                time.sleep(min(remaining, 30))
                report("waiting", step=step)
            body["messages"] += [
                message,
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": f"fixture step {step} completed",
                },
            ]
            reply = request("/v1/chat/completions", body)
            report("tool_round_completed", step=step)
        final = reply["choices"][0]
        if (
            final["finish_reason"] != "stop"
            or final["message"].get("content", "").strip() != "LONG_TURN_OK"
        ):
            raise RuntimeError("Expected final completion marker")
        report("passed", tool_rounds=args.rounds, host_wait_seconds=args.hold_seconds)
    finally:
        if session_id:
            request("/v1/sessions/" + session_id, method="DELETE")


if __name__ == "__main__":
    main()
