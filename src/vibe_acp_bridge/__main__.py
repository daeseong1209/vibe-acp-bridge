import argparse
import asyncio
import json
import math
import os
import subprocess
from pathlib import Path

from aiohttp import web

from .models import MODELS
from .runtime import initialize_state, validate_state
from .server import create_app
from .session import Manager, Session


def main():
    parser = argparse.ArgumentParser(
        description="Official Vibe ACP → local Chat Completions bridge"
    )
    parser.add_argument("command", choices=["init", "doctor", "serve"])
    parser.add_argument(
        "--state-dir", type=Path, default=Path.home() / ".local/state/vibe-acp-bridge"
    )
    parser.add_argument("--vibe-command", default="vibe-acp")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--model", choices=MODELS, default="mistral-large-4")
    parser.add_argument(
        "--reasoning-effort",
        choices=sorted({effort for model in MODELS.values() for effort in model.efforts}),
    )
    parser.add_argument("--upgrade-profile", action="store_true")
    parser.add_argument("--max-sessions", type=int, default=8)
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=86400,
        help="Completed-session idle timeout in seconds (default: 86400, 24 hours)",
    )
    parser.add_argument(
        "--response-timeout",
        type=float,
        default=600,
        help="ACP response inactivity limit in seconds",
    )
    parser.add_argument(
        "--tool-timeout", type=float, default=600, help="Limit for each host tool result in seconds"
    )
    args = parser.parse_args()
    if args.upgrade_profile and args.command != "init":
        parser.error("--upgrade-profile is only valid with init")
    os.umask(0o077)
    root = args.state_dir.expanduser().absolute()
    if args.command == "init":
        initialize_state(root, upgrade_profile=args.upgrade_profile)
        print(f"Created private bridge state: {root}")
        print(
            f"Authenticate with official Vibe using VIBE_HOME={root / 'vibe-home'} and vibe-acp --setup."
        )
        return
    validate_state(root)
    if not 1024 <= args.port <= 65535:
        parser.error("port must be 1024–65535")
    if not 1 <= args.max_sessions <= 32 or any(
        not math.isfinite(value) or value <= 0
        for value in (args.idle_timeout, args.response_timeout, args.tool_timeout)
    ):
        parser.error("max-sessions must be 1–32; timeouts must be finite and positive")
    runtime = subprocess.run(
        [args.vibe_command, "--version"], capture_output=True, text=True, timeout=15, check=True
    )
    if runtime.stdout.strip().split()[-1:] != ["3.2.1"]:
        parser.error(
            "This preview requires Vibe ACP 3.2.1. Upgrades require compatibility verification."
        )
    manager = Manager(
        root,
        [args.vibe_command],
        f"http://127.0.0.1:{args.port}",
        max_sessions=args.max_sessions,
        idle_timeout=args.idle_timeout,
        turn_timeout=args.response_timeout,
        tool_timeout=args.tool_timeout,
    )
    if args.command == "doctor":

        async def doctor():
            session = Session(manager, args.model, [], args.reasoning_effort)
            try:
                await session.start()
                print(
                    json.dumps(
                        {
                            "acp": 1,
                            "session": "created",
                            "model": session.model,
                            "reasoning_effort": session.effort,
                            "inference_called": False,
                        }
                    )
                )
            finally:
                await session.close()

        asyncio.run(doctor())
        return
    token = (root / "bridge.token").read_text().strip()
    web.run_app(
        create_app(manager, token),
        host="127.0.0.1",
        port=args.port,
        access_log=None,
        handler_cancellation=True,
    )


if __name__ == "__main__":
    main()
