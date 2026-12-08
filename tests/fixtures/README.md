# Hosted-search wire fixture

`opencodex_2_100_14_grouped_search.json` was generated locally with the installed
OpenCodex 2.100.14 functions `parseRequest` (`src/responses/parser.ts`) and
`messagesToChatFormat` (`src/adapters/openai-chat/messages.ts`). No inference or
credentials are involved.

Input: a user message, three consecutive completed `web_search_call` cells with
queries `fixture 1`, `fixture 2`, `fixture 3` and unique `ws_*` IDs, an assistant
answer, and a follow-up user message. The request declares the hosted `web_search`
tool. The provider is an `openai-chat` adapter on loopback. The fixture starts at
the first user message, excluding the parser's unrelated leading instructions.

The resulting Chat wire groups the three search calls in one assistant message,
followed by three exact missing-result placeholders. The bridge originally kept
three separate call/result pairs, so a strict positional comparison failed on
the next user turn. Tests retain distinct original results and commentary to
verify reconciliation without executing the searches again.
