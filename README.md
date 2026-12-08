# vibe-acp-bridge

An experimental local bridge for using the **official Mistral Vibe ACP runtime** as an OpenCodex model provider.

```text
Codex → OpenCodex → local Chat Completions API → official vibe-acp
  ↑                                                   │
  └──── function call ← inert MCP host-tool relay ─────┘
```

The bridge does not call Mistral's inference API or imitate Vibe request metadata. Vibe handles authentication, inference, and its own session state. Function calls return to Codex for execution under the client's existing permissions. The bridge itself never runs client-supplied shell commands or file operations.

**Status: experimental, single-user, Linux/POSIX only.** A successful smoke test is not evidence of month-long reliability. Do not treat this as an official Mistral or OpenCodex integration.

## Verified baseline

- Official `vibe-acp` **3.2.1**, ACP v1; other versions fail the startup check.
- Python 3.12/3.13; dependencies recorded in `uv.lock`.
- Mistral Large 4, DeepSeek V4.1 Flash 1017, GLM 5.3, and GLM 5.3 Flash (standard and `vibe-free` routes); text input and sequential function calls.
- Manual live tests on 2026-12-05 through OpenCodex: the host received a function call, returned a fixed probe result, and Vibe included that result in its answer. Mistral Large 4, DeepSeek, and all three GLM routes passed. The account's Vibe usage increased; its API usage did not. DeepSeek's two-step probe used approximately $0.0031 of Vibe allowance; the three GLM probes together used approximately $0.0167. These are observations for that account and date, not billing guarantees. The listed context windows come from model metadata; these bridge tests were small requests, not 1M-token load tests.
- GLM ACP option acknowledgement passed for `low`, `high`, and `max` on all three routes. Paid tool-roundtrip tests covered GLM 5.3 at `low`, Flash at `max`, and Flash `vibe-free` at `high`. Vibe usage also increased during the `vibe-free` probe; do not infer zero cost from the route's name.
- Follow-up tests on 2026-12-05 used actual Codex 0.174.0 through OpenCodex 2.100.14. DeepSeek (`none`) and GLM 5.3 (`low`) each completed three separate host shell calls and returned the required final marker. Neither session recorded denied native permissions or history mismatches. A separate GLM test confirmed that a tool result accompanied by a new developer message reaches the official runtime and affects the final answer. These bounded tests cover the repaired tool handoff, not arbitrary long-running conversations or context compaction.

- On 2026-12-06, the manual long-turn probe completed 24 sequential fixture calls with 620 seconds of total host-result delay: DeepSeek finished in 715.4 seconds and GLM 5.3 in 669.3 seconds, both with the exact final marker. Each individual tool wait was about 26 seconds. This verifies a progressing turn beyond ten minutes, not support for an individual tool blocking over the upstream 60-second limit. The local regression suite has 60 Python tests; CI passes on Python 3.12 and 3.13, plus 13 quota-link tests.
- On 2026-12-07, corrected the program tool mapping from the configuration spelling `bridge_host_N` to the callable `mcp_bridge.host_N`, and explained that Codex's `tools`, `ALL_TOOLS` and `text` belong inside the host `exec` input string. A reported task had instead tried disabled Vibe native tools and received `tool_denied`. Fresh actual-Codex DeepSeek and GLM tests each completed `pwd`, read a random fixture through host tools, and returned its value. One GLM run passed both commands but failed the exact final-text check; a fresh run with explicit plain-text output instructions passed all checks. These are bounded routing checks, not a guarantee that every future model tool choice will be correct.

To repeat the opt-in paid host-tool check against your configured OpenCodex provider:

```sh
uv run python scripts/verify_codex_tools.py --model deepseek-v4-1-flash-1017
uv run python scripts/verify_codex_tools.py --model zai-glm-5-3
```

The check creates an ephemeral Codex task in a temporary directory, requires two
successful host commands and the fixture's actual value, and fails on tool denial
or an incorrect final answer. It does not change Vibe permissions or replay an
existing task. Completed bridge sessions remain subject to normal idle cleanup.

