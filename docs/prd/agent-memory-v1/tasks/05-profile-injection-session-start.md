# Profile retrieval + injection at SessionStart

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

HITL — retrieval is empty until at least one `USER_PREFERENCE` memory exists in the configured Memory. The slice can be implemented AFK; verifying it requires a manual pre-seed.

## What to build

The first read-side path. At `SessionStart`, the hook retrieves up to N stable preferences from the actor's `USER_PREFERENCE` namespace (hardcoded for this slice; slice 07 swaps in discovery), formats them as a `<remembered source="profile">…</remembered>` block, and emits the block to stdout for the harness to prepend to the system prompt.

Token-budget enforced (~400 tokens default; configurable). When budget is exceeded, oldest-by-timestamp memories are dropped first. When zero memories are returned, no block is emitted (empty block would bloat the prompt for nothing).

Retrieval uses `RetrieveMemoryRecords` with the namespace prefix for the actor's preferences. Failures (network error, missing namespace, permission denied) fail-soft: skip injection, log a warning, do not crash the session.

The `SessionStart` hook now does both jobs: record the SessionStart event (from slice 02) and emit the profile block.

## Acceptance criteria

- [ ] At `SessionStart`, the adapter calls `RetrieveMemoryRecords` for the actor's preference namespace and emits a `<remembered source="profile">…</remembered>` block to stdout.
- [ ] When no memories exist, no block is emitted (verified by checking stdout).
- [ ] Token budget honored: a synthetic test with N preferences each ~80 tokens shows the block truncates to fit ~400 tokens.
- [ ] Retrieval failure (stubbed AWS error) emits no block, logs a warning, exits 0 (does not break the harness session).
- [ ] Unit tests cover the formatting (block tag, multi-line preference rendering), budget enforcement, empty path, and failure path.
- [ ] **Manual prerequisite documented** in the task notes: pre-seed at least one preference via `aws bedrock-agentcore` console or a one-shot script (`pin_memory` from slice 10 will replace this once that lands).
- [ ] On the developer's personal laptop with a pre-seeded preference, opening a Claude Code session shows the `<remembered source="profile">` block at the top of the system prompt.

## Blocked by

- `03-identity-and-tenancy.md` — needs derived `actor_id` to query the right namespace.

## User stories

1, 4.
