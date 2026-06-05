# Audit stream split — `BatchCreateMemoryRecords` to `/audit/`

## Source PRD

`docs/prd/agent-memory-v1.md` (see ADR-0003)

## Type

AFK

## What to build

Until now, every hook event went via `CreateEvent` and was subject to strategy extraction. This slice introduces the split:

1. **Audit stream**: every hook event (post-redaction) is also serialised verbatim and written via `BatchCreateMemoryRecords` to namespace `/audit/{actorId}/{projectId}/{sessionId}/`. No strategy is configured for `/audit/*`, so AgentCore stores records but does not extract from them. Each record carries `metadata.event_type`, `metadata.harness`, `metadata.derived_from_session_id`, and `metadata.redactions` (from slice 04).
2. **Extraction stream**: only meaningful turns are sent via `CreateEvent` — user prompts, assistant final messages, and `Edit`/`Write`/`Bash` tool activity. `Read`/`Glob`/`Grep`/`LS` are skipped. A small synthesis function renders qualifying events into turn-style messages (`{role: "user"|"assistant"|"tool", content: …}`).

Per-record size cap: 8 KB inline by default. Larger fields are truncated with the original SHA-256 hash recorded in metadata so audit verification is possible.

## Acceptance criteria

- [ ] A complete session produces (a) audit records under `/audit/{actor}/{project}/{session}/` listable via `ListMemoryRecords` with namespace prefix; (b) a curated `CreateEvent` transcript with only the meaningful turns.
- [ ] `Read`/`Glob`/`Grep`/`LS` events appear in audit but are absent from the `CreateEvent` transcript.
- [ ] Audit records carry `metadata.event_type`, `metadata.harness`, `metadata.derived_from_session_id`.
- [ ] Tool inputs/outputs longer than 8 KB are truncated with `metadata.content_sha256` and `metadata.original_size_bytes` set.
- [ ] Unit tests stub `BatchCreateMemoryRecords` and `CreateEvent` independently; verify each stream gets the right events.
- [ ] An integration test (or manual verification on real AgentCore) confirms `ListMemoryRecords` with prefix `/audit/` returns exactly the expected events for a synthetic session.

## Blocked by

- `04-pre-write-redaction.md` — audit records must be redacted before the split, so redaction has to apply once to both streams.

## User stories

10, 16.
