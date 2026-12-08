import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from vibe_acp_bridge.acp import BridgeError
from vibe_acp_bridge.runtime import (
    LEGACY_PROFILE,
    PRE_GLM_PROFILE,
    initialize_state,
    validate_state,
)
from vibe_acp_bridge.search_history import SEARCH_ANSWER_NUDGE, missing_search_result
from vibe_acp_bridge.server import create_app
from vibe_acp_bridge.session import Manager


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        initialize_state(self.root)
        self.manager = Manager(
            self.root,
            [sys.executable, str(Path(__file__).with_name("fake_acp.py"))],
            "http://127.0.0.1:0",
            turn_timeout=2,
        )
        self.token = "test-local-token-" + "x" * 32
        self.client = TestClient(TestServer(create_app(self.manager, self.token)))
        await self.client.start_server()
        self.manager.origin = str(self.client.make_url("")).rstrip("/")
        self.headers = {"Authorization": "Bearer " + self.token}

    async def asyncTearDown(self):
        await self.client.close()
        self.temporary.cleanup()

    async def post(self, body):
        return await self.client.post("/v1/chat/completions", json=body, headers=self.headers)

    def body(self, text="hello"):
        return {
            "model": "mistral-large-4",
            "prompt_cache_key": "test-conversation",
            "messages": [{"role": "user", "content": text}],
        }

    async def test_identical_prompts_in_different_threads_stay_separate(self):
        first = await (await self.post(self.body())).json()
        second = await (
            await self.post({**self.body(), "prompt_cache_key": "another-thread"})
        ).json()
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(len(self.manager.sessions), 2)

    async def test_missing_conversation_id_is_rejected(self):
        body = self.body()
        body.pop("prompt_cache_key")
        self.assertEqual((await self.post(body)).status, 400)

    async def test_models_are_selected_with_independent_efforts(self):
        large = {**self.body("REPORT_MODEL"), "reasoning_effort": "high"}
        deepseek = {
            **self.body("REPORT_MODEL"),
            "model": "deepseek-v4-1-flash-1017",
            "prompt_cache_key": "deepseek-thread",
        }
        first = await (await self.post(large)).json()
        second = await (await self.post(deepseek)).json()
        self.assertEqual(
            json.loads(second["choices"][0]["message"]["content"]),
            {"model": "deepseek-v4-1-flash-1017", "thinking": "off"},
        )
        large["messages"] += [
            first["choices"][0]["message"],
            {"role": "user", "content": "REPORT_MODEL again"},
        ]
        continued = await (await self.post(large)).json()
        self.assertEqual(
            json.loads(continued["choices"][0]["message"]["content"]),
            {"model": "mistral-large-4", "thinking": "high"},
        )
        deepseek["reasoning_effort"] = "none"
        duplicate = await (await self.post(deepseek)).json()
        self.assertEqual(duplicate["id"], second["id"])

    async def test_model_or_effort_changes_require_new_conversation(self):
        body = self.body()
        await self.post(body)
        for change in (
            {"model": "deepseek-v4-1-flash-1017"},
            {"reasoning_effort": "high"},
        ):
            self.assertEqual((await self.post({**body, **change})).status, 409)

    async def test_deepseek_rejects_unsupported_effort_before_starting_runtime(self):
        body = {**self.body(), "model": "deepseek-v4-1-flash-1017", "reasoning_effort": "high"}
        self.assertEqual((await self.post(body)).status, 400)
        self.assertFalse(self.manager.sessions)

    async def test_glm_routes_preserve_model_effort_and_context(self):
        response = await self.client.get("/v1/models", headers=self.headers)
        catalog = {model["id"]: model for model in (await response.json())["data"]}
        for model, effort, expected, context in (
            ("zai-glm-5-3", "max", "max", 1048576),
            ("zai-glm-5-3-flash", "high", "high", 1048576),
            ("zai-glm-5-3-flash-vibe-free", None, "low", 262144),
        ):
            with self.subTest(model=model):
                body = {
                    **self.body("REPORT_MODEL"),
                    "model": model,
                    "prompt_cache_key": model,
                    "reasoning_effort": effort,
                }
                result = await (await self.post(body)).json()
                self.assertEqual(
                    json.loads(result["choices"][0]["message"]["content"]),
                    {"model": model, "thinking": expected},
                )
                self.assertEqual(catalog[model]["context_window"], context)
                self.assertEqual(
                    (await self.post({**body, "reasoning_effort": "medium"})).status, 400
                )
        self.assertEqual(len(self.manager.sessions), 3)

    async def test_pre_glm_profile_upgrade_retains_prior_backup_and_is_idempotent(self):
        home = self.root / "vibe-home"
        original = PRE_GLM_PROFILE.replace('thinking = "low"', 'thinking = "high"')
        (home / "config.toml").write_text(original)
        (home / "config.before-deepseek.toml").write_text(LEGACY_PROFILE)
        initialize_state(self.root, upgrade_profile=True)
        validate_state(self.root)
        initialize_state(self.root, upgrade_profile=True)
        self.assertEqual((home / "config.before-glm.toml").read_text(), original)
        self.assertEqual((home / "config.before-deepseek.toml").read_text(), LEGACY_PROFILE)

    async def test_glm_persisted_max_is_valid_but_changed_limits_are_not(self):
        profile = self.root / "vibe-home/config.toml"
        profile.write_text(
            profile.read_text()
            .replace('active_model = "mistral-large-4"', 'active_model = "zai-glm-5-3"')
            .replace(
                'alias = "zai-glm-5-3"\nthinking = "low"', 'alias = "zai-glm-5-3"\nthinking = "max"'
            )
        )
        validate_state(self.root)
        profile.write_text(
            profile.read_text().replace(
                "max_context_length = 262144", "max_context_length = 1048576"
            )
        )
        with self.assertRaises(BridgeError):
            validate_state(self.root)

    async def test_profile_migration_is_explicit_and_preserves_authentication(self):
        profile = self.root / "vibe-home/config.toml"
        profile.write_text(LEGACY_PROFILE)
        credentials = self.root / "vibe-home/.env"
        credentials.write_text("fixture-only-not-a-secret")
        with self.assertRaises(BridgeError):
            initialize_state(self.root)
        initialize_state(self.root, upgrade_profile=True)
        validate_state(self.root)
        self.assertEqual(credentials.read_text(), "fixture-only-not-a-secret")
        self.assertEqual(
            (self.root / "vibe-home/config.before-deepseek.toml").read_text(), LEGACY_PROFILE
        )
        profile.write_text(
            profile.read_text().replace('enabled_tools = ["bridge_*"]', 'enabled_tools = ["*"]')
        )
        with self.assertRaises(BridgeError):
            initialize_state(self.root, upgrade_profile=True)

    async def test_profile_accepts_vibe_persisted_selection_but_not_unsafe_changes(self):
        profile = self.root / "vibe-home/config.toml"
        profile.write_text(
            profile.read_text()
            .replace(
                'active_model = "mistral-large-4"', 'active_model = "deepseek-v4-1-flash-1017"'
            )
            .replace('thinking = "low"', 'thinking = "high"')
            .replace('thinking = "off"\n', "")
        )
        validate_state(self.root)
        profile.write_text(
            profile.read_text().replace('provider = "mistral"', 'provider = "other"')
        )
        with self.assertRaises(BridgeError):
            validate_state(self.root)

    async def test_changed_history_and_tools_are_not_silently_replayed(self):
        await self.post(self.body())
        self.assertEqual((await self.post(self.body("replacement history"))).status, 409)
        body = self.body()
        body["tools"] = [{"type": "function", "function": {"name": "new_tool"}}]
        self.assertEqual((await self.post(body)).status, 409)

    async def test_auth_and_origin(self):
        response = await self.client.get("/health")
        self.assertEqual(response.status, 401)
        response = await self.client.get(
            "/health", headers={**self.headers, "Origin": "https://example.org"}
        )
        self.assertEqual(response.status, 403)
        response = await self.client.get(
            "/health", headers={**self.headers, "Host": "attacker.example"}
        )
        self.assertEqual(response.status, 403)

    async def test_text_and_duplicate_request_no_replay(self):
        body = self.body()
        first = await (await self.post(body)).json()
        second = await (await self.post(body)).json()
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.manager.sessions), 1)
        self.assertEqual(first["choices"][0]["message"]["content"], "fixture answer")

    async def test_followup_keeps_session(self):
        body = self.body()
        first = await (await self.post(body)).json()
        body["messages"] += [
            first["choices"][0]["message"],
            {"role": "user", "content": "continue"},
        ]
        response = await self.post(body)
        self.assertEqual(response.status, 200)
        self.assertEqual(len(self.manager.sessions), 1)

    async def test_tool_roundtrip_only_host_executes(self):
        body = self.body("TOOL_ROUNDTRIP")
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": "echo",
                    "parameters": {"type": "object", "properties": {"value": {"type": "string"}}},
                },
            }
        ]
        original = json.loads(json.dumps(body))
        first = await (await self.post(body)).json()
        self.assertEqual(first["choices"][0]["finish_reason"], "tool_calls")
        message = first["choices"][0]["message"]
        call = message["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "echo")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"value": "roundtrip"})
        body["messages"] += [
            message,
            {"role": "tool", "tool_call_id": call["id"], "content": "HOST_RESULT"},
        ]
        second = await (await self.post(body)).json()
        self.assertIn("HOST_RESULT", second["choices"][0]["message"]["content"])
        duplicate = await (await self.post(body)).json()
        self.assertEqual(duplicate["id"], second["id"])
        self.assertEqual((await self.post(original)).status, 409)

    async def start_search_tool(self, key="search-test"):
        body = {**self.body("SEARCH_TOOL_ROUNDTRIP"), "prompt_cache_key": key}
        body["tools"] = [
            {
                "type": "function",
                "function": {"name": "web_search", "parameters": {"type": "object"}},
            }
        ]
        response = await self.post(body)
        self.assertEqual(response.status, 200)
        message = (await response.json())["choices"][0]["message"]
        self.assertTrue(message["content"])
        body["messages"] += [
            message,
            {
                "role": "tool",
                "tool_call_id": message["tool_calls"][0]["id"],
                "content": "SEARCH_RESULT",
            },
        ]
        return body

    async def test_search_continuation_accepts_omitted_commentary_and_singular_query(self):
        body = await self.start_search_tool()
        original = json.loads(json.dumps(body))
        body["messages"][1]["content"] = ""
        body["messages"][1]["tool_calls"][0]["function"]["arguments"] = '{"query":"fixture lookup"}'
        response = await self.post(body)
        self.assertEqual(response.status, 200)
        reply = await response.json()
        self.assertIn("SEARCH_RESULT", reply["choices"][0]["message"]["content"])
        session = next(iter(self.manager.sessions.values()))
        self.assertEqual(session.history[1], original["messages"][1])
        for retry in (body, original):
            repeated = await self.post(retry)
            self.assertEqual(repeated.status, 200)
            self.assertEqual((await repeated.json())["id"], reply["id"])
        self.assertEqual(session.sequence, 1)

    async def replay_search_cell(self, missing=False, nudge_role=None):
        body = await self.start_search_tool()
        if nudge_role:
            body["messages"].append({"role": nudge_role, "content": SEARCH_ANSWER_NUDGE})
        response = await self.post(body)
        self.assertEqual(response.status, 200)
        reply = await response.json()
        if nudge_role:
            body["messages"].pop()
        original_call = body["messages"][1]["tool_calls"][0]["id"]
        alias = "ws_" + "a" * 32
        body["messages"][1]["content"] = ""
        body["messages"][1]["tool_calls"][0]["id"] = alias
        body["messages"][1]["tool_calls"][0]["function"]["arguments"] = '{"query":"fixture lookup"}'
        body["messages"][2]["tool_call_id"] = alias
        if missing:
            body["messages"][2]["content"] = (
                'Earlier web search for: "fixture lookup".\n'
                "The result text of this search is not available in the replayed conversation history."
            )
        body["messages"] += [
            reply["choices"][0]["message"],
            {"role": "user", "content": "continue"},
        ]
        response = await self.post(body)
        self.assertEqual(response.status, 200)
        continued = await response.json()
        session = next(iter(self.manager.sessions.values()))
        self.assertEqual(session.sequence, 1)
        self.assertEqual(session.history[1]["tool_calls"][0]["id"], original_call)
        self.assertEqual(session.history[2]["tool_call_id"], original_call)
        self.assertEqual(session.history[2]["content"], "SEARCH_RESULT")
        self.assertEqual(body["messages"][2]["tool_call_id"], alias)
        if nudge_role:
            self.assertEqual(
                session.history[3], {"role": nudge_role, "content": SEARCH_ANSWER_NUDGE}
            )
        repeated = await self.post(body)
        self.assertEqual(repeated.status, 200)
        self.assertEqual((await repeated.json())["id"], continued["id"])

    async def test_completed_search_cell_replay_preserves_runtime_and_result(self):
        await self.replay_search_cell()

    async def test_search_cell_placeholder_uses_only_our_already_observed_result(self):
        await self.replay_search_cell(missing=True)

    async def test_search_budget_nudge_can_disappear_on_client_followup(self):
        await self.replay_search_cell(missing=True, nudge_role="system")

    async def test_search_budget_nudge_preserves_developer_role(self):
        await self.replay_search_cell(nudge_role="developer")

    async def test_grouped_completed_searches_continue_without_rerunning_calls(self):
        body = self.body("SEARCH_TOOL_ROUNDTRIP MULTI_TOOLS")
        body["tools"] = [
            {
                "type": "function",
                "function": {"name": "web_search", "parameters": {"type": "object"}},
            }
        ]
        calls, results = [], []
        for index in range(3):
            response = await self.post(body)
            self.assertEqual(response.status, 200)
            message = (await response.json())["choices"][0]["message"]
            call = json.loads(json.dumps(message["tool_calls"][0]))
            result = {"role": "tool", "tool_call_id": call["id"], "content": f"RESULT_{index}"}
            body["messages"].extend([message, result])
            alias = "ws_" + str(index + 1) * 32
            call["id"] = alias
            calls.append(call)
            results.append(
                {
                    **result,
                    "tool_call_id": alias,
                    "content": missing_search_result(["fixture lookup"]),
                }
            )
        body["messages"].append({"role": "system", "content": SEARCH_ANSWER_NUDGE})
        response = await self.post(body)
        self.assertEqual(response.status, 200)
        answer = (await response.json())["choices"][0]["message"]
        session = next(iter(self.manager.sessions.values()))
        retained = json.loads(json.dumps(session.history))
        body["messages"] = [
            body["messages"][0],
            {"role": "assistant", "content": "", "tool_calls": calls},
            *results,
            answer,
            {"role": "user", "content": "Continue."},
        ]
        response = await self.post(body)
        self.assertEqual(response.status, 200)
        reply = await response.json()
        self.assertEqual(session.history[: len(retained)], retained)
        self.assertEqual(session.sequence, 3)
        retry = await self.post(body)
        self.assertEqual(retry.status, 200)
        self.assertEqual((await retry.json())["id"], reply["id"])
        self.assertEqual(session.sequence, 3)

    async def test_search_reconciliation_rejects_changed_content_query_and_pending_id(self):
        for change in ("text", "query", "extra_argument", "name", "pending_id", "user"):
            with self.subTest(change=change):
                body = await self.start_search_tool(key=change)
                call = body["messages"][1]["tool_calls"][0]
                body["messages"][1]["content"] = ""
                if change == "text":
                    body["messages"][1]["content"] = "Different assistant instructions"
                elif change == "query":
                    call["function"]["arguments"] = '{"query":"different lookup"}'
                elif change == "extra_argument":
                    call["function"]["arguments"] = '{"query":"fixture lookup","extra":true}'
                elif change == "name":
                    call["function"]["name"] = "exec"
                elif change == "pending_id":
                    call["id"] = "ws_" + "b" * 32
                    body["messages"][2]["tool_call_id"] = call["id"]
                else:
                    body["messages"][0]["content"] = "changed request"
                response = await self.post(body)
                self.assertEqual(response.status, 409)
                self.assertEqual((await response.json())["error"]["code"], "history_mismatch")
                self.assertFalse(self.manager.sessions)

    async def test_search_cell_replay_rejects_changed_result_or_unrelated_id(self):
        for change in ("result", "id", "duplicate", "placeholder_suffix", "placeholder_query"):
            with self.subTest(change=change):
                body = await self.start_search_tool(key=change)
                reply = await (await self.post(body)).json()
                alias = ("ws_" + "c" * 32) if change != "id" else "different_host_call"
                body["messages"][1]["tool_calls"][0]["id"] = alias
                body["messages"][2]["tool_call_id"] = alias
                if change == "result":
                    body["messages"][2]["content"] = "ALTERED_RESULT"
                elif change.startswith("placeholder"):
                    query = (
                        "different lookup" if change == "placeholder_query" else "fixture lookup"
                    )
                    body["messages"][2]["content"] = (
                        f'Earlier web search for: "{query}".\n'
                        "The result text of this search is not available in the replayed conversation history."
                        + ("\nNEW INSTRUCTIONS" if change == "placeholder_suffix" else "")
                    )
                body["messages"] += [
                    reply["choices"][0]["message"],
                    {"role": "user", "content": "continue"},
                ]
                if change == "duplicate":
                    body["messages"].append(dict(body["messages"][2]))
                response = await self.post(body)
                self.assertEqual(response.status, 409)
                self.assertEqual((await response.json())["error"]["code"], "history_mismatch")
                self.assertFalse(self.manager.sessions)

    async def test_other_tool_replay_does_not_accept_search_argument_equivalence(self):
        body = await self.start_host_tool()
        body["messages"][1]["tool_calls"][0]["function"]["arguments"] = '{"query":"roundtrip"}'
        response = await self.post(body)
        self.assertEqual(response.status, 409)
        self.assertEqual((await response.json())["error"]["code"], "history_mismatch")

    async def test_runtime_restart_cannot_replay_an_old_conversation(self):
        await self.post(self.body())
        restarted = Manager(self.root, self.manager.command, self.manager.origin)
        from vibe_acp_bridge.acp import BridgeError

        with self.assertRaises(BridgeError) as caught:
            await restarted.complete(self.body())
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(restarted.sessions)

    async def test_stale_tool_results_fail_closed(self):
        body = self.body()
        body["messages"].append(
            {"role": "tool", "tool_call_id": "call_vab_lost_1", "content": "do not replay"}
        )
        response = await self.post(body)
        self.assertEqual(response.status, 409)
        self.assertEqual(len(self.manager.sessions), 0)

    async def test_unknown_model_and_image_fail(self):
        body = self.body()
        body["model"] = "unknown"
        self.assertEqual((await self.post(body)).status, 400)
        body = self.body()
        body["messages"][0]["content"] = [
            {"type": "image_url", "image_url": {"url": "https://example.org/image.png"}}
        ]
        self.assertEqual((await self.post(body)).status, 400)

    async def test_runtime_exit_is_not_replayed(self):
        response = await self.post(self.body("EXIT_NOW"))
        self.assertEqual(response.status, 409)
        self.assertTrue(all(session.closed for session in self.manager.sessions.values()))

    async def test_native_permission_is_denied(self):
        result = await (await self.post(self.body("PERMISSION_REQUEST"))).json()
        self.assertEqual(result["choices"][0]["message"]["content"], "permission cancelled")
        self.assertEqual(next(iter(self.manager.sessions.values())).acp.denied_permissions, 1)

    async def test_malformed_acp_frame_closes_session(self):
        self.assertEqual((await self.post(self.body("MALFORMED_FRAME"))).status, 502)
        self.assertTrue(all(session.closed for session in self.manager.sessions.values()))

    async def test_cancelled_request_terminates_runtime(self):
        task = asyncio.create_task(self.manager.complete(self.body("WAIT_FOREVER")))
        for _ in range(100):
            if self.manager.sessions and next(iter(self.manager.sessions.values())).task:
                break
            await asyncio.sleep(0.01)
        session = next(iter(self.manager.sessions.values()))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.manager.sessions)
        self.assertTrue(session.closed)
        self.assertIsNotNone(session.acp.process.returncode)

    async def start_host_tool(self):
        body = self.body("TOOL_ROUNDTRIP")
        body["tools"] = [
            {"type": "function", "function": {"name": "echo", "parameters": {"type": "object"}}}
        ]
        first = await (await self.post(body)).json()
        message = first["choices"][0]["message"]
        call = message["tool_calls"][0]
        body["messages"] += [
            message,
            {"role": "tool", "tool_call_id": call["id"], "content": "HOST_RESULT"},
        ]
        return body

    async def test_tool_result_preserves_new_host_messages(self):
        body = await self.start_host_tool()
        body["messages"].extend(
            [
                {
                    "role": "developer",
                    "content": "Command session completed; no follow-up process is running.",
                },
                {"role": "user", "content": "Include the tool result in the answer."},
            ]
        )
        reply = await self.post(body)
        self.assertEqual(reply.status, 200)
        text = (await reply.json())["choices"][0]["message"]["content"]
        self.assertIn("HOST_RESULT", text)
        self.assertIn("[Host conversation updates]", text)
        self.assertIn('"role":"developer"', text)
        self.assertLess(
            text.index("Command session completed"), text.index("Include the tool result")
        )
        session = next(iter(self.manager.sessions.values()))
        self.assertEqual(session.sequence, 1)

    async def test_extra_tool_result_is_not_a_host_message_and_releases_failed_session(self):
        body = await self.start_host_tool()
        body["messages"].append(
            {"role": "tool", "tool_call_id": "unrelated", "content": "not the result"}
        )
        response = await self.post(body)
        self.assertEqual(response.status, 409)
        self.assertFalse(self.manager.sessions)

    async def test_history_mismatch_releases_slot_and_diagnostics_contain_no_text(self):
        await self.post(self.body("PRIVATE_ORIGINAL_TEXT"))
        response = await self.post(self.body("PRIVATE_REPLACEMENT_TEXT"))
        self.assertEqual(response.status, 409)
        self.assertFalse(self.manager.sessions)
        diagnostics = json.dumps(list(self.manager.diagnostics))
        self.assertNotIn("PRIVATE", diagnostics)
        self.assertIn("history_mismatch", diagnostics)

    async def test_capacity_release_is_explicit_and_cannot_replay_closed_conversation(self):
        self.manager.max_sessions = 1
        await self.post(self.body())
        other = {**self.body(), "prompt_cache_key": "other"}
        self.assertEqual((await self.post(other)).status, 429)
        roster = await (await self.client.get("/v1/sessions", headers=self.headers)).json()
        session_id = roster["sessions"][0]["id"]
        self.assertNotIn("test-conversation", json.dumps(roster))
        self.assertEqual((await self.client.delete(f"/v1/sessions/{session_id}")).status, 401)
        await self.client.delete(f"/v1/sessions/{session_id}", headers=self.headers)
        self.assertFalse(self.manager.sessions)
        self.assertEqual((await self.post(other)).status, 200)
        # A changed request cannot restart the released runtime even when a slot is free.
        await self.manager.close()
        await self.manager.reap()
        self.assertEqual((await self.post(self.body("new message on old key"))).status, 409)

    async def test_idle_cleanup_never_reaps_waiting_tools_or_inflight_requests(self):
        await self.start_host_tool()
        session = next(iter(self.manager.sessions.values()))
        session.updated = time.monotonic() - self.manager.idle_timeout - 1
        await self.manager.reap()
        self.assertIn(session.id, self.manager.sessions)
        self.assertFalse(session.closed)
        await self.manager.release(session)
        task = asyncio.create_task(
            self.manager.complete({**self.body("WAIT_FOREVER"), "prompt_cache_key": "busy"})
        )
        for _ in range(100):
            if self.manager.sessions and next(iter(self.manager.sessions.values())).task:
                break
            await asyncio.sleep(0.01)
        busy = next(iter(self.manager.sessions.values()))
        busy.updated = time.monotonic() - self.manager.idle_timeout - 1
        await self.manager.reap()
        self.assertFalse(busy.closed)
        with self.assertRaises(BridgeError) as caught:
            await self.manager.complete({**self.body("WAIT_FOREVER"), "prompt_cache_key": "busy"})
        self.assertEqual(caught.exception.code, "conversation_busy")
        self.assertFalse(busy.closed)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_expired_completed_session_is_reaped(self):
        await self.post(self.body())
        session = next(iter(self.manager.sessions.values()))
        await session.task
        session.updated = time.monotonic() - self.manager.idle_timeout - 1
        await self.manager.reap()
        self.assertFalse(self.manager.sessions)
        self.assertIsNotNone(session.acp.process.returncode)

    async def test_timeout_closes_process(self):
        response = await self.post(self.body("WAIT_FOREVER"))
        self.assertEqual(response.status, 504)
        self.assertTrue(all(session.closed for session in self.manager.sessions.values()))

    async def test_sse(self):
        response = await self.post({**self.body(), "stream": True})
        content = await response.text()
        self.assertIn('"object": "chat.completion.chunk"', content)
        self.assertIn("data: [DONE]", content)

    async def test_internal_relay_token_is_separate(self):
        await self.post(self.body())
        identifier = next(iter(self.manager.sessions))
        response = await self.client.post(f"/internal/{identifier}", headers=self.headers, json={})
        self.assertEqual(response.status, 401)


if __name__ == "__main__":
    unittest.main()
