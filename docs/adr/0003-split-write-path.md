# 0003 — Split write path: `CreateEvent` for extraction, `BatchCreateMemoryRecords` for audit

**Status**: Accepted
**Date**: 2026-05-13

## Context

We capture every hook lifecycle event for governance, but only a curated subset of those events should drive long-term memory extraction. Tool noise (`Read`, `Glob`, `Grep`, `LS` calls) pollutes extraction prompts; redacted user prompts and assistant final messages are the meaningful signal.

This implies two streams with different retention, IAM, and processing semantics:

- **Audit** — every hook event, full fidelity, append-only, retained for governance and replay. Never extracted from.
- **Extraction** — a synthesised conversational transcript: user prompts + assistant final messages + meaningful tool calls (`Edit`, `Write`, `Bash`, etc.) rendered turn-by-turn. AgentCore strategies extract long-term records from this.

AgentCore offers two write APIs that map cleanly to this split:

- `CreateEvent(memoryId, actorId, sessionId, payload)` — short-term event. Configured strategies extract from it automatically.
- `BatchCreateMemoryRecords(memoryId, records[])` — direct write to a specific namespace. Bypasses strategies.

Strategies are configured per-Memory at `CreateMemory` time. There is no namespace-level "extract from these but not those" setting on a single strategy.

## Decision

**One AgentCore Memory resource. Two write paths into it:**

1. **Extraction stream** → `CreateEvent` with a synthesised conversation transcript.
   - Adapter renders qualifying hook events into `{role: "user"|"assistant"|"tool", content: …}` turns.
   - Default qualifying filter: `UserPromptSubmit`, assistant final messages, and `Edit`/`Write`/`Bash` tool activity. Configurable.
   - AgentCore strategies (`SEMANTIC`, `USER_PREFERENCE`, `SUMMARY`) extract long-term records into their configured namespaces.

2. **Audit stream** → `BatchCreateMemoryRecords` into the namespace `/audit/{actorId}/{projectId}/{sessionId}/`.
   - Every hook event, full fidelity (post-redaction).
   - No strategy configured for `/audit/*`, so AgentCore stores records verbatim and does not extract from them.
   - IAM scope conditions on `bedrock-agentcore:namespacePath` gate read access to the audit namespace independently of extraction namespaces.

The adapter writes both streams from each hook fire. Both go through the local spool (see ADR-0004).

## Consequences

**Positive**
- Extraction prompts see clean signal. Strategies are not paying LLM cost on `Glob` chaff.
- Audit retrieval is a `ListMemoryRecords` call with namespace filter — no separate audit substrate to design or operate.
- IAM conditions on `namespacePath` give per-actor / per-project audit gating natively.
- Audit records carry `metadata.derived_from_session_id` so cross-referencing extracted memories back to the originating session is one query.

**Negative**
- Two write paths to maintain. The transcript synthesis logic (rendering hook events into conversational turns) is a real piece of code, not glue, and its quality determines extraction quality.
- AgentCore charges per record. Audit volume is typically 10–100× extraction volume; cost grows with project activity. Mitigated by short retention on `/audit/*` for non-compliance use cases.
- AgentCore record size limits apply (typically 1 MB per record). Large `Read` outputs and verbose `Bash` results must be truncated with content hashes preserved in metadata. The adapter implements a default 8 KB inline cap.

**Neutral**
- For air-gapped or hyper-compliance deployments where retention exceeds AgentCore's window (e.g. 7-year SOX), the audit stream can be teed to S3 with object-lock. Not required for v1.

## Alternatives considered

- **Two separate Memory resources** (audit + extraction). Rejected: 2× resource cost and ARN management for a separation that namespace gating already provides cleanly.
- **Everything via `CreateEvent` with a strategy that filters audit-tagged events.** Rejected: strategy LLM runs on every event, including audit noise — significant cost and latency penalty. The filter prompt is fragile.
- **Audit to CloudWatch Logs / S3, extraction to AgentCore.** Rejected: introduces a separate storage substrate, fragmenting the "AgentCore is the system" model. Reconsider only if compliance retention demands it.