Hosted search compatibility was checked on 2026-12-08. OpenCodex's sidecar can
omit pre-search commentary, change a single-element `queries` array to `query`,
and replay a completed search under a hosted `ws_*` cell ID. The bridge now
reconciles these representations against the same live session's retained
history. An exact OpenCodex missing-result placeholder may reuse the result
already observed in that session. Changed queries, arbitrary result text,
pending-call ID changes and ordinary host-tool changes still fail closed.
This is not restoration after a bridge restart or context compaction. The
initial search-fix suite had 66 tests. Fresh GLM and DeepSeek checks both completed
a hosted search and a follow-up answer without a second search; GLM also passed the reported
Japanese manga query. To repeat the opt-in paid check:

```sh
uv run python scripts/verify_codex_search.py --model zai-glm-5-3 --check-files
```

`--check-files` adds a third turn that reads a disposable Markdown fixture through
Codex. The probe uses a fresh ephemeral app server; it does not restart the shared
bridge or replay another task.

A subsequent four-query report exposed a separate failure: after reaching its
search limit, OpenCodex adds a temporary forced-answer instruction that disappears
from the next client turn. The bridge now restores that exact already-consumed
instruction at its original search/result boundary; it still rejects changed
answers, user messages, arbitrary instructions and pending tool IDs. This fix
has 76 Python regression tests, including repeated search turns and equivalent
retries. The earlier single-query smoke tests did not cover this limit branch.
In an isolated bridge on 2026-12-08, actual Codex/OpenCodex checks passed a
four-query search, a follow-up without searching again, and a host command
reading a random Markdown fixture: GLM 5.3 in 175.3 seconds, DeepSeek in
105.1 seconds, with no reported errors or denied native permissions. The GLM
check used the reported Japanese manga topic. These are bounded checks of this
failure path, not a long-duration reliability guarantee.

Another follow-up report exposed grouping of **separate** searches: OpenCodex
replays consecutive hosted search cells as one assistant message with several
calls, followed by their results. The bridge now splits that representation
only when the entire group matches completed search pairs retained by the same
live runtime. Query order, results and unique IDs are still checked; pending
searches, mixed ordinary tools, missing results and altered messages are rejected.
The regression suite now has 85 Python tests, including a wire fixture generated
by OpenCodex 2.100.14 itself and a three-search HTTP continuation/retry test.
Isolated actual-Codex probes on 2026-12-08 completed three separate searches,
a follow-up without another search, and a random Markdown file read with no
reported errors: GLM 5.3 in 74.5 seconds and DeepSeek in 47.1 seconds.
The reported natural-language comic lookup and collection-source follow-up also
completed on GLM in 101.7 seconds; the first turn made two search calls and the
follow-up made another, without a history mismatch.

Use repeated `--extra-query` arguments to cover batched searches, and `--provider`
to target an independently configured staging bridge:

```sh
uv run python scripts/verify_codex_search.py --provider vibe-stage --model zai-glm-5-3 \
  --query 'Python official documentation' \
  --extra-query 'Python pathlib official documentation' \
  --extra-query 'Python json official documentation' \
  --extra-query 'Python asyncio official documentation' --check-files
```

Add `--sequential-searches` to send the queries as separate calls. The check
requires the observed search-call count to match, so a model combining queries
cannot accidentally pass as coverage of grouped hosted-cell replay.

**Restarting the bridge ends idle conversations as well as active ones.** An idle
session is waiting for the user's next message, not safe to discard. After a
restart, start a new conversation and supply the necessary task summary; resuming
the old transcript cannot recover its lost Vibe process. Plan shared-service
restarts around existing sessions, or use an isolated instance for development.

## Install and authenticate

Install `uv`, clone this repository, then:

```sh
uv sync --frozen
uv run vibe-acp-bridge init
```

