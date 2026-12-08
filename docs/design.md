# Design and compatibility contract

## Why this boundary

Vibe is an agent, not a stateless model API. A thin HTTP wrapper cannot promise that Vibe and Codex share a conversation format or tool semantics. This preview makes the boundary explicit:

1. OpenCodex converts a Codex Responses request into Chat Completions.
2. The bridge validates the conversation ID, text messages, model, and function schemas.
3. One official Vibe ACP process owns one conversation. Model and thinking choices are acknowledged through `session/set_config_option`; a missing or substituted choice is an error.
4. The function schemas are exposed through a small MCP stdio process, supplied through ACP session initialization. It cannot execute functions. A call creates a pending host request and waits.
5. The HTTP response returns the corresponding OpenAI function call. Codex executes it according to its own permissions.
6. The next request provides the matching result, unblocking the same Vibe prompt.

The fixed profile permits execution only through `bridge_*` MCP tools. Native filesystem/shell names can remain visible in the runtime's program namespace, but their execution is denied by the profile. Unknown ACP client requests and permission requests are denied. The native Vibe system prompt remains present; this is not a byte-for-byte reproduction of a direct model API prompt.

## Sessions and failures

`prompt_cache_key` is used as an **exclusive conversation identifier**, not a shared cache grouping. The complete normalized history must extend the prior history. Tool-set, model, or reasoning changes require a new conversation. Eight sessions are retained by default; `--max-sessions` accepts 1–32. Completed sessions expire after 24 idle hours by default (`--idle-timeout`, 86400 seconds), checked both on admission and by a 30-second background sweep. Busy requests and pending tools are not idle. Terminal conversation failures immediately close their runtime and release the slot; a competing busy request cannot close another request's session.

The authenticated session list/close endpoints let an operator reclaim a stopped
task without restarting all conversations. The list contains opaque runtime IDs,
models, lifecycle counters and at most 32 mismatch diagnostics containing roles,
lengths and hashes, with no prompt text, tool arguments or raw conversation IDs.
Closing does not clear the durable replay ledger.

Admission reserves a slot under a short lock, then starts the runtime outside
that lock. A separate startup lock protects the shared Vibe configuration while
allowing existing conversations to return tool results. Starting sessions cannot
be expired as idle. Expiry marks sessions as closing atomically, then waits for
process cleanup outside the admission lock.

The `session/prompt` RPC spans all host tool rounds and has no cumulative time
limit. The host's outstanding completion request enforces an ACP-response
inactivity deadline, refreshed by message chunks, reasoning chunks and tool-status
updates; reasoning text is not stored or forwarded. The relay separately bounds
each host-tool result wait.
Both default to 600 seconds and are configurable. This preserves limits for a
stalled model or abandoned tool without terminating a progressing long task.

Official Vibe 3.2.1 has two shorter upstream limits: its default MCP call
timeout is 60 seconds, and `vibe/app_server/_runtime.py` hard-codes
`RustProgrammaticToolSettings(max_elapsed_ms=60_000)`. The local harness applies
that program budget to calls originating in a program. Raising the MCP timeout
through Vibe's environment configuration was tested and still produced an
explicit program-budget `tool_timeout`; that ineffective workaround is not used.
The runtime is not patched. A long blocking host tool therefore remains a known
compatibility limit. Promptly returning host job handles and using short polling
calls in separate programs reduces exposure, but is not guaranteed by the bridge.

Ending an ACP prompt or reporting a failed tool while its host result is still
pending closes the session and invalidates the result rather than fabricating a
successful completion or retrying a possibly executed tool. An upstream
`tool_timeout` is reported as `runtime_tool_timeout`, without forwarding raw
runtime error text. Other failures use `runtime_tool_failed` or
`runtime_stopped_with_pending_tool`. The relay's own loopback HTTP timeout follows
the configured bridge host-result deadline with a ten-second margin.

Session cleanup runs in an owned, shielded task. Cancelling an HTTP request or a
second close caller cannot cancel process cleanup. Startup retains ownership of
a subprocess even if its caller is cancelled before spawning finishes. Cleanup
signals the runtime's process group even after the parent exits, escalates to
SIGKILL for remaining group members, cancels reader/prompt tasks and removes the
private directory and session slot. No prompt is replayed.

ACP response shapes are validated before removing their pending futures.
Malformed errors and updates settle pending requests through a sanitized protocol
error instead of throwing an unhandled reader exception. In-memory diagnostics
retain up to 128 hashed conversation closure reasons and 32 diagnostic events;
this explains failed retries but is not session persistence. Immediate HTTP
admission errors keep their original 4xx status even when SSE was requested.

