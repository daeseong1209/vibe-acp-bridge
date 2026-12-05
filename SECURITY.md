# Security boundaries

The preview is for one trusted local user. It is not a multi-user service, OS sandbox, or a supported public network endpoint.

- Bind only to IPv4 loopback; require a random bearer token for health, models, inference, and session list/close operations.
- Reject browser `Origin` headers and unexpected HTTP hosts. No CORS permissions are granted.
- Use separate random tokens for the per-session internal MCP relay.
- Use owner-only state directories and credential files outside Git. Refuse symlinks for managed security-critical state paths.
- Keep provider credentials in the official Vibe home. They are never sent to OpenCodex; OpenCodex gets only the local bridge token.
- Launch official Vibe in an empty private session directory with a fixed, audited profile and a restricted environment. Native tools, connectors, skills, and subagents are excluded. Only the bridge's inert MCP tools are enabled.
- The profile allows those inert relay calls without a Vibe prompt. This does not authorize execution: the host receives an ordinary function call and applies its own permissions. Unexpected ACP permission requests are denied.
- The official runtime remains trusted code with the OS permissions of the account running it. Tool filtering is not kernel-level isolation. For stronger containment, run the runtime under a dedicated OS account/container and validate the MCP transport there.
- Do not expose a private runtime directory to untrusted users. Vibe may create its own diagnostics/state there even though bridge logging excludes runtime output and prompts.
- Never automatically replay a prompt after an uncertain failure: a host tool may already have acted. Fail with an explicit session error.

Potential issues should be reported privately through the repository's security reporting feature if available. Never post API keys, bridge tokens, prompts containing private data, or complete runtime state in an issue.
