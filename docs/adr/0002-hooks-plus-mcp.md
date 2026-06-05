# 0002 — Hooks + MCP integration model, with `actor + project + session` tenancy

**Status**: Accepted
**Date**: 2026-05-13

## Context

There are two ways to plug a memory layer into an AI coding harness:

1. **MCP tools** — the agent's LLM consciously calls `save_memory`, `search_memory` mid-task. Relies on model judgment.
2. **Hooks** — shell-invoked lifecycle handlers (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) that fire deterministically outside the model session.

The original `org-memory-mcp` project used MCP-only. Bratanič's article argues hooks should be the primary mechanism because LLM judgment about *when* to remember is unreliable, but concedes that "you'll almost always need both."

Tenancy was a separate question. The original project carried `org_id`, `actor_id`, `project_id` as per-call fields. AgentCore's native primitives are `actor` and `session`; `org` is the Memory resource itself.

## Decision

**Both hooks and MCP, with disjoint responsibilities:**

- **Hooks** are the deterministic write path and the auto-injection path. They capture every lifecycle event regardless of model behaviour, and they prepend retrieved memory to the system prompt (at `SessionStart`) and user message (at `UserPromptSubmit`).
- **MCP tools** (5: `search_memory`, `pin_memory`, `update_memory`, `delete_memory`, `profile_summary`) are the agent-driven curate/read path. Anything the agent's judgment is required for. Recording and auto-retrieval are explicitly *not* MCP tools.

**Tenancy primitives are `actor + project + session`, per call.** `org_id` is removed from the per-call schema. The org boundary is enforced at the AgentCore Memory resource level: one Memory per org, IAM gates the resource. This eliminates a redundant field that duplicated infrastructure-level isolation.

- `actor_id` — derived from `sts:GetCallerIdentity` (see ADR-0004).
- `project_id` — derived in order: env var → `.agent-memory/config.toml` → `git remote get-url origin` parsed → `basename $PWD`.
- `session_id` — minted by the adapter at `SessionStart` as a UUIDv7. The harness's native session ID is preserved as `metadata.harness_session_id`.

## Consequences

**Positive**
- Hooks guarantee write coverage even when the model doesn't think to log.
- MCP tools give the agent affordances it genuinely needs (mid-task search, explicit pin, correction).
- `actor + project + session` maps directly to AgentCore's namespace template: `/strategy/{strategyId}/actor/{actorId}/project/{projectId}/session/{sessionId}/`.
- IAM scope conditions on `bedrock-agentcore:namespacePath` give us per-actor and per-project authorisation natively.
- Removing `org_id` removes a field that was double-bookkeeping for the resource boundary.

**Negative**
- Per-harness hook installers are a real maintenance cost. Claude Code uses `.claude/settings.json`; Cursor uses `.cursor/hooks.json`; Codex uses `.codex/hooks.json` plus a TOML flag. Specs drift; adapters per harness must keep up.
- Multi-org-per-machine workflows (one developer working across two orgs from the same laptop) require named profiles and resource-binding switching. Out of scope for v1.

**Neutral**
- The MCP surface is intentionally tight (5 tools). The original project's 11 tools collapse: `save_conversation` and `retrieve_context` move to hooks; `memory_status`, `trigger_extraction`, and `list_extraction_jobs` move to admin CLI; `get_memory`/`get_memories` are dropped (unused by agents in practice).

## Alternatives considered

- **MCP-only** (preserve the original project's shape). Rejected: agents inconsistently call recording tools; relying on the LLM to remember to log is the wrong shape.
- **Hooks-only** (Bratanič's strict pattern). Rejected: hooks cannot do mid-session search or explicit correction well; the agent has no affordance for "look up what we decided about X last week."
- **Keep `org_id` as a per-call field.** Rejected after pushback in design: AgentCore Memory ARN is already the org boundary, IAM enforces it, and the field would duplicate infrastructure-level isolation. Re-introduce only if a SaaS multi-tenant deployment shape is needed (out of scope for v1).
