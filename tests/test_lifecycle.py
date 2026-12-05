"""Regression tests for long tasks, independent sessions and failure cleanup."""

import asyncio
import contextlib
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from vibe_acp_bridge.acp import ACP, BridgeError
from vibe_acp_bridge.runtime import initialize_state
from vibe_acp_bridge.server import create_app
from vibe_acp_bridge.session import Manager, Session


def process_exited(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"
    except FileNotFoundError:
        return True


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        initialize_state(self.root)
        self.manager = Manager(
            self.root,
            [sys.executable, str(Path(__file__).with_name("fake_acp.py"))],
            "http://127.0.0.1:0",
            turn_timeout=2,
        )
        self.headers = {"Authorization": "Bearer " + "fixture-local-token-" * 3}
        self.client = TestClient(TestServer(create_app(self.manager, "fixture-local-token-" * 3)))
        await self.client.start_server()
        self.manager.origin = str(self.client.make_url("")).rstrip("/")

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    def body(self, text="hello", key="review", tools=False):
        body = {
            "model": "mistral-large-4",
            "prompt_cache_key": key,
            "messages": [{"role": "user", "content": text}],
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": "probe", "parameters": {"type": "object"}},
                }
            ]
        return body

    async def post(self, body):
        return await self.client.post("/v1/chat/completions", json=body, headers=self.headers)

    def append_result(self, body, reply):
        message = reply["choices"][0]["message"]
        body["messages"] += [
            message,
            {
                "role": "tool",
                "tool_call_id": message["tool_calls"][0]["id"],
                "content": "host result",
            },
        ]

    async def pending_tool(self, key="review"):
        body = self.body("TOOL_ROUNDTRIP", key, tools=True)
        self.append_result(body, await (await self.post(body)).json())
        return body

    async def test_progressing_tool_rounds_outlive_response_timeout(self):
        self.manager.turn_timeout = 0.5
        self.manager.tool_timeout = 2
        body = self.body("MULTI_TOOLS", tools=True)
        reply = await (await self.post(body)).json()
        for _ in range(3):
            self.append_result(body, reply)
            await asyncio.sleep(0.25)
            response = await self.post(body)
            self.assertEqual(response.status, 200)
            reply = await response.json()
        self.assertEqual(reply["choices"][0]["finish_reason"], "stop")
        self.assertEqual(next(iter(self.manager.sessions.values())).sequence, 3)

    async def test_latest_tool_reply_survives_other_conversations_cache_traffic(self):
        body = self.body("TOOL_ROUNDTRIP", tools=True)
        first = await (await self.post(body)).json()
        original = next(iter(self.manager.sessions.values()))
        other = self.body(key="other")
        for index in range(65):
            response = await self.post(other)
            self.assertEqual(response.status, 200)
            reply = await response.json()
            other["messages"] += [
                reply["choices"][0]["message"],
                {"role": "user", "content": f"next {index}"},
            ]
        response = await self.post(body)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), first)
        self.assertFalse(original.closed)
        self.assertEqual(original.sequence, 1)
        self.assertLessEqual(len(self.manager.replies), 64)
        self.append_result(body, first)
        self.assertEqual((await self.post(body)).status, 200)

    async def test_terminal_cause_is_preserved_in_first_response(self):
        request = asyncio.create_task(self.post(self.body("WAIT_FOREVER")))
        for _ in range(100):
            if self.manager.sessions and next(iter(self.manager.sessions.values())).task:
                break
            await asyncio.sleep(0.01)
        session = next(iter(self.manager.sessions.values()))
        await session.close(BridgeError("Fixture timeout", 504, "runtime_tool_timeout"))
        response = await request
        self.assertEqual(response.status, 504)
        self.assertEqual((await response.json())["error"]["code"], "runtime_tool_timeout")

    async def test_rpc_failure_while_host_works_closes_without_waiting_for_retry(self):
        body = self.body("TOOL_ROUNDTRIP RPC_ERROR_WITH_TOOL_PENDING", tools=True)
        self.append_result(body, await (await self.post(body)).json())
        session = next(iter(self.manager.sessions.values()))
        (session.directory / "finish-pending").touch()
        for _ in range(100):
            if not self.manager.sessions:
                break
            await asyncio.sleep(0.01)
        self.assertFalse(self.manager.sessions)
        self.assertIsNotNone(session.acp.process.returncode)
        response = await self.post(body)
        self.assertEqual(response.status, 409)
        self.assertIn("acp_error", await response.text())
        self.assertNotIn("PRIVATE_UPSTREAM_DETAIL", await response.text())

    async def test_terminal_cause_is_preserved_during_startup(self):
        entered = asyncio.Event()

        async def delayed(_):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(Session, "start", delayed):
            request = asyncio.create_task(self.post(self.body()))
            await asyncio.wait_for(entered.wait(), 1)
            session = next(iter(self.manager.sessions.values()))
            await session.close(BridgeError("Fixture startup failure", 502, "acp_error"))
            response = await request
        self.assertEqual(response.status, 502)
        self.assertEqual((await response.json())["error"]["code"], "acp_error")
        self.assertFalse(self.manager.sessions)

    async def test_unknown_stop_reason_is_not_reflected_to_client(self):
        response = await self.post(self.body("BAD_STOP_REASON"))
        self.assertEqual(response.status, 502)
        self.assertNotIn("PRIVATE_UPSTREAM_DETAIL", await response.text())
        self.assertFalse(self.manager.sessions)

    async def test_thought_and_tool_status_progress_reset_inactivity_without_exposing_thoughts(
        self,
    ):
        self.manager.turn_timeout = 0.25
        for marker in ("THOUGHT_PROGRESS", "STATUS_PROGRESS"):
            with self.subTest(marker=marker):
                response = await self.post(self.body(marker, marker))
                self.assertEqual(response.status, 200)
                reply = await response.json()
                self.assertEqual(reply["choices"][0]["message"]["content"], "fixture answer")

    async def test_timeout_after_reasoning_stops_records_only_activity_metadata(self):
        self.manager.turn_timeout = 0.25
        response = await self.post(self.body("THOUGHT_PROGRESS STALL_AFTER_PROGRESS"))
        self.assertEqual(response.status, 504)
        diagnostic = self.manager.diagnostics[-1]
        self.assertEqual(diagnostic["reason"], "response_timeout")
        self.assertEqual(diagnostic["last_runtime_event"], "agent_thought_chunk")
        self.assertEqual(diagnostic["runtime_events"], 8)
        self.assertGreaterEqual(diagnostic["response_idle_seconds"], 0.2)
        self.assertNotIn("PRIVATE_THOUGHT_FIXTURE", json.dumps(diagnostic))
        self.assertFalse(self.manager.sessions)

    async def test_slow_startup_does_not_block_existing_tool_results(self):
        body = await self.pending_tool()
        entered, release = asyncio.Event(), asyncio.Event()
        original = Session.start

        async def delayed(session):
            entered.set()
            await release.wait()
            await original(session)

        with patch.object(Session, "start", delayed):
            task = asyncio.create_task(self.post(self.body(key="new")))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                existing = await asyncio.wait_for(self.post(body), 1)
                self.assertEqual(existing.status, 200)
                duplicate = await self.post(self.body(key="new"))
                self.assertEqual(duplicate.status, 409)
                self.assertEqual((await duplicate.json())["error"]["code"], "conversation_busy")
                starting = next(s for s in self.manager.sessions.values() if s.key == "new")
                starting.updated = time.monotonic() - self.manager.idle_timeout - 1
                await self.manager.reap()
                self.assertFalse(starting.closed)
            finally:
                release.set()
                self.assertEqual((await task).status, 200)

    async def test_slow_cleanup_does_not_block_existing_tool_results(self):
        await self.post(self.body(key="expired"))
        expired = next(iter(self.manager.sessions.values()))
        body = await self.pending_tool()
        expired.updated = time.monotonic() - self.manager.idle_timeout - 1
        entered, release = asyncio.Event(), asyncio.Event()
        original = expired.acp.close

        async def delayed(*args):
            entered.set()
            await release.wait()
            await original(*args)

        with patch.object(expired.acp, "close", delayed):
            cleanup = asyncio.create_task(self.manager.reap())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertEqual((await asyncio.wait_for(self.post(body), 1)).status, 200)
            finally:
                release.set()
                await cleanup

    async def test_malformed_acp_responses_settle_and_remove_all_state(self):
        self.manager.turn_timeout = 10
        for marker in (
            "BAD_ERROR_NULL",
            "BAD_ERROR_LIST",
            "BAD_ERROR_CODE",
            "BAD_REPLY_ID",
            "BAD_UPDATE",
        ):
            with self.subTest(marker=marker):
                response = await asyncio.wait_for(self.post(self.body(marker, marker)), 2)
                self.assertEqual(response.status, 502)
                text = await response.text()
                self.assertNotIn("PRIVATE_UPSTREAM_DETAIL", text)
                self.assertIn("malformed_acp", text)
                self.assertFalse(self.manager.sessions)
                self.assertFalse(list(self.root.glob("session-*")))

    async def test_runtime_exit_also_terminates_surviving_child(self):
        original = ACP.close
        child_pid = None
        facts = {}

        async def observe(acp, *args):
            nonlocal child_pid
            child_pid = int((Path(acp.cwd) / "child.pid").read_text())
            await acp.process.wait()
            facts["parent_exited"] = acp.process.returncode is not None
            facts["same_group"] = os.getpgid(child_pid) == acp.process.pid
            await original(acp, *args)

        try:
            with patch.object(ACP, "close", observe):
                response = await self.post(self.body("EXIT_WITH_CHILD"))
            self.assertEqual(response.status, 409)
            self.assertTrue(facts["parent_exited"])
            self.assertTrue(facts["same_group"])
            # A dead orphan may remain briefly as a zombie until PID 1 reaps it.
            for _ in range(100):
                if await asyncio.to_thread(process_exited, child_pid):
                    break
                await asyncio.sleep(0.01)
            else:
                self.fail("The runtime's child survived session cleanup")
            self.assertFalse(self.manager.sessions)
        finally:
            if child_pid:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, signal.SIGKILL)

    async def test_cancelling_cleanup_caller_does_not_abandon_cleanup(self):
        await self.post(self.body())
        session = next(iter(self.manager.sessions.values()))
        original = session.acp.close
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            entered.set()
            await release.wait()
            await original(*args)

        with patch.object(session.acp, "close", delayed):
            caller = asyncio.create_task(session.close())
            another_caller = None
            try:
                await asyncio.wait_for(entered.wait(), 1)
                caller.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await caller
                another_caller = asyncio.create_task(session.close())
                await asyncio.sleep(0)
                self.assertFalse(another_caller.done())
            finally:
                release.set()
                await asyncio.gather(caller, return_exceptions=True)
                if another_caller:
                    await another_caller
        self.assertIsNotNone(session.acp.process.returncode)
        self.assertFalse(session.directory.exists())
        self.assertFalse(self.manager.sessions)

    async def test_cancel_during_spawn_keeps_ownership_until_process_is_reaped(self):
        original = asyncio.create_subprocess_exec
        entered, release = asyncio.Event(), asyncio.Event()
        spawned = []

        async def delayed(*args, **kwargs):
            process = await original(*args, **kwargs)
            spawned.append(process)
            entered.set()
            await release.wait()
            return process

        with patch("vibe_acp_bridge.acp.asyncio.create_subprocess_exec", delayed):
            request = asyncio.create_task(self.manager.complete(self.body()))
            await entered.wait()
            request.cancel()
            await asyncio.sleep(0)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await request
        self.assertIsNotNone(spawned[0].returncode)
        self.assertFalse(self.manager.sessions)
        self.assertFalse(list(self.root.glob("session-*")))

    async def test_explicit_close_wakes_inflight_request(self):
        request = asyncio.create_task(self.post(self.body("WAIT_FOREVER")))
        for _ in range(100):
            if self.manager.sessions and next(iter(self.manager.sessions.values())).task:
                break
            await asyncio.sleep(0.01)
        session = next(iter(self.manager.sessions.values()))
        await session.close()
        response = await asyncio.wait_for(request, 1)
        self.assertEqual(response.status, 409)
        self.assertFalse(self.manager.sessions)

    async def test_tool_result_timeout_is_bounded_and_reason_survives_retry(self):
        self.manager.tool_timeout = 0.1
        body = await self.pending_tool()
        for _ in range(100):
            if not self.manager.sessions:
                break
            await asyncio.sleep(0.01)
        self.assertFalse(self.manager.sessions)
        response = await self.post(body)
        self.assertEqual(response.status, 409)
        self.assertIn("tool_timeout", await response.text())
        self.assertFalse(list(self.root.glob("session-*")))

    async def test_sse_immediate_failures_preserve_http_status(self):
        self.manager.max_sessions = 1
        await self.post(self.body())
        response = await self.post({**self.body(key="second"), "stream": True})
        self.assertEqual(response.status, 429)
        self.assertEqual((await response.json())["error"]["code"], "session_capacity")
        missing = self.body()
        missing.pop("prompt_cache_key")
        response = await self.post({**missing, "stream": True})
        self.assertEqual(response.status, 400)

    async def test_malformed_client_role_returns_400_without_new_session(self):
        body = self.body()
        body["messages"][0]["role"] = []
        response = await self.post(body)
        self.assertEqual(response.status, 400)
        self.assertFalse(self.manager.sessions)

    async def test_invalid_timeout_configuration_is_rejected(self):
        for value in (float("nan"), float("inf"), 0, -1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Manager(self.root, [], "http://127.0.0.1:0", tool_timeout=value)

    async def test_relay_timeout_tracks_host_result_deadline(self):
        self.manager.tool_timeout = 720
        await self.pending_tool()
        session = next(iter(self.manager.sessions.values()))
        descriptor = json.loads((session.directory / "relay.json").read_text())
        self.assertGreater(descriptor["timeout_seconds"], self.manager.tool_timeout)
        self.assertNotIn("VIBE_MCP_SERVERS", session.acp.env)

    async def test_runtime_ending_or_failing_with_pending_tool_closes_conversation(self):
        for marker, code in (
            ("END_WITH_TOOL_PENDING", "runtime_stopped_with_pending_tool"),
            ("FAIL_WITH_TOOL_PENDING", "runtime_tool_failed"),
            ("FAIL_WITH_TOOL_PENDING PROGRAM_TIMEOUT", "runtime_tool_timeout"),
        ):
            with self.subTest(marker=marker):
                body = self.body("TOOL_ROUNDTRIP " + marker, marker, tools=True)
                self.append_result(body, await (await self.post(body)).json())
                session = next(iter(self.manager.sessions.values()))
                (session.directory / "finish-pending").touch()
                for _ in range(100):
                    if not self.manager.sessions:
                        break
                    await asyncio.sleep(0.01)
                self.assertFalse(self.manager.sessions)
                response = await self.post(body)
                self.assertEqual(response.status, 409)
                self.assertIn(code, await response.text())
                self.assertIsNotNone(session.acp.process.returncode)

    async def test_http_disconnect_cleans_up_before_response_headers(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                payload = json.dumps(
                    {**self.body("WAIT_FOREVER", str(stream)), "stream": stream}
                ).encode()
                _, writer = await asyncio.open_connection("127.0.0.1", self.client.server.port)
                request = (
                    f"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{self.client.server.port}\r\n"
                    f"Authorization: {self.headers['Authorization']}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(payload)}\r\n\r\n"
                ).encode() + payload
                writer.write(request)
                await writer.drain()
                for _ in range(100):
                    if self.manager.sessions and next(iter(self.manager.sessions.values())).task:
                        break
                    await asyncio.sleep(0.01)
                session = next(iter(self.manager.sessions.values()))
                writer.close()
                await writer.wait_closed()
                for _ in range(100):
                    if not self.manager.sessions:
                        break
                    await asyncio.sleep(0.01)
                self.assertFalse(self.manager.sessions)
                self.assertIsNotNone(session.acp.process.returncode)
                self.assertFalse(session.directory.exists())

    async def test_sse_disconnect_after_headers_cleans_up(self):
        with patch("vibe_acp_bridge.server.SSE_KEEPALIVE_SECONDS", 0.05):
            response = await self.post({**self.body("WAIT_FOREVER"), "stream": True})
            self.assertEqual(response.status, 200)
            session = next(iter(self.manager.sessions.values()))
            for _ in range(100):
                if session.task:
                    break
                await asyncio.sleep(0.01)
            response.close()
            for _ in range(100):
                if not self.manager.sessions:
                    break
                await asyncio.sleep(0.01)
            self.assertFalse(self.manager.sessions)
            self.assertIsNotNone(session.acp.process.returncode)

    async def test_sse_late_failure_is_reported_after_keepalive(self):
        self.manager.turn_timeout = 0.2
        with patch("vibe_acp_bridge.server.SSE_KEEPALIVE_SECONDS", 0.05):
            response = await self.post({**self.body("WAIT_FOREVER"), "stream": True})
            self.assertEqual(response.status, 200)
            text = await response.text()
        self.assertIn(": keepalive", text)
        self.assertIn('"code": "response_timeout"', text)
        self.assertNotIn("data: [DONE]", text)
        self.assertFalse(self.manager.sessions)
