# Project rules

- Route inference only through the unmodified official `vibe-acp` executable.
- Do not imitate Vibe traffic or call model inference endpoints directly.
- Do not read, commit, or log provider credentials. Vibe owns its authentication.
- Bind HTTP to loopback and require a local bearer token for every route.
- Expose only client-provided tools to Vibe. The bridge never executes those tools.
- Deny unexpected ACP permission requests. Do not silently auto-approve native tools.
- Never replay an interrupted prompt automatically. Never silently substitute a model.
- Keep dependencies locked and runtime upgrades explicit. Compatibility is measured, not assumed.
- Cover disconnects, cancellation, stale sessions, duplicate tool results, and malformed RPC in tests.
- Keep public documentation candid about experimental status and limits.
- An idle session is still a live conversation. Test intermediate fixes in an isolated runtime; restart the shared bridge only when its session roster is empty or the user has explicitly authorized interrupting those conversations. Restarting discards idle sessions too.
