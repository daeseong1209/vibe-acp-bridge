"""Explicit runtime profile: only host relay tools, never Vibe's native tools."""

import os
import secrets
import tomllib
from pathlib import Path

from .acp import BridgeError
from .models import MODELS

LEGACY_PROFILE = """# Managed by vibe-acp-bridge 0.1.0. Authentication is managed by official Vibe.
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
PRE_GLM_PROFILE = (
    LEGACY_PROFILE
    + """
[[models]]
name = "deepseek-v4-1-flash-1017"
provider = "mistral"
alias = "deepseek-v4-1-flash-1017"
# This verified route does not expose an adjustable reasoning control.
thinking = "off"
thinking_levels = ["off"]
max_context_length = 1048576
"""
)
PROFILE = PRE_GLM_PROFILE + "".join(
    f'''
[[models]]
name = "{model.id}"
provider = "mistral"
alias = "{model.id}"
thinking = "low"
thinking_levels = ["low", "high", "max"]
max_context_length = {model.context_window}
'''
    for model in MODELS.values()
    if model.id.startswith("zai-glm-")
)

PREVIOUS_PROFILES = (
    (PRE_GLM_PROFILE, "config.before-glm.toml"),
    (LEGACY_PROFILE, "config.before-deepseek.toml"),
)


def initialize_state(root: Path, *, upgrade_profile: bool = False):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    home = root / "vibe-home"
    home.mkdir(exist_ok=True, mode=0o700)
    profile = home / "config.toml"
    if not profile.exists():
        profile.write_text(PROFILE)
        profile.chmod(0o600)
    elif upgrade_profile:
        # Explicit migration of recognized managed profiles only. Never overwrite
        # unrecognized settings or authentication files.
        try:
            validate_state(root)
        except BridgeError as current_error:
            for previous, backup_name in PREVIOUS_PROFILES:
                try:
                    validate_state(root, profile_text=previous)
                except BridgeError:
                    continue
                backup = home / backup_name
                break
            else:
                raise current_error
            with backup.open("x") as output:
                output.write(profile.read_text())
            backup.chmod(0o600)
            profile.write_text(PROFILE)
    token = root / "bridge.token"
    if not token.exists():
        token.write_text(secrets.token_urlsafe(32) + "\n")
        token.chmod(0o600)
    validate_state(root)


def validate_state(root: Path, *, profile_text: str = PROFILE):
    actual = tomllib.loads((root / "vibe-home" / "config.toml").read_text())
    expected = tomllib.loads(profile_text)
    expected_models = {model["alias"]: model for model in expected["models"]}
    # Vibe persists the last model/effort pick. Each new session explicitly
    # selects and verifies its own model AND effort through ACP.
    if actual.get("active_model") in expected_models:
        actual["active_model"] = expected["active_model"]
    for model in actual.get("models", []):
        alias = model.get("alias")
        if alias in expected_models:
            allowed = {"off" if effort == "none" else effort for effort in MODELS[alias].efforts}
            if model.get("thinking") is None or model["thinking"] in allowed:
                model["thinking"] = expected_models[alias]["thinking"]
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
