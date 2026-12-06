"""Opt-in paid check of actual Codex -> OpenCodex -> Vibe host-tool routing.

Uses a fresh ephemeral Codex task and a disposable text fixture. No provider
credentials are read. Never run automatically in CI. Model exit code zero alone
is not success: require host command results and the unread fixture's nonce.
"""

import argparse
import json
import os
import secrets
import signal
import subprocess
import tempfile
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model", required=True, choices=["deepseek-v4-1-flash-1017", "zai-glm-5-3"]
    )
    args = parser.parse_args()
    effort = "none" if args.model.startswith("deepseek-") else "low"
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="vibe-codex-tools-") as directory:
        root = Path(directory).resolve()
        nonce = "HOST_READ_" + secrets.token_hex(12)
        (root / "fixture.txt").write_text(nonce + "\n")
        prompt = (
            "Check this workspace using two separate sequential tool calls: first run pwd, "
            "then read fixture.txt with cat. Wait for each result. If any tool fails, stop "
            "and report the failure; do not retry or use another route. After both succeed, "
            "reply with exactly the content of fixture.txt, with no Markdown, explanation "
            "or other text. Do not guess it. "
            "Do not change files, use the network, or create agents."
        )
        process = subprocess.Popen(
            [
                "codex",
                "--no-daemon",
                "exec",
                "-C",
                str(root),
                "--skip-git-repo-check",
                "--ephemeral",
                "--json",
                "--sandbox",
                "read-only",
                "-m",
                "vibe-acp/" + args.model,
                "-c",
                f'model_reasoning_effort="{effort}"',
                prompt,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        try:
            output, _ = process.communicate(timeout=180)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                output, _ = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                output, _ = process.communicate()
        except BaseException:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
            raise
        events = []
        for line in output.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        items = [e["item"] for e in events if e.get("type") == "item.completed"]
        commands = [item for item in items if item.get("type") == "command_execution"]
        command_outputs = [item.get("aggregated_output", "").strip() for item in commands]
        answers = [item.get("text", "") for item in items if item.get("type") == "agent_message"]
        checks = {
            "process_success": process.returncode == 0,
            "turn_completed": any(e.get("type") == "turn.completed" for e in events),
            "host_commands_success": len(commands) == 2
            and all(item.get("exit_code") == 0 for item in commands),
            "pwd_verified": str(root) in command_outputs,
            "file_read_verified": nonce in command_outputs,
            "final_verified": bool(answers) and answers[-1].strip() == nonce,
            "no_tool_denial": "tool_denied" not in output,
            "no_error_events": not any(e.get("type") in {"error", "turn.failed"} for e in events),
        }
        passed = all(checks.values())
        print(
            json.dumps(
                {
                    "model": args.model,
                    "passed": passed,
                    "elapsed_seconds": round(time.monotonic() - started, 1),
                    "host_commands": len(commands),
                    "final_contains_nonce": bool(answers) and nonce in answers[-1],
                    "checks": checks,
                }
            ),
            flush=True,
        )
        return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
