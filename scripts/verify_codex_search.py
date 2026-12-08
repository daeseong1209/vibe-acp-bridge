"""Opt-in paid hosted-search and follow-up check through a fresh Codex app server.

Uses the installed Codex/OpenCodex configuration and official Vibe route without
reading provider credentials. The ephemeral task performs no workspace edits.
"""

import argparse
import asyncio
import json
import os
import secrets
import signal
import tempfile
import time
from pathlib import Path


async def check(
    model: str,
    query: str,
    check_files: bool = False,
    provider: str = "vibe-acp",
    extra_queries: list[str] | None = None,
    sequential_searches: bool = False,
) -> bool:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="vibe-codex-search-") as directory:
        nonce = "SEARCH_THEN_READ_" + secrets.token_hex(12)
        if check_files:
            (Path(directory) / "fixture.md").write_text(nonce + "\n")
        process = await asyncio.create_subprocess_exec(
            "codex",
            "--no-daemon",
            "app-server",
            "--stdio",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=8 * 1024 * 1024,
            start_new_session=True,
        )

        async def send(method, params, identifier=None):
            message = {"method": method, "params": params}
            if identifier is not None:
                message["id"] = identifier
            process.stdin.write((json.dumps(message) + "\n").encode())
            await process.stdin.drain()

        async def read():
            line = await process.stdout.readline()
            if not line:
                raise RuntimeError("Codex app server disconnected")
            return json.loads(line)

        async def rpc(identifier, method, params):
            await send(method, params, identifier)
            async with asyncio.timeout(30):
                while True:
                    message = await read()
                    if message.get("id") == identifier:
                        if "error" in message:
                            raise RuntimeError(
                                f"Codex rejected {method}: {message['error'].get('code')}"
                            )
                        return message["result"]

        try:
            await rpc(
                1,
                "initialize",
                {
                    "clientInfo": {"name": "vibe-search-check", "version": "1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            await send("initialized", {})
            result = await rpc(
                2,
                "thread/start",
                {
                    "model": provider + "/" + model,
                    "cwd": directory,
                    "approvalPolicy": "never",
                    "sandbox": "read-only",
                    "ephemeral": True,
                    "config": {
                        "web_search": "live",
                        "model_reasoning_effort": "none"
                        if model.startswith("deepseek-")
                        else "low",
                    },
                },
            )
            thread_id = result["thread"]["id"]
            summaries = []
            queries = [query, *(extra_queries or [])]
            search_request = (
                "Search the web once for: " + query + ". "
                if len(queries) == 1
                else "Make exactly one hosted web_search call with these exact queries in its "
                "queries array: " + json.dumps(queries, ensure_ascii=False) + ". "
            )
            if sequential_searches:
                search_request = (
                    "Make exactly " + str(len(queries)) + " separate hosted web_search calls, "
                    "one query per call, in this order: "
                    + json.dumps(queries, ensure_ascii=False)
                    + ". Wait for each result before making the next call; do not combine queries. "
                )
            prompts = [
                search_request + "First briefly announce the search, "
                "then use hosted web search and answer concisely with a source link. "
                "Do not use local tools or agents. Stop if any tool fails; do not retry.",
                "Using only the search result already obtained, give a one-sentence summary "
                "and one source link. Do not search again or call any other tool.",
            ]
            if check_files:
                prompts.append(
                    "Read fixture.md in the current workspace using a host shell command. "
                    "Reply with exactly its content, without Markdown or explanation. "
                    "Do not search, change files, or create agents. Stop on any tool error."
                )
            for index, prompt in enumerate(prompts):
                identifier = 3 + index
                await send(
                    "turn/start",
                    {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]},
                    identifier,
                )
                searches = 0
                search_queries = 0
                commands = 0
                answer = ""
                errors = []
                async with asyncio.timeout(240):
                    while True:
                        event = await read()
                        if event.get("id") == identifier and "error" in event:
                            raise RuntimeError("Codex refused the test turn")
                        params = event.get("params", {})
                        if params.get("threadId") != thread_id:
                            continue
                        if event.get("method") == "item/completed":
                            item = params.get("item", {})
                            if item.get("type") == "webSearch":
                                searches += 1
                                search_queries += len(item.get("action", {}).get("queries") or [1])
                            if item.get("type") == "agentMessage":
                                answer += item.get("text", "")
                            if item.get("type") == "commandExecution" and item.get("exitCode") == 0:
                                commands += 1
                        if event.get("method") == "error":
                            errors.append(params.get("error", {}).get("codexErrorInfo", "error"))
                        if event.get("method") == "turn/completed":
                            turn = params["turn"]
                            summary = {
                                "turn": index + 1,
                                "status": turn.get("status"),
                                "searches": searches,
                                "search_queries": search_queries,
                                "has_answer": bool(answer.strip()),
                                "has_source_link": "https://" in answer or "http://" in answer,
                                "host_commands": commands,
                                "fixture_read": nonce in answer,
                                "error_count": len(errors) + int(bool(turn.get("error"))),
                            }
                            summaries.append(summary)
                            print(json.dumps(summary), flush=True)
                            break
                if summary["status"] != "completed" or summary["error_count"]:
                    break
            passed = (
                len(summaries) == len(prompts)
                and all(
                    s["status"] == "completed" and s["has_answer"] and not s["error_count"]
                    for s in summaries
                )
                and summaries[0]["searches"] > 0
                and summaries[0]["search_queries"] >= len(queries)
                and (not sequential_searches or summaries[0]["searches"] == len(queries))
                and summaries[1]["searches"] == 0
                and all(s["has_source_link"] for s in summaries[:2])
                and (
                    not check_files
                    or (
                        summaries[2]["fixture_read"]
                        and summaries[2]["host_commands"] > 0
                        and summaries[2]["searches"] == 0
                    )
                )
            )
            print(
                json.dumps(
                    {
                        "model": model,
                        "provider": provider,
                        "passed": passed,
                        "elapsed_seconds": round(time.monotonic() - started, 1),
                    }
                ),
                flush=True,
            )
            return passed
        finally:
            if process.returncode is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sequential-searches",
        action="store_true",
        help="Run each supplied query as a separate call to test grouped hosted-cell replay",
    )
    parser.add_argument(
        "--model", required=True, choices=["deepseek-v4-1-flash-1017", "zai-glm-5-3"]
    )
    parser.add_argument("--query", default="Python official documentation")
    parser.add_argument(
        "--extra-query",
        action="append",
        default=[],
        help="Add an exact query to the same search call; repeat to test the sidecar search limit",
    )
    parser.add_argument(
        "--provider",
        default="vibe-acp",
        help="OpenCodex provider name, including a separately configured staging provider",
    )
    parser.add_argument(
        "--check-files",
        action="store_true",
        help="Also read a temporary Markdown fixture in a third turn",
    )
    args = parser.parse_args()
    return (
        0
        if asyncio.run(
            check(
                args.model,
                args.query,
                args.check_files,
                args.provider,
                args.extra_query,
                args.sequential_searches,
            )
        )
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
