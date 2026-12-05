"""Explicit runtime profile: only host relay tools, never Vibe's native tools."""

import os
import secrets
import tomllib
from pathlib import Path

from .acp import BridgeError

PROFILE = """# Managed by vibe-acp-bridge 0.1.0. Authentication is managed by official Vibe.
active_model = "mistral-large-4"
enabled_tools = ["bridge_*"]
disabled_skills = ["*"]
enable_connectors = false
enable_subagents = false
enable_background_processes = false
enable_update_checks = false
enable_telemetry = false
include_project_context = false
include_commit_signature = false
outside_workdir = "deny"
# Only the inert MCP relay is eligible; Codex still executes/approves host tools.
default_approval_policy = "auto-approve"
strict_config = true

[session_logging]
enabled = false

[[models]]
name = "mistral-large-4"
provider = "mistral"
alias = "mistral-large-4"
thinking = "low"
"""


def initialize_state(root: Path):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    home = root / "vibe-home"
    home.mkdir(exist_ok=True, mode=0o700)
    profile = home / "config.toml"
    if not profile.exists():
        profile.write_text(PROFILE)
        profile.chmod(0o600)
    token = root / "bridge.token"
    if not token.exists():
        token.write_text(secrets.token_urlsafe(32) + "\n")
        token.chmod(0o600)
    validate_state(root)


def validate_state(root: Path):
    actual = tomllib.loads((root / "vibe-home" / "config.toml").read_text())
    expected = tomllib.loads(PROFILE)
    # Vibe rewrites TOML formatting and persists the selected thinking level.
    for model in actual.get("models", []):
        if model.get("thinking") in {"low", "medium", "high"}:
            model["thinking"] = "low"
    if actual != expected:
        raise BridgeError(
            "Runtime profile changed. Review it before replacing the managed profile.", 500
        )
    for path in (root, root / "vibe-home", root / "bridge.token", root / "vibe-home/config.toml"):
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise BridgeError(
                "State directory and private files must be owner-only, without symlinks.", 500
            )


def runtime_environment(home: Path) -> dict[str, str]:
    permitted = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR")
    env = {key: os.environ[key] for key in permitted if key in os.environ}
    # No MISTRAL_API_KEY, arbitrary VIBE_* overrides, or proxy variables are inherited.
    env["VIBE_HOME"] = str(home)
    env["VIBE_ENABLE_TELEMETRY"] = "false"
    env["VIBE_ENABLE_UPDATE_CHECKS"] = "false"
    return env
