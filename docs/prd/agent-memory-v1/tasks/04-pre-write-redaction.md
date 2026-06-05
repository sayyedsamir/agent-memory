# Pre-write redaction layer

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

A scrubber chain that runs on every `CanonicalEvent` before it is written to AgentCore. Walks the event's Pydantic tree and applies regex/heuristic scrubbers to every string field. Replaces matches with typed markers (`<REDACTED:aws_access_key>`) and records every redaction in the event's `redactions` metadata list with path, type, and count.

Default scrubber set covers AWS access keys, AWS secret keys (heuristic 40-char base64 near key-id context), GitHub PATs (`ghp_`, `gho_`, `ghu_`, `ghs_`, `github_pat_…`), JWT-shaped (`eyJ[A-Za-z0-9_=-]+\.eyJ…`), Slack tokens (`xox[abprs]-…`), private-key headers (`-----BEGIN ([A-Z ]+) PRIVATE KEY-----`), and generic env-var assignments (`(PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY)\s*=\s*\S+`).

Fail-closed: if a scrubber raises, the event payload is dropped and only metadata + a `redaction_failure` marker is written. Better to lose audit fidelity than write an unredacted secret.

This slice does **only** pre-write redaction. Pre-inject re-pass on retrieved memory comes in slice 06.

## Acceptance criteria

- [ ] A `pre_tool_use` event with `tool_input.command = "AWS_SECRET_ACCESS_KEY=AKIAIOSFODNN7EXAMPLE git push"` writes an event where the AKIA string is replaced with `<REDACTED:aws_access_key>` and `redactions` includes `{path: "payload.tool_input.command", type: "aws_access_key", count: 1}`.
- [ ] One golden-positive test per scrubber pattern.
- [ ] Golden-negative tests: real git SHAs, plausible base64 in commit messages, common UUIDs are NOT redacted.
- [ ] Re-applying scrubbers on already-redacted content is a no-op (no `<REDACTED:<REDACTED:…>>`).
- [ ] A test that forces a scrubber to raise verifies fail-closed: payload dropped, only metadata + `redaction_failure: true` written.
- [ ] Every string field in every event-type payload is traversed (covered by a tree-walk test on a synthetic event with strings at every depth).
- [ ] `agent-memory redaction-test` CLI dry-runs scrubbers on stdin and prints matches in a parseable format (used by slice 13 too).

## Blocked by

- `02-five-hook-handlers.md` — needs the `CanonicalEvent` and payload models to walk.

## User stories

8.
