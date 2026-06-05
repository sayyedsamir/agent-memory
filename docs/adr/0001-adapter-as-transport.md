# 0001 — Adapter is a transport on top of AgentCore Memory

**Status**: Accepted
**Date**: 2026-05-13

## Context

The original project (`org-memory-mcp`) was a TypeScript MCP server backed by AWS Bedrock AgentCore Memory. We were tempted, after reading Tomáš Bratanič's "Unified Agentic Memory Across Harnesses Using Hooks" (Towards Data Science), to build our own memory substrate — a Neo4j knowledge graph with a "dream phase" that distils raw events into markdown memories using Claude.

That direction is rejected. AgentCore Memory already provides:
- Short-term event storage (`CreateEvent`).
- Configurable extraction strategies (`SEMANTIC`, `USER_PREFERENCE`, `SUMMARY`, plus built-in overrides and self-managed).
- Long-term namespaced records with semantic retrieval (`RetrieveMemoryRecords`).
- Native IAM scoping via `bedrock-agentcore:namespace` and `namespacePath` conditions.

We chose AgentCore as the only production backend. AgentCore credentials exist; access is gated to the developer's personal laptop for now. Tests use mocked SDK responses; end-to-end runs happen on real AgentCore.

## Decision

The adapter is a **transport-only** layer between AI coding harnesses (Claude Code, Cursor, Codex, …) and AgentCore Memory. It owns:

- Hook scripts that fire on harness lifecycle events.
- An MCP server exposing five curate/read tools.
- The canonical event schema, redaction layer, identity resolution, tenancy primitives, and a local spool for write durability.

It does **not** own:

- Extraction. Strategies live on the AgentCore Memory resource, configured by the operator at `CreateMemory` time.
- A knowledge graph. AgentCore stores records under namespaces; that is the substrate.
- A "dream phase." AgentCore strategies extract automatically from `CreateEvent` payloads.
- Storage. The local spool is a write-durability buffer, not a primary store.

## Consequences

**Positive**
- No memory substrate to design, operate, or scale. AgentCore handles retention, replication, and extraction quality.
- Strategy improvements made by AWS land for free.
- IAM gives us per-actor and per-project scoping without inventing an authz layer.
- The codebase stays small and focused on harness integration — the actual hard part.

**Negative**
- Vendor lock-in to AgentCore. Mitigated by a thin driver seam, but not designed for portability.
- We cannot tune extraction quality without using AgentCore's built-in-override or self-managed strategy paths (deployment-time, not adapter-time).
- AgentCore region availability and quotas constrain us.
- For air-gapped or non-AWS deployments, a separate driver would have to be written. Out of scope for v1.

**Neutral**
- A demo backend (mem0 was considered) is explicitly out of scope. Mocked SDK responses cover testing; real testing happens against AgentCore directly.

## Alternatives considered

- **Neo4j knowledge graph + custom dream phase** (Bratanič's pattern). Rejected: reinvents storage and extraction, neither of which we'd do better than AgentCore for our use case.
- **mem0 self-hosted as a portable backend.** Rejected for v1: introduces a second extraction path, deployment story, and ops burden, with no clear payoff while AgentCore credentials are available.
- **Build our own AgentCore-compatible mock server.** Rejected: mocking SDK responses in tests is sufficient; a full mock is several weeks of work for negligible value.
