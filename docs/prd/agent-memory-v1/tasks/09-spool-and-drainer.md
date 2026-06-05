# SQLite spool + async drainer

## Source PRD

`docs/prd/agent-memory-v1.md` (see ADR-0004)

## Type

AFK

## What to build

Replace the synchronous AgentCore writes (slices 02 and 08) with a local-spool + async-drainer architecture. Hooks now return in ~5 ms regardless of network state.

**Spool store** (SQLite WAL at `~/.local/state/agent-memory/spool.db`):
- Schema: `events(uuid PRIMARY KEY, stream TEXT, payload BLOB, created_at TIMESTAMP, ack_at TIMESTAMP NULL, attempt_count INT, dead_letter_at TIMESTAMP NULL, last_error TEXT NULL)`.
- `stream` is `audit` or `extraction` so the drainer knows which AgentCore API to use.
- 100 MB default cap. On overflow, oldest non-acked events are evicted; eviction writes a `spool_overflow` audit marker so loss is visible.

**Drainer** (separate process per user — systemd-user / launchd / fallback `nohup`):
- Pulls batches up to N (default 50 records / 10 events) every poll cycle.
- Ships via `BatchCreateMemoryRecords` (audit) or `CreateEvent` (extraction).
- On success, marks acked. On failure, increments `attempt_count`, exponential-backoff (1s → up to 5 min), retries.
- After 24 h of repeated failures on an event, sets `dead_letter_at` and stops retrying (manual review via slice 13's CLI).
- Idempotency: AgentCore is called with the spool's UUID as a request-level idempotency key when the API supports it; otherwise the drainer's "ack only on success" pattern is the safety.
- Survives restart: on launch, resumes draining from oldest non-acked entry.

Hook write path: serialize event → append to spool → return. No AgentCore call from the hook itself.

## Acceptance criteria

- [ ] Hook return time measured at <50 ms p99 across 100 invocations on a developer laptop, regardless of `--network=none`.
- [ ] With network disabled, hooks continue to succeed; spool size grows monotonically.
- [ ] On network restore, drainer ships pending events to AgentCore within one poll cycle.
- [ ] Killing the drainer mid-batch and restarting it produces no duplicate AgentCore writes (idempotency check via UUID/log).
- [ ] Spool overflow: filling spool past 100 MB evicts oldest unacked events with `spool_overflow` markers visible in the audit stream.
- [ ] Dead-letter: a permanently-failing event (forced 4xx) is marked `dead_letter_at` after the configured retry window; the drainer skips it on subsequent passes.
- [ ] The drainer is a separate process (not a thread inside the hook); hooks do not depend on it being warm.
- [ ] Unit tests cover append/ack round-trip, retry on transient errors, dead-letter on permanent errors, eviction, and resume-after-crash. Integration tests use a stubbed backend that returns a controlled failure sequence.

## Blocked by

- `08-audit-stream-split.md` — spool needs the `stream` distinction (`audit` vs `extraction`) so the drainer routes to the right AgentCore API.

## User stories

6, 7, 15.
