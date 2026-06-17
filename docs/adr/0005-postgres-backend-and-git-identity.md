# 0005 — Postgres + pgvector backend; client-model distillation; git-derived `actor_id`

**Status**: Accepted
**Date**: 2026-06-05
**Supersedes**: 0001 (transport-only/AgentCore), parts of 0003 (split write path) and 0004 (STS identity). The spool half of 0004 stands.

## Context

The product will not ship on AWS AgentCore Memory. The dev environment is a
Postgres database. The adapter must move off AgentCore onto Postgres + `pgvector`
on a dedicated branch, keeping the AgentCore implementation intact on `main`.

This is not a backend swap. ADR-0001 made the adapter deliberately
*transport-only*: AgentCore owned embedding, strategy-driven **distillation** of
raw turns into long-term records, semantic ranking, and persistence. On Postgres
we own all four. The bulk of the work is re-homing the "dream phase" AgentCore
ran for us.

## Decision

### Storage — Postgres + pgvector

Two tables (see `migrations/0001_init.sql`):

- **`events`** — full-fidelity audit, one row per `CanonicalEvent`, replacing the
  `/audit/{actor}/{project}/{session}/` namespace. `event_id` PK makes drainer
  replay idempotent.
- **`memories`** — distilled long-term records (`type ∈ preference | semantic |
  summary`) with an `embedding vector(1536)` column, an HNSW cosine ANN index
  (replacing AgentCore's managed semantic search), a partial unique index for
  content-hash dedup, and `valid_from`/`valid_to` for supersession by
  re-distillation.

`DATABASE_URL` (env, overriding TOML) is the only thing that changes between the
local docker-compose Postgres and the real dev environment.

### Embedding — LiteLLM gateway

Embeddings use `oia-text-embedding-3-small` (1536-dim) via a LiteLLM
OpenAI-compatible proxy. One code path, model selected by id. Used at write time
(drainer embeds distilled memories) and read time (topical injection embeds the
prompt).

### Distillation — the client harness's own model (MDLive pattern)

There is no server-side distiller anymore. At **session end (Stop hook)** a
detached `distill` pass reads the session's filtered extraction turns and shells
out to the harness-native CLI — `claude -p --model haiku`,
`cursor-agent -p --model composer-2.5-fast` — chosen by the detected harness with
a fallback chain, the gateway as a headless/CI fallback. It returns structured
candidates, dedups against existing memories by normalised content-hash, and
enqueues them to a new spool `memory_write` stream. The drainer embeds and upserts
them. This reuses the conversation's own model (and its auth/billing) rather than
a fixed adapter-side LLM.

Consequence: the spool's `extraction` stream changes consumers — it is no longer
shipped per-event to a server distiller; it is the input the `distill` pass reads
then acks.

### Identity — git, not STS

With no AWS, `actor_id` derives from `git config user.email` (preferred) else
`user.name`, else `"unknown"`. `AGENT_MEMORY_ACTOR_ID_OVERRIDE` +
`trusted_impersonators` are kept, now matched against the git identity.

## Consequences

**Positive**: no AWS dependency; we control extraction quality and can filter by
`project_id` (AgentCore couldn't template it); local-dev is a single
docker-compose; the spool/backoff/dead-letter machinery and `MemoryRecord`
contract carry over largely unchanged.

**Negative — provenance downgrade (accepted)**: ADR-0004's value was that the
STS `actor_id` was CloudTrail-verifiable — the audit actor matched what AWS
independently recorded. `git config user.email` is freely settable, so that
guarantee is gone. `trusted_impersonators` is now a convenience, not a security
boundary. Acceptable for a dev-Postgres backend; if this backend ever holds
multi-user data across a trust boundary, identity must be re-rooted in the dev
environment's authenticated principal (SSO/Okta/gateway), not git.

**Negative — read-path latency**: topical injection now makes a synchronous
gateway embed call before the SQL query, latency AgentCore's server-side search
didn't put on the hook. Mitigated by a tight timeout, fail-soft (no block on
error), and a prompt-hash cache.
