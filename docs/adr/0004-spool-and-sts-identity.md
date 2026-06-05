# 0004 — Local SQLite spool for writes; STS-derived `actor_id`

**Status**: Accepted
**Date**: 2026-05-13

## Context

Two production-grade decisions hang together: how hook writes survive network failure, and how the audit log's actor claim is trustworthy. They're combined in one ADR because both answer the question "what does it take to call this enterprise-ready?"

### Write durability

Hooks block the harness until they return. AgentCore round-trips are 100–500 ms; AWS throttling, transient network failures, and AWS-side incidents are inevitable over a long-running session. A naive sync write makes the harness UX hostage to AWS availability.

### Identity

The audit log's promise is "actor X did Y at time Z." That promise is only as good as the verification of X. The original project carried `actor_id` as an environment variable — trivially spoofable on a shared dev box or CI runner.

The adapter is *already* authenticating to AWS to call AgentCore. The IAM principal making that call is verified by AWS and logged in CloudTrail. Reusing it for `actor_id` closes the provenance loop without inventing an identity service.

## Decision

### Spool

**Hybrid: synchronous reads, spooled async writes.**

- **Writes** (audit stream + extraction stream) → local SQLite WAL spool at `~/.local/state/agent-memory/spool.db`, appended atomically by the hook → hook returns in ~5 ms.
- **Background drainer** (single process per machine) batches spooled events to AgentCore via `CreateEvent` / `BatchCreateMemoryRecords` with exponential backoff up to 5 minutes between attempts. Marks events ack'd in spool only after AgentCore returns success — restart-safe and idempotent (per-event UUID).
- **Spool size cap**: 100 MB default. When full, oldest events evicted with a `spool_overflow` audit marker so loss is visible, not silent.
- **Dead-letter**: after 24 h of repeated failures on an event, it stays in the spool for manual review; alerting is a v1.5 addition.
- **Reads** (retrieval for injection) bypass the spool and call `RetrieveMemoryRecords` directly. SessionStart and UserPromptSubmit need fresh data; stale topical search is worse than no search. Read failures fail-soft: skip injection with a debug-log warning.
- **Optional 5-minute profile cache**: SessionStart can degrade gracefully on transient network errors by serving the last-known profile. Cache lives in the same SQLite file under a separate table.

### Identity

**`actor_id` derives from `sts:GetCallerIdentity` at startup.**

- For SSO principals: parse the assumed-role ARN's session name (typically `user@company.com`).
- For IAM users: use the IAM username.
- Cached for the adapter's lifetime; re-resolved on each `SessionStart` if the cache is stale.

**Override is allowed only for allowlisted principals.** The config file (`~/.config/agent-memory/config.toml`) carries an explicit `trusted_impersonators` list. If `AGENT_MEMORY_ACTOR_ID_OVERRIDE` is set and the IAM principal is on that list, the override is honoured (and recorded in event metadata as `actor_id_overridden_by: <principal>`). Otherwise the override is ignored and a warning is logged. Default config has an empty allowlist — no override permitted.

## Consequences

**Positive**
- Hooks return in ~5 ms regardless of AWS state. Harness UX is decoupled from network.
- Network outages are recovered transparently; no data loss for outages under 24 h with normal volume.
- Audit log's `actor_id` matches CloudTrail principal — provenance is closed and queryable end-to-end.
- Spoofing reduces to AWS credential theft, which is monitored elsewhere in any reasonable AWS account.
- The override allowlist supports legitimate impersonation (CI bots attributing to the triggering developer) without introducing a general spoofing primitive.

**Negative**
- SQLite as a per-machine state dependency. Adds an install-time directory creation step and an admin-CLI surface for inspecting/clearing the spool.
- The drainer is a separate concern from hooks — has to start at SessionStart, survive harness exit, and not multi-instance itself per session. Implemented as a single per-user systemd-user / launchd / daemon process, with hooks treating it as already-running.
- Identity caching means actor changes during a session (user switches AWS profile) require an explicit refresh. Acceptable.

**Neutral**
- Spool DB is per-user, per-machine. Multi-machine state is in AgentCore. No sync needed.

## Alternatives considered

- **Sync writes, no spool.** Rejected: hook latency couples directly to AWS state; throttling stalls the agent.
- **Buffered reads as well as writes.** Rejected: stale topical search is worse than no search for the injection use case.
- **`actor_id` from `whoami` / OS user.** Rejected: trivially spoofable, breaks on shared dev boxes and CI.
- **OIDC/SSO token bound at install time.** Deferred to v2: stronger guarantee but requires IdP integration we don't have. STS captures most of the value with zero new infra.
