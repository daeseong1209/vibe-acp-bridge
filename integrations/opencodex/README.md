# Optional OpenCodex quota display

This local integration mirrors an existing Mistral account's API and Vibe budget
onto the `vibe-acp` overview and one API-key management row. It uses OpenCodex's existing authenticated quota
reader and cache. It does not change inference, routing, account selection, or
billing. No Mistral key is copied into this project or the link file.

**Supported package: `@bitkyc08/opencodex@2.100.14` only.** This is an opt-in local
patch, not an upstream feature. Installation requires the exact published source
hash and refuses unrecognized versions or local edits. An OpenCodex upgrade can
remove the display integration; do not force this patch onto a newer version.
The ACP inference bridge works independently of this optional display patch.

## Install

Find the installed package directory (for npm, normally
`$(npm root -g)/@bitkyc08/opencodex`). Then run:

```sh
python3 integrations/opencodex/install.py /path/to/@bitkyc08/opencodex
```

In your OpenCodex configuration directory, create `vibe-acp-quota-link.json` with
mode `0600`. Use the existing IDs shown by `opencodex account list vibe-acp --json`
and `opencodex account list mistral --json`. These are local account identifiers,
not API keys. The Mistral account must be the same account authenticated in the
official Vibe runtime; the display link cannot verify Vibe's private credentials.

```json
{
  "version": 1,
  "targetBaseUrl": "http://127.0.0.1:8766/v1",
  "targetKeyId": "11111111",
  "sourceKeyId": "22222222"
}
```

The target must be the configured loopback bridge; the source must remain the
canonical Mistral API destination. Disabled or removed accounts are not silently
replaced with another account. A failed reading is unknown, not a zero balance.
Only the linked bridge row receives a copy of the source quota; its own masked
key, label and ID remain unchanged. Source credential validity is checked again
after asynchronous reads. The overview appears only while that bridge key is active.
This link is read only by the management key-list and provider-quota GET routes;
it never publishes Vibe budget as inference routing capacity.

Run `opencodex restart`, reload the dashboard, and open
**Providers → Vibe Acp → Overview → Current account usage**. Both budget bars and
the usual refresh button should appear. OpenCodex hides the API keys tab for
loopback providers, so the overview uses a final display-only report projection.
It does not store the mirrored report in routing or provider caches. The existing
UI rounds percent values to whole numbers, so a tiny
nonzero charge can show `0%` while the dollar label shows actual spending.

## Remove

```sh
python3 integrations/opencodex/install.py /path/to/@bitkyc08/opencodex --remove
opencodex restart
```

The installer restores both byte-identical original routes from private backups
and removes its two modules. It refuses to overwrite subsequent edits. The link
file can also be removed; leaving it in place is inert without the patch.

## Validation

```sh
bun test integrations/opencodex/quota-link.test.ts
python3 -m unittest discover -s tests -p test_quota_installer.py -v
```

The pure link tests and installer tests use synthetic data, with no network or
credentials. For upstream compatibility, apply the patch to the exact release's
source checkout and run its typecheck and focused management/quota tests before
installing it in a running OpenCodex package. This does not establish compatibility
with later OpenCodex releases or long-term session stability.

Validation on 2026-12-05: 13 pure link tests and 5 installer tests passed.
Against the exact 2.100.14 release source, `bun run typecheck` passed for 2,754
files and `bun run privacy:scan` passed. These focused upstream suites passed
238 tests (2,022 assertions), across two focused invocations:

```sh
bun test tests/server/provider-account-quota-routes.test.ts \
  tests/providers/mistral-budget-quota.test.ts \
  tests/cli/cli-account-key-quota.test.ts
bun test tests/server/management-provider-validation.test.ts
```

The broad upstream suite was not run: it is disproportionate for this optional
display integration in a shared active environment. The focused scope covers
management projection, account identity invalidation, Mistral budget transport,
failure/cache semantics and CLI quota parsing. Upstream GUI tests and other
provider/routing suites remain outside this validation. Live authenticated
management reads after restart returned identical Mistral and Vibe Acp quotas
without making an inference request. An isolated Chromium session verified both
budget bars in the Vibe Acp overview and a successful manual quota refresh.
