# Strategy discovery + namespace adaptation

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

Replace the hardcoded namespace strings used in slices 05 and 06 with discovered values. At adapter startup, the backend module lists the strategies configured on the Memory ARN, classifies each by type (`USER_PREFERENCE`, `SEMANTIC`, `SUMMARY`), and caches `{role: strategyId, namespace_template}` for the process lifetime.

`config.toml` `[strategies]` block (e.g. `preferences = "userpref-abc123"`) overrides discovery for any role; explicit overrides take precedence over discovered values.

Slices 05 (profile retrieval) and 06 (topical retrieval) now consult the cache instead of using literal namespace prefixes.

When a role is missing on the Memory (no `USER_PREFERENCE` strategy configured), retrieval for that role is skipped with a warning — the system degrades gracefully rather than failing.

## Acceptance criteria

- [ ] Adapter startup performs strategy discovery once and caches the result.
- [ ] On a Memory with three strategies (`SEMANTIC` + `USER_PREFERENCE` + `SUMMARY`), the cache contains all three role mappings with correct strategy IDs.
- [ ] On a Memory with only `SEMANTIC`, the cache has only that role; profile retrieval (slice 05) skips with a warning.
- [ ] `config.toml` `[strategies] preferences = "userpref-fixed"` pins that role to the configured ID even when discovery returns a different one.
- [ ] Discovery failure (permission denied) is logged at warning level; the adapter degrades to "no roles configured" rather than crashing.
- [ ] When the operator changes a strategy on the Memory and restarts the adapter, queries land on the new namespace without code change. Test: integration test against a real Memory (or a stubbed multi-response sequence) verifies this.
- [ ] Unit tests cover discovery with 3 / 1 / 0 strategies, override precedence, and discovery failure.

## Blocked by

- `05-profile-injection-session-start.md` and `06-topical-injection-user-prompt-submit.md` — discovery exists to feed retrieval; both must be in place.

## User stories

13.
