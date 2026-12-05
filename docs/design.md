# Design and compatibility contract

## Why this boundary

Vibe is an agent, not a stateless model API. A thin HTTP wrapper cannot promise that Vibe and Codex share a conversation format or tool semantics. This preview makes the boundary explicit:

1. OpenCodex converts a Codex Responses request into Chat Completions.
2. The bridge validates the conversation ID, text messages, model, and function schemas.
3. One official Vibe ACP process owns one conversation. Model and thinking choices are acknowledged through `session/set_config_option`; a missing or substituted choice is an error.
4. The function schemas are exposed through a small MCP stdio process. It cannot execute functions. A call creates a pending host request and waits.
5. The HTTP response returns the corresponding OpenAI function call. Codex executes it according to its own permissions.
6. The next request provides the matching result, unblocking the same Vibe prompt.

The fixed profile enables only `bridge_*` MCP tools. The runtime's native filesystem/shell tools cannot be selected through that profile. Unknown ACP client requests and permission requests are denied. The native Vibe system prompt remains present; this is not a byte-for-byte reproduction of a direct model API prompt.

## Sessions and failures

`prompt_cache_key` is used as an **exclusive conversation identifier**, not a shared cache grouping. The complete normalized history must extend the prior history. Tool-set, model, or reasoning changes require a new conversation. At most four sessions are retained, with a one-hour idle cutoff checked on new requests.

The model registry is explicit. Each ACP session selects and acknowledges both
its model and its resolved effort, including default effort, so a previous
session's persisted selection is not inherited. Vibe 3.2.1 applies these picks
to its session override layer as well as saving the user preference. The managed
profile accepts only known model selections and efforts; tool and provider
settings remain checked. DeepSeek's exposed `none` maps to ACP `off`.
GLM's `low`, `high`, and `max` pass through unchanged. Standard GLM routes
advertise 1,048,576 tokens; the separate Flash `vibe-free` route advertises
262,144. No alias substitution joins those routes.

There is no transparent process restart, transcript reconstruction, or resume from disk. A failure or restart must not turn an already-executed tool into a second execution. Unknown bridge call IDs receive HTTP 409. A private atomic ledger retains only conversation-ID hashes and refuses reuse after a restart; it stores no prompts or credentials. A duplicate current request can reuse its cached response, but a completed function call is not re-emitted.

## Upgrade procedure

1. Keep the current executable and `uv.lock`; install a candidate runtime separately.
2. Run all protocol, cancellation, auth-boundary, and tool-result tests.
3. Run `doctor` against the candidate in a throwaway Vibe home, updating the allowlisted version only in a development branch.
4. Manually test text, two tool rounds, continuation, rejection, timeout, disconnect, and runtime exit with a test workspace.
5. Observe both API and Vibe usage before/after a tiny live request. Do not infer billing from a successful HTTP response or a model's name.
6. Record results and only then change the supported version. Keep rollback possible. Do not perform automatic runtime upgrades or automatic paid CI calls.

## Before calling this stable

- Explicit session reset/list endpoints and controlled ledger rotation.
- Reliable incremental streaming, usage accounting, and documented limits on generation.
- Broader actual Codex-client coverage, including tool discovery and context compaction.
- Session recovery with acknowledgement/reconciliation of potentially executed host tools.
- OS containment for the official runtime, without claiming tool filtering alone is a sandbox.
- Multi-day soak tests and version-pair compatibility records. No claim of long-term reliability before those exist.

## License and implementation provenance

The bridge is an independent implementation against public ACP and MCP message shapes. It does not vendor another bridge's source or alter Mistral's runtime. The official runtime must be installed separately under its own license.
