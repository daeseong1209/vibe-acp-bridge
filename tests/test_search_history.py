import copy
import json
import unittest
from pathlib import Path

from vibe_acp_bridge.search_history import (
    SEARCH_ANSWER_NUDGE,
    missing_search_result,
    reconcile_search_history,
)
from vibe_acp_bridge.session import normalize_messages


class GroupedSearchHistoryTests(unittest.TestCase):
    def setUp(self):
        # Generated with installed OpenCodex 2.100.14's parseRequest() and
        # messagesToChatFormat(): three consecutive hosted web_search_call cells
        # become one assistant batch, followed by three placeholder results.
        fixture = Path(__file__).parent / "fixtures/opencodex_2_100_14_grouped_search.json"
        self.replayed = normalize_messages(json.loads(fixture.read_text()))
        self.history = [self.replayed[0]]
        for index, call in enumerate(self.replayed[1]["tool_calls"]):
            original = copy.deepcopy(call)
            original["id"] = f"original_{index}"
            self.history.extend(
                [
                    {
                        "role": "assistant",
                        "content": f"Searching {index}.\n",
                        "tool_calls": [original],
                    },
                    {"role": "tool", "tool_call_id": original["id"], "content": f"Result {index}."},
                ]
            )
        self.history.extend(
            [
                {"role": "system", "content": SEARCH_ANSWER_NUDGE},
                self.replayed[-2],
            ]
        )

    def test_actual_opencodex_grouped_replay_matches_sequential_retained_searches(self):
        untouched = copy.deepcopy(self.replayed)
        self.assertEqual(
            reconcile_search_history(self.replayed, self.history),
            self.history + [self.replayed[-1]],
        )
        self.assertEqual(self.replayed, untouched)

    def test_grouping_accepts_a_mix_of_exact_results_and_placeholders(self):
        incoming = copy.deepcopy(self.replayed)
        incoming[3]["content"] = self.history[4]["content"]
        self.assertEqual(
            reconcile_search_history(incoming, self.history), self.history + [incoming[-1]]
        )

    def test_grouping_preserves_known_nudge_between_completed_pairs(self):
        history = copy.deepcopy(self.history)
        history.insert(3, {"role": "developer", "content": SEARCH_ANSWER_NUDGE})
        self.assertEqual(
            reconcile_search_history(self.replayed, history), history + [self.replayed[-1]]
        )

    def test_partial_group_followed_by_single_search_keeps_order(self):
        incoming = copy.deepcopy(self.replayed)
        last_call = incoming[1]["tool_calls"].pop()
        incoming.insert(4, {"role": "assistant", "content": "", "tool_calls": [last_call]})
        self.assertEqual(
            reconcile_search_history(incoming, self.history), self.history + [incoming[-1]]
        )

    def test_group_cannot_consume_new_search_beyond_retained_prefix(self):
        for length in (3, 5, 6):
            with self.subTest(retained_messages=length):
                history = self.history[:length]
                self.assertIs(reconcile_search_history(self.replayed, history), self.replayed)

    def test_grouping_never_accepts_changed_or_missing_calls_results_or_answers(self):
        for change in (
            "query",
            "order",
            "result",
            "missing_result",
            "result_order",
            "duplicate_id",
            "ordinary_tool",
            "commentary",
            "answer",
            "extra_call",
            "id",
        ):
            with self.subTest(change=change):
                incoming = copy.deepcopy(self.replayed)
                calls = incoming[1]["tool_calls"]
                if change == "query":
                    calls[1]["function"]["arguments"] = '{"query":"different"}'
                elif change == "order":
                    calls.reverse()
                elif change == "result":
                    incoming[3]["content"] += " extra instructions"
                elif change == "missing_result":
                    incoming.pop(3)
                elif change == "result_order":
                    incoming[2], incoming[3] = incoming[3], incoming[2]
                elif change == "duplicate_id":
                    calls[1]["id"] = calls[0]["id"]
                    incoming[3]["tool_call_id"] = calls[0]["id"]
                elif change == "ordinary_tool":
                    calls[1]["function"]["name"] = "read_file"
                elif change == "commentary":
                    incoming[1]["content"] = "New instructions."
                elif change == "answer":
                    incoming[-2]["content"] += " altered"
                elif change == "extra_call":
                    calls.append(copy.deepcopy(calls[-1]))
                    incoming.insert(5, copy.deepcopy(incoming[4]))
                elif change == "id":
                    calls[1]["id"] = "unrelated"
                    incoming[3]["tool_call_id"] = "unrelated"
                self.assertIs(reconcile_search_history(incoming, self.history), incoming)

    def test_group_cannot_complete_a_pending_search_or_erase_other_messages(self):
        for change in ("pending", "instruction", "user"):
            with self.subTest(change=change):
                history = copy.deepcopy(self.history)
                if change == "pending":
                    history = history[:6]  # Third search has no observed result.
                else:
                    history.insert(
                        3,
                        {
                            "role": "system" if change == "instruction" else "user",
                            "content": "Do not discard me.",
                        },
                    )
                self.assertIs(reconcile_search_history(self.replayed, history), self.replayed)

    def test_repeated_grouped_search_turns_remain_separate(self):
        second = copy.deepcopy(self.replayed[1:])
        for index, call in enumerate(second[0]["tool_calls"]):
            call["id"] = "ws_" + str(index + 4) * 32
            second[index + 1]["tool_call_id"] = call["id"]
        second_history = copy.deepcopy(self.history[1:])
        for index in range(3):
            second_history[index * 2]["tool_calls"][0]["id"] += "_second"
            second_history[index * 2 + 1]["tool_call_id"] += "_second"
        history = self.history + [self.replayed[-1]] + second_history
        incoming = self.replayed + second
        self.assertEqual(reconcile_search_history(incoming, history), history + [incoming[-1]])