Install the official Mistral Vibe 3.2.1 release separately. The bridge neither downloads nor updates Vibe automatically. Authenticate using the official setup with the bridge's dedicated Vibe home:

```sh
VIBE_HOME="$HOME/.local/state/vibe-acp-bridge/vibe-home" vibe-acp --setup
uv run vibe-acp-bridge doctor --vibe-command /absolute/path/to/vibe-acp
uv run vibe-acp-bridge serve --vibe-command /absolute/path/to/vibe-acp
```

`doctor` negotiates ACP, creates a session, and verifies the requested model and thinking level. It does not send an inference prompt.

To check another model, add e.g. `--model zai-glm-5-3 --reasoning-effort max` to `doctor`.
When upgrading an existing single-model or pre-GLM installation, stop the bridge, run
`uv run vibe-acp-bridge init --upgrade-profile`, then start it again. This accepts
only recognized managed profiles, backs up the prior profile as
`vibe-home/config.before-deepseek.toml` or `vibe-home/config.before-glm.toml`, and
preserves Vibe authentication. An existing backup is never overwritten.
Start a new Codex conversation after restarting.

The server listens only on `127.0.0.1:8766`. Every endpoint requires the random bearer token generated at `~/.local/state/vibe-acp-bridge/bridge.token`. This is a **local bridge token**, not a Mistral API key. Keep the state directory outside the repository.

## OpenCodex connection

Create a custom provider with these values:

| Setting | Value |
| --- | --- |
| Provider name | `vibe-acp` |
| Adapter | `openai-chat` |
| Base URL | `http://127.0.0.1:8766/v1` |
| API key | Contents of the private `bridge.token` file |
| Default model | `mistral-large-4` |
| Allow private upstream network | `true` |
| Forward prompt cache key (`promptCacheKey`) | `true` |
| Reasoning efforts | Per-model settings below |
| Input modalities | Text only |

Enable the desired routes in OpenCodex's model list:

| OpenCodex model | Reasoning effort | Context window |
| --- | --- | --- |
| `vibe-acp/mistral-large-4` | `low` (default), `medium`, `high` | 1,048,576 |
| `vibe-acp/deepseek-v4-1-flash-1017` | Omit or `none`; ACP `off` | 1,048,576 |
| `vibe-acp/zai-glm-5-3` | `low` (default), `high`, `max` | 1,048,576 |
| `vibe-acp/zai-glm-5-3-flash` | `low` (default), `high`, `max` | 1,048,576 |
| `vibe-acp/zai-glm-5-3-flash-vibe-free` | `low` (default), `high`, `max` | 262,144 |

The GLM routes preserve the catalog's exact IDs and context windows; the
`vibe-free` route is separate from the standard Flash route. Its name alone is
not a billing guarantee. GLM `medium` is rejected rather than silently mapped.
For these models, set `modelReasoningEfforts` to `["low", "high", "max"]`,
`modelDefaultReasoningEfforts` to `"low"`, and `modelSuppressSyntheticMax` to
`true`. Set capabilities `supportsThinkingToggle: false` and
`supportsReasoningEffort: true`. `max` is a native upstream level here.

The DeepSeek route currently exposes no adjustable reasoning control. Configure
its `modelReasoningEfforts` as `["none"]` and its capabilities as
`supportsThinkingToggle: false`, `supportsReasoningEffort: false`. Other explicit
efforts are rejected by the bridge, not silently discarded. This is the verified
Mistral-hosted route, not a claim about DeepSeek's separate API.

Declare text input explicitly for these bridge routes:

```sh
opencodex models set vibe-acp/mistral-large-4 --modalities text --reasoning-efforts low,medium,high
opencodex models set vibe-acp/deepseek-v4-1-flash-1017 --modalities text --reasoning-efforts ''
opencodex models set vibe-acp/zai-glm-5-3 --modalities text --reasoning-efforts low,high,max --default-reasoning-effort low
opencodex models set vibe-acp/zai-glm-5-3-flash --modalities text --reasoning-efforts low,high,max --default-reasoning-effort low
opencodex models set vibe-acp/zai-glm-5-3-flash-vibe-free --modalities text --reasoning-efforts low,high,max --default-reasoning-effort low
```

