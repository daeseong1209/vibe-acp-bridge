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
- Mistral Large 4; text input and sequential function calls.
- Manual live test on 2026-12-05: the host received a function call, returned a fixed probe result, and Vibe included that result in its answer. The account's Vibe usage increased; its API usage did not. This is an observation for that account and date, not a billing guarantee.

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
| Reasoning efforts | `low`, `medium`, `high` |
| Input modalities | Text only |

Enable `vibe-acp/mistral-large-4` in OpenCodex's model list. Do not overwrite existing providers or make the preview the global default. OpenCodex supplies Responses API translation; this bridge intentionally exposes only Chat Completions.

**A stable, exclusive conversation ID in `prompt_cache_key` is required.** Shared cache-cohort keys must not be used as conversation IDs. Missing IDs, changed histories, changed tools, and missing pending tool calls fail explicitly instead of silently joining or rebuilding sessions.

## API and lifecycle

- `GET /health`: authenticated health and allocated session count.
- `GET /v1/models`: the supported preview model.
- `POST /v1/chat/completions`: text messages, `n=1`, automatic sequential function calls, optional `reasoning_effort`.
- `stream=true` returns SSE with keepalives. Output is currently buffered until a tool handoff or turn completion; it is not token-by-token streaming.
- Four simultaneous conversations, one in-flight request per conversation, one outstanding host tool call.
- A tool result must match the exact call ID and conversation history. Replaying a completed tool call is refused.
- No automatic prompt replay after crashes, timeouts, cancellation, or loss of a session. Session continuity is in memory; restarting the bridge requires a new conversation. The bridge does not claim portable Codex↔Vibe saved sessions.
- Identical requests within a conversation are treated as retries and share a bounded response cache. Use a new conversation ID for a fresh independent attempt.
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

## 한국어

OpenCodex 모델 목록에서 공식 Vibe ACP를 사용하기 위한 초기 구현입니다. Vibe의 자체 셸·파일 도구는 제외하고, 필요한 도구 호출을 Codex로 돌려보냅니다. 실제 호출에서 Vibe 한도 차감과 도구 왕복을 확인했지만, 장기간 안정성은 검증 중입니다. 재시작 후 세션 복원과 완전한 OpenAI API 호환은 아직 지원하지 않습니다.

## References

- [Mistral: Vibe in ACP clients](https://docs.mistral.ai/vibe/code/use-vibe-in-other-ides)
- [Mistral allowance change and ACP exception](https://www.reddit.com/r/MistralAI/comments/1y3nr3a/vibe_update_vibe_allowance_changes/)
- [ACP v1 protocol](https://agentclientprotocol.com/protocol/v1/initialization)
- [Official Vibe releases](https://github.com/mistralai/mistral-vibe/releases)

MIT licensed. Independent project; no vendor endorsement.