The retry cache holds at most 64 replies. Every live conversation pins its most
recent fingerprint (at most 32 pins), leaving older replies eligible for eviction.
A regression with 65 completed responses in a neighboring conversation confirms
that retrying a pending tool handoff returns the same call ID without executing
again or closing the original session. Consumed/lost tool-call replies remain
ineligible for retry, even if still cached.

A terminal prompt RPC failure starts owned cleanup immediately, including when
no completion request is open because the host is executing a tool. Session and
transport failures retain a sanitized cause so the first waiting request, startup
cancellation and later diagnostics do not replace it with a generic close error.
Unknown `stopReason` values are treated as malformed ACP output; only known
protocol enum values may appear in a client error, never arbitrary upstream text.
These additional regressions bring the local suite to 60 tests.

Tool replies can include chronological host updates in the same request. Exactly
one result must match the outstanding delivered call. New system, developer and
user messages are preserved as a separate MCP text block labeled
`[Host conversation updates]`; they are never dropped or passed off as tool stdout.
Additional assistant messages or mismatched/duplicate tool results are rejected.
Explicit MCP-to-host tool mappings distinguish actual relay tool names from the
host's nested helper names; native Vibe execution remains disabled.

Hosted search has a narrow wire compatibility layer. It reconciles only search
calls already present at the same position in this live session's history:
omitted commentary, equivalent `query` / one-element `queries`, and a completed
call/result pair replayed under one unique `ws_*` cell ID. A new ID cannot settle
a pending call. Query values/order and result text remain exact; the only
missing-result exception is OpenCodex's exact source-free placeholder for those
same queries, in which case the original result retained here is used. No new
result is fabricated and no search is dispatched again. Changed or appended
placeholder text, duplicate aliases, unrelated tool calls and altered user
messages still fail. Canonicalization precedes retry-cache lookup so equivalent
retries do not consume a tool result twice. A cache miss still requires the full
retained prefix and the existing pending-result validation.

When OpenCodex 2.100.14 exhausts its per-turn search budget, it appends a fixed
forced-answer developer instruction to the model iteration. That instruction
is not a client-visible conversation item, so the next Codex turn omits it.
The bridge restores only the exact known instruction it already retained,
immediately after a completed search pair and before a matching assistant
answer or call. Its original system/developer role is preserved. This does not
send the instruction or search again to Vibe; it reconstructs the already
consumed prefix so only genuinely new messages are delivered. Arbitrary missing
instructions, changed answers, and pending-call changes still fail. Reconciliation
uses separate positions in retained and incoming histories to support multiple
completed search turns without accepting edits elsewhere.

Consecutive hosted search cells are another wire boundary change: OpenCodex's
Responses parser collects them into one assistant tool-call batch and places the
rebuilt results after it. Before pairwise comparison, the bridge expands such a
group back into separate call/result pairs. This is allowed only for empty-text
assistant batches whose calls are all searches, whose adjacent results have
matching IDs in order, and whose corresponding search pairs are already fully
retained. Expansion cannot extend into a new or pending call, erase intervening
host messages, or reorder ordinary tools. The existing exact query/result/alias
checks then run on every pair. Any later mismatch discards the whole attempted
reconciliation. A pinned fixture from OpenCodex's actual parser and Chat adapter
tests this contract, in addition to the fake-ACP continuation/retry test.

Mismatch diagnostics record query-equivalence flags, ID categories and adjacent
message shapes/hashes, never queries, search results or instructions. The live
search probe exercises the actual Codex/OpenCodex sidecar and another turn in the
same ephemeral task; optional Markdown reading checks a host tool after search.
Repeated `--extra-query` arguments exercise the search-budget branch;
`--provider` selects a separately configured staging route without restarting
the shared bridge. The probe counts actual hosted queries so an ignored batch
request cannot be mistaken for coverage of that branch.
`--sequential-searches` instead requires one observed hosted cell for each query
to exercise grouping of separate searches.

In the pinned runtime, `bridge_host_N` is the configuration/permission name;
the program-callable route is `mcp_bridge.host_N`. The prompt uses that route
and distinguishes Vibe's program environment from the host's code-mode
environment. A host `exec` call carries JavaScript as an `input` string;
`tools`, `ALL_TOOLS`, `text` and nested host helpers belong in that string,
not in Vibe's program globals. Missing host globals in Vibe do not justify
falling back to its disabled `file_system` or `process` tools. The opt-in
`scripts/verify_codex_tools.py` exercises actual Codex discovery, two separate
host commands and the resulting final answer without teaching the test prompt
how to use the bridge.