OpenCodex may still advertise image attachments through its separate vision
helper. That does not add native image input to this bridge; that helper's
behavior and billing were not tested here.

Do not overwrite existing providers or make the preview the global default. OpenCodex supplies Responses API translation; this bridge intentionally exposes only Chat Completions.

If newly added models are missing from `/model` in Codex 0.174, a fresh terminal
can still share an older background app-server. `codex --no-daemon` starts an
independent client/server with the current catalog; this avoids restarting other
active Codex sessions. Verified against the actual terminal model picker.

An [optional, version-pinned quota display integration](integrations/opencodex/README.md)
can show the existing Mistral account's budget on the Vibe Acp card in OpenCodex
2.100.14. It is independent of inference and may need revalidation after upgrades.

**A stable, exclusive conversation ID in `prompt_cache_key` is required.** Shared cache-cohort keys must not be used as conversation IDs. Missing IDs, changed histories, changed tools, and missing pending tool calls fail explicitly instead of silently joining or rebuilding sessions.

## API and lifecycle

- `GET /health`: authenticated health and allocated session count.
- `GET /v1/models`: the supported model routes and reasoning efforts.
- `GET /v1/sessions`: authenticated session IDs, models, starting/busy/waiting/idle/closing state, tool counters and bounded content-free diagnostics, including closure reasons. No prompts, arguments, conversation keys or credentials are returned.
- `DELETE /v1/sessions/{id}`: explicitly close a selected conversation and its runtime, freeing its slot. Its conversation ID cannot be replayed afterward.
- `POST /v1/chat/completions`: text messages, `n=1`, automatic sequential function calls, optional `reasoning_effort`.
- `stream=true` returns SSE with keepalives. Immediate admission and validation failures retain their HTTP 4xx status; failures after streaming starts are SSE errors. Output is currently buffered until a tool handoff or turn completion; it is not token-by-token streaming.
- Eight retained conversations by default (`--max-sessions 1..32`), one in-flight request per conversation, one outstanding host tool call. This is a bridge resource limit, not a Mistral subscription limit.
- Terminal errors while processing a conversation release its slot immediately, including ACP RPC failures received while the host is still executing a tool and has no completion request open. Rejected requests that change its model, tools or effort leave the original session available. A background check runs every 30 seconds and removes completed conversations idle for 24 hours (`--idle-timeout`, default 86400 seconds). Continuing after that expiry requires a new conversation. In-flight requests and pending host tools are never evicted as idle. Use the authenticated session API to close a finished task sooner. The longer retention keeps ordinary reading breaks from ending a conversation; each retained runtime still occupies one of the eight session slots.
- A tool result must match the exact call ID and conversation history. Replaying a completed tool call is refused.
- A matching result may arrive with new system, developer or user messages, such as Codex command-session updates. The relay preserves actual tool output in its first content block and puts these host messages in a separate, role-labeled block. Extra or unrelated tool results remain errors.
- A progressing task has no cumulative ten-minute deadline. `--response-timeout` (default 600 seconds) bounds inactivity while awaiting ACP response events (including reasoning chunks and tool-status updates); `--tool-timeout` (default 600 seconds) independently bounds each host tool result. Both limits must be finite and positive. These bridge deadlines are separate from completed-session idle expiry and do not override shorter limits inside the official runtime.
- **Known upstream limit: long blocking host tools can still fail.** Official Vibe 3.2.1 hard-codes a 60-second budget for a tool program, in addition to its default 60-second MCP call timeout. A live test failed with `tool_timeout` after the MCP configuration was increased, confirming that changing the bridge/MCP timeout alone cannot remove the program limit. Prefer host operations that yield a job handle promptly, followed by short polling calls in separate programs. This is a usage mitigation, not a guarantee. If Vibe ends or fails while a host result is pending, the bridge closes the conversation explicitly (`runtime_tool_timeout`, `runtime_tool_failed`, or `runtime_stopped_with_pending_tool`); it never reports that late result as consumed or replays the tool.
- Runtime startup and shutdown do not hold the conversation admission lock. New runtimes still start sequentially to protect Vibe's shared model-selection profile. Disconnects cannot cancel cleanup midway; cleanup also terminates remaining members of the owned process group when their ACP parent has already exited.
- The most recent 128 closure reasons are retained in memory under hashed conversation IDs. A retry can report `response_timeout`, `tool_timeout`, `client_disconnected`, `idle_expired`, or another closure code instead of only reporting a missing session. Closure diagnostics also include the last progress event type, total progress-event count and idle duration, never reasoning text. The first failed request also retains its original error status/code, including failures during startup. Unknown upstream completion reasons are sanitized. This diagnostic cache does not restore sessions and is lost on restart.
- No automatic prompt replay after crashes, timeouts, cancellation, or loss of a session. Session continuity is in memory; restarting the bridge requires a new conversation. The bridge does not claim portable Codex↔Vibe saved sessions.
- Identical requests within a conversation are treated as retries and share a 64-entry response cache. Each live session pins its latest reply, so traffic in other conversations cannot evict its pending tool handoff. Completed or lost tool calls still cannot be re-emitted. Use a new conversation ID for a fresh independent attempt.
- Image/audio input and non-function tools are rejected. Sampling settings and per-request token caps are not mapped onto ACP; this preview is not a full OpenAI API implementation. It does not report fabricated token usage.
- OpenCodex may display zero token usage because usage forwarding is not implemented yet. That does **not** mean inference is free; check Mistral's Vibe usage page.