class SearchHistoryTests(unittest.TestCase):
    def setUp(self):
        self.queries = ["fixture plot", "fixture author", "fixture publisher", "fixture volumes"]
        self.history = [
            {"role": "system", "content": "Keep host instructions."},
            {"role": "user", "content": "Find the fixture."},
            {
                "role": "assistant",
                "content": "Searching.\n",
                "tool_calls": [
                    {
                        "id": "original",
                        "type": "function",
                        "function": {
                            "name": "web_search",
                            "arguments": json.dumps({"queries": self.queries}),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "original", "content": "Retained search result."},
            {"role": "system", "content": SEARCH_ANSWER_NUDGE},
            {"role": "assistant", "content": "The fixture answer."},
        ]
        self.replayed = copy.deepcopy(self.history)
        self.replayed.pop(4)
        alias = "ws_" + "a" * 32
        self.replayed[2]["content"] = ""
        self.replayed[2]["tool_calls"][0]["id"] = alias
        self.replayed[3].update(tool_call_id=alias, content=missing_search_result(self.queries))
        self.additions = [
            {"role": "developer", "content": "New host guidance."},
            {"role": "user", "content": "Read the Markdown file."},
        ]

    def test_batched_search_restores_only_retained_nudge_and_preserves_new_messages(self):
        incoming = self.replayed + self.additions
        untouched = copy.deepcopy(incoming)
        self.assertEqual(
            reconcile_search_history(incoming, self.history), self.history + self.additions
        )
        self.assertEqual(incoming, untouched)

    def test_multiple_completed_search_turns_restore_each_nudge(self):
        second_history = copy.deepcopy(self.history[1:])
        second_history[1]["tool_calls"][0]["id"] = "second"
        second_history[2]["tool_call_id"] = "second"
        second_replay = copy.deepcopy(self.replayed[1:])
        second_replay[1]["tool_calls"][0]["id"] = "ws_" + "b" * 32
        second_replay[2]["tool_call_id"] = "ws_" + "b" * 32
        history = self.history + second_history
        incoming = self.replayed + second_replay + self.additions
        self.assertEqual(reconcile_search_history(incoming, history), history + self.additions)

    def test_nudge_omission_never_hides_changes_elsewhere(self):
        for index in (0, 1, 4):
            with self.subTest(index=index):
                incoming = copy.deepcopy(self.replayed + self.additions)
                incoming[index]["content"] += " changed"
                self.assertIs(reconcile_search_history(incoming, self.history), incoming)

    def test_only_exact_known_nudge_after_completed_search_can_be_omitted(self):
        for change in ("text", "role", "tool", "result_id", "position"):
            with self.subTest(change=change):
                history = copy.deepcopy(self.history)
                incoming = copy.deepcopy(self.replayed + self.additions)
                if change == "text":
                    history[4]["content"] += " Additional policy."
                elif change == "role":
                    history[4]["role"] = "user"
                elif change == "tool":
                    history[2]["tool_calls"][0]["function"]["name"] = "read_file"
                    incoming[2:4] = copy.deepcopy(history[2:4])
                elif change == "result_id":
                    history[3]["tool_call_id"] = "unrelated"
                    incoming[2:4] = copy.deepcopy(history[2:4])
                elif change == "position":
                    history.insert(4, {"role": "user", "content": "Intervening request."})
                    incoming.insert(4, copy.deepcopy(history[4]))
                self.assertIs(reconcile_search_history(incoming, history), incoming)

    def test_changed_nudge_is_not_replaced_with_old_instruction(self):
        incoming = copy.deepcopy(self.history + self.additions)
        incoming[4]["content"] += " changed"
        self.assertIs(reconcile_search_history(incoming, self.history), incoming)

    def test_missing_answer_cannot_be_skipped_with_nudge(self):
        incoming = self.replayed[:-1] + self.additions
        self.assertIs(reconcile_search_history(incoming, self.history), incoming)

    def test_original_nudge_and_short_retry_prefix_are_preserved(self):
        self.assertEqual(reconcile_search_history(self.history, self.history), self.history)
        # Reconcile only the supplied overlap; Session.complete still requires
        # the full retained prefix if this is not an exact cached request.
        self.assertEqual(
            reconcile_search_history(self.replayed[:4], self.history), self.history[:4]
        )

    def test_pending_host_call_after_nudge_is_preserved(self):
        history = copy.deepcopy(self.history)
        history[5] = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "pending",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":"fixture.md"}',
                    },
                }
            ],
        }
        result = {"role": "tool", "tool_call_id": "pending", "content": "file contents"}
        incoming = self.replayed[:4] + [copy.deepcopy(history[5]), result]
        self.assertEqual(reconcile_search_history(incoming, history), history + [result])
        incoming[4]["tool_calls"][0]["id"] = "replaced"
        self.assertIs(reconcile_search_history(incoming, history), incoming)
