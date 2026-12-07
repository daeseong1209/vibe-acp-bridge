"""Recognize OpenCodex's hosted-search wire changes without replaying a tool.

Only reconcile against this live session's own retained prefix. User messages,
ordinary host calls, query values and result bodies must still match exactly.
"""

import json
import re


def search_queries(call: dict) -> list[str] | None:
    if call.get("type") != "function" or call.get("function", {}).get("name") != "web_search":
        return None
    try:
        args = json.loads(call["function"]["arguments"])
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(args, dict):
        return None
    if set(args) == {"query"} and isinstance(args["query"], str) and args["query"].strip():
        return [args["query"]]
    if (
        set(args) == {"queries"}
        and isinstance(args["queries"], list)
        and args["queries"]
        and all(isinstance(query, str) and query.strip() for query in args["queries"])
    ):
        return args["queries"]
    return None


def missing_search_result(queries: list[str]) -> str:
    # OpenCodex's source-free hosted-cell placeholder, not arbitrary tool text.
    # A changed/truncated query fails search_queries equality before this point.
    return (
        "Earlier web search for: "
        + ", ".join(f'"{query}"' for query in queries)
        + ".\nThe result text of this search is not available in the replayed conversation history."
    )


def reconcile_search_history(messages: list[dict], history: list[dict]) -> list[dict]:
    """Return a canonical copy only if the entire overlapping prefix is equivalent.

    The sidecar drops commentary preceding a search and rewrites a one-element
    queries array as query. A later client turn replays its hosted ws_* cell ID.
    That ID can be reconciled only for an already completed, adjacent call/result
    pair with the exact retained result or OpenCodex's exact missing-result
    placeholder. In the latter case retain our own already-observed result,
    never invent a result or dispatch another search. This cannot settle a
    pending host call.
    Short prefixes are useful only for exact cached retries. The caller must still
    enforce the full prefix and pending-call checks on any cache miss.
    """
    aligned = list(messages)
    overlap = min(len(messages), len(history))
    consumed_aliases: set[str] = set()
    index = 0
    while index < overlap:
        expected, received = history[index], aligned[index]
        if expected == received:
            index += 1
            continue
        old_calls, new_calls = expected.get("tool_calls", []), received.get("tool_calls", [])
        if (
            expected["role"] != "assistant"
            or received["role"] != "assistant"
            or len(old_calls) != 1
            or len(new_calls) != 1
            or received["content"] not in ("", expected["content"])
        ):
            return messages
        old_call, new_call = old_calls[0], new_calls[0]
        queries = search_queries(old_call)
        if queries is None or search_queries(new_call) != queries:
            return messages
        if old_call["id"] != new_call["id"]:
            alias = new_call["id"]
            if (
                not isinstance(alias, str)
                or not re.fullmatch(r"ws_[a-f0-9]{32}", alias)
                or alias in consumed_aliases
                or index + 1 >= overlap
            ):
                return messages
            old_result, new_result = history[index + 1], messages[index + 1]
            if (
                old_result["role"] != "tool"
                or old_result.get("tool_call_id") != old_call["id"]
                or new_result
                not in (
                    {**old_result, "tool_call_id": alias},
                    {
                        **old_result,
                        "tool_call_id": alias,
                        "content": missing_search_result(queries),
                    },
                )
                or any(
                    item.get("tool_call_id") == alias
                    or any(call["id"] == alias for call in item.get("tool_calls", []))
                    for item in messages[index + 2 :]
                )
            ):
                return messages
            consumed_aliases.add(alias)
            aligned[index + 1] = old_result
        aligned[index] = expected
        index += 1
    return aligned
