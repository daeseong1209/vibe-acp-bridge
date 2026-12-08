"""Recognize OpenCodex's hosted-search wire changes without replaying a tool.

Only reconcile against this live session's own retained prefix. User messages,
ordinary host calls, query values and result bodies must still match exactly.
The known request-local search-budget nudge may be restored from retained history.
"""

import json
import re

# OpenCodex 2.100.14, web-search/loop.ts: forcedAnswerNudge(). This
# request-local instruction disappears from the client's next turn. Restore
# only a copy this runtime already received, never inject it into a new turn.
SEARCH_ANSWER_NUDGE = (
    "Answer the user's question now using the web search results already gathered above. "
    "Ground your answer in what those results actually say, and reference the relevant sources "
    "when they are available. Do not claim you lack information that the results contain, and do "
    "not invent sources that were not returned."
)


def retained_search_nudge(history: list[dict], index: int) -> bool:
    """Recognize an already consumed nudge between a search result and its answer."""
    if index < 2 or index + 1 >= len(history):
        return False
    nudge = history[index]
    call_message, result = history[index - 2 : index]
    calls = call_message.get("tool_calls", [])
    return (
        nudge
        in ({"role": role, "content": SEARCH_ANSWER_NUDGE} for role in ("system", "developer"))
        and call_message["role"] == "assistant"
        and len(calls) == 1
        and search_queries(calls[0]) is not None
        and result["role"] == "tool"
        and result.get("tool_call_id") == calls[0]["id"]
        and history[index + 1]["role"] == "assistant"
    )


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


def split_completed_search_batch(
    messages: list[dict], index: int, history: list[dict], old_index: int
) -> list[dict] | None:
    """Undo OpenCodex's grouping of consecutive completed hosted search cells.

    The group must fit entirely inside this runtime's retained search/result
    pairs. Do not split new calls or a pending call, cross arbitrary messages,
    or move host tool results. The main reconciliation still validates every
    query, result body and alias, and discards all changes on any mismatch.
    """
    message = messages[index]
    calls = message.get("tool_calls", [])
    if message["role"] != "assistant" or message["content"] or len(calls) < 2:
        return None
    if index + len(calls) >= len(messages) or old_index + 2 * len(calls) > len(history):
        return None
    expanded = []
    for offset, call in enumerate(calls):
        if retained_search_nudge(history, old_index):
            old_index += 1
        if old_index + 1 >= len(history):
            return None
        old_message, old_result = history[old_index : old_index + 2]
        old_calls = old_message.get("tool_calls", [])
        result = messages[index + offset + 1]
        if (
            search_queries(call) is None
            or old_message["role"] != "assistant"
            or len(old_calls) != 1
            or search_queries(old_calls[0]) is None
            or old_result["role"] != "tool"
            or old_result.get("tool_call_id") != old_calls[0]["id"]
            or result["role"] != "tool"
            or result.get("tool_call_id") != call["id"]
        ):
            return None
        expanded.extend(({**message, "tool_calls": [call]}, result))
        old_index += 2
    return expanded


def reconcile_search_history(messages: list[dict], history: list[dict]) -> list[dict]:
    """Return a canonical copy only if the entire overlapping prefix is equivalent.

    The sidecar drops commentary preceding a search and rewrites a one-element
    queries array as query. A later client turn replays its hosted ws_* cell ID.
    That ID can be reconciled only for an already completed, adjacent call/result
    pair with the exact retained result or OpenCodex's exact missing-result
    placeholder. In the latter case retain our own already-observed result,
    never invent a result or dispatch another search. This cannot settle a
    pending host call.
    OpenCodex's exact forced-answer nudge can also disappear on the next turn.
    Restore it only after its completed search pair, and still match the following
    assistant message. Other instructions may not be omitted or changed.
    Consecutive completed hosted cells can arrive grouped into one assistant
    message and adjacent results. Split that known group before comparing pairs;
    this never makes multiple new or pending host calls acceptable.
    Short prefixes are useful only for exact cached retries. The caller must still
    enforce the full prefix and pending-call checks on any cache miss.
    """
    original = messages
    aligned = []
    consumed_aliases: set[str] = set()
    old_index = index = 0
    while index < len(messages) and old_index < len(history):
        expected, received = history[old_index], messages[index]
        if expected == received:
            aligned.append(expected)
            old_index += 1
            index += 1
            continue
        if received["role"] == "assistant" and retained_search_nudge(history, old_index):
            # The following answer/call still has to match. If it does not, the
            # entire reconciliation is discarded, including earlier aliases.
            aligned.append(expected)
            old_index += 1
            continue
        old_calls, new_calls = expected.get("tool_calls", []), received.get("tool_calls", [])
        if len(new_calls) > 1:
            expanded = split_completed_search_batch(messages, index, history, old_index)
            if expanded is None:
                return original
            messages = messages[:index] + expanded + messages[index + len(new_calls) + 1 :]
            continue
        if (
            expected["role"] != "assistant"
            or received["role"] != "assistant"
            or len(old_calls) != 1
            or len(new_calls) != 1
            or received["content"] not in ("", expected["content"])
        ):
            return original
        old_call, new_call = old_calls[0], new_calls[0]
        queries = search_queries(old_call)
        if queries is None or search_queries(new_call) != queries:
            return original
        if old_call["id"] != new_call["id"]:
            alias = new_call["id"]
            if (
                not isinstance(alias, str)
                or not re.fullmatch(r"ws_[a-f0-9]{32}", alias)
                or alias in consumed_aliases
                or index + 1 >= len(messages)
                or old_index + 1 >= len(history)
            ):
                return original
            old_result, new_result = history[old_index + 1], messages[index + 1]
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
                return original
            consumed_aliases.add(alias)
            aligned.extend((expected, old_result))
            old_index += 2
            index += 2
            continue
        aligned.append(expected)
        old_index += 1
        index += 1
    return aligned + messages[index:]