See [the design and limits](docs/design.md) and [security boundaries](SECURITY.md) before extending it.

## Development

```sh
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run python -m unittest discover -s tests -v
```

Tests use a local ACP fixture and need no account, API key, or paid inference. Real-runtime and billing tests are manual and opt-in. CI must never consume a subscription automatically.

To manually exercise the former cumulative ten-minute failure with an authenticated,
running bridge, use the opt-in probe below. It performs paid inference, makes 24
harmless fixture calls, delays their results for a total of 620 seconds, verifies
the final answer and closes its own session. Repeat with `--model zai-glm-5-3` to
check GLM. Each call waits about 26 seconds and requests a separate runtime program;
this tests total turn duration, not support for an individual tool blocking over
60 seconds. It uses only the local bridge token and never reads provider credentials.

```sh
uv run python scripts/verify_long_turn.py --model deepseek-v4-1-flash-1017
```

## 한국어

OpenCodex 모델 목록에서 공식 Vibe ACP를 사용하기 위한 초기 구현입니다. Vibe의 자체 셸·파일 도구는 제외하고, 필요한 도구 호출을 Codex로 돌려보냅니다. 실제 호출에서 Vibe 한도 차감과 도구 왕복을 확인했지만, 장기간 안정성은 검증 중입니다. 재시작 후 세션 복원과 완전한 OpenAI API 호환은 아직 지원하지 않습니다.

## References

- [Mistral: Vibe in ACP clients](https://docs.mistral.ai/vibe/code/use-vibe-in-other-ides)
- [Mistral allowance change and ACP exception](https://www.reddit.com/r/MistralAI/comments/1y3nr3a/vibe_update_vibe_allowance_changes/)
- [ACP v1 protocol](https://agentclientprotocol.com/protocol/v1/initialization)
- [Official Vibe releases](https://github.com/mistralai/mistral-vibe/releases)
- [Mistral-hosted DeepSeek V4.1 Flash 1017](https://docs.mistral.ai/models/deepseek-v4-flash-1017)

MIT licensed. Independent project; no vendor endorsement.