### Tool-handoff regression checks (2026-12-05)

Actual Codex 0.174.0 → OpenCodex 2.100.14 → official Vibe ACP 3.2.1 tests used
an isolated directory containing a harmless text fixture. DeepSeek V4.1 Flash
(`none`) and GLM 5.3 (`low`) each read the fixture, ran a two-second Python
command, and counted the fixture's bytes through three separate host shell
invocations. All six commands exited successfully and both models returned the
exact requested final marker. Bridge counters showed three host tool calls per
session, no denied native permission requests, and no history mismatches.

A separate real-runtime GLM probe returned a fixture tool result together with
a developer message requesting a new final marker; the final answer matched
that message. Local fixture tests also cover appended developer/user messages,
extra tool-result rejection, failure cleanup, explicit capacity reclamation,
and protection of busy requests and pending tools from idle eviction.

These checks reproduce the repaired tool-result shape and verify actual client
tool routing. They do not establish the original cause of every historical
DeepSeek transcript mismatch. Prefix rewriting, context compaction and changed
tool sets still fail explicitly; no history checks were disabled to make these
tests pass. Multi-day reliability remains unmeasured.

The 2026-12-06 local regression suite adds progressing multi-tool turns beyond a
scaled response deadline, slow-start/slow-cleanup isolation, orphan-child cleanup,
malformed ACP frames, cancellation during spawn and cleanup, HTTP disconnects
before and after SSE headers, per-tool timeouts, closure-cause retention, and
correct HTTP status for immediate SSE failures. A follow-up reproduction showed
that ignoring reasoning/status updates could falsely time out an active runtime;
regressions now cover that progress and a real stall after progress stops. Closure
diagnostics retain event type/count and elapsed idle time without reasoning text. `scripts/verify_long_turn.py` is
an explicit paid check for a real turn lasting over ten minutes; CI never runs it.

The model registry is explicit. Each ACP session selects and acknowledges both
its model and its resolved effort, including default effort, so a previous
session's persisted selection is not inherited. Vibe 3.2.1 applies these picks
to its session override layer as well as saving the user preference. The managed
profile accepts only known model selections and efforts; tool and provider
settings remain checked. DeepSeek's exposed `none` maps to ACP `off`.
GLM's `low`, `high`, and `max` pass through unchanged. Standard GLM routes
advertise 1,048,576 tokens; the separate Flash `vibe-free` route advertises
262,144. No alias substitution joins those routes.

There is no transparent process restart, transcript reconstruction, or resume from disk. A failure or restart must not turn an already-executed tool into a second execution. Unknown bridge call IDs receive HTTP 409. A private atomic ledger retains only conversation-ID hashes and refuses reuse after a restart; it stores no prompts or credentials. A duplicate current request can reuse its cached response, but a completed function call is not re-emitted. Idle sessions are live conversations too: restarting a service with only idle sessions still breaks their next user turn. Use an isolated instance for intermediate validation and drain or explicitly coordinate all shared-session interruptions before deployment.

## Upgrade procedure

1. Keep the current executable and `uv.lock`; install a candidate runtime separately.
2. Run all protocol, cancellation, auth-boundary, and tool-result tests.
3. Run `doctor` against the candidate in a throwaway Vibe home, updating the allowlisted version only in a development branch.
4. Manually test text, two tool rounds, continuation, rejection, timeout, disconnect, and runtime exit with a test workspace.
5. Observe both API and Vibe usage before/after a tiny live request. Do not infer billing from a successful HTTP response or a model's name.
6. Record results and only then change the supported version. Keep rollback possible. Do not perform automatic runtime upgrades or automatic paid CI calls.

## Before calling this stable

- Controlled ledger rotation (session list/close endpoints are implemented).
- Reliable incremental streaming, usage accounting, and documented limits on generation.
- Broader actual Codex-client coverage, including tool discovery and context compaction.
- Session recovery with acknowledgement/reconciliation of potentially executed host tools.
- OS containment for the official runtime, without claiming tool filtering alone is a sandbox.
- Multi-day soak tests and version-pair compatibility records. No claim of long-term reliability before those exist.

## License and implementation provenance

The bridge is an independent implementation against public ACP and MCP message shapes. It does not vendor another bridge's source or alter Mistral's runtime. The official runtime must be installed separately under its own license.
