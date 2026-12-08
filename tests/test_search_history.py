import copy
import json
import unittest

from vibe_acp_bridge.search_history import (
    SEARCH_ANSWER_NUDGE,
    missing_search_result,
    reconcile_search_history,
)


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
