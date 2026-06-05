# Agent-Memory v1 — Persistent Memory Adapter for AI Coding Agents

## Problem Statement

Every AI coding agent today forgets between sessions. The developer re-explains preferences ("use bun, not npm"), project conventions ("auth flows through service X"), and prior decisions every time they open a fresh chat. Switching harnesses (Claude Code → Cursor → Codex) compounds the loss because each tool's memory layer is proprietary.

The available alternatives are also wrong-shaped:

- **MCP-only memory tools** (the original `org-memory-mcp` shape, mem0's published examples) rely on the model's judgment to call `save_memory` mid-task. The model forgets to log most of the time. Capture is lossy and inconsistent.
- **Hook-based custom substrates** (Bratanič's `agent-memory-hooks-neo4j`) require operating a knowledge graph, designing a "dream phase," and tuning extraction prompts — none of which is core to the value the developer feels.
- **Vendor-internal memory** (Cursor's, Anthropic's) is invisible across other tools and creates lock-in.

In an enterprise context, all three approaches additionally fail on **security, audit, and governance**: secrets in tool payloads leak into memory; identity is spoofable; there is no provenance closure between memory writes and a verifiable principal log; there is no IAM-grade isolation between actors or projects.

## Solution

`agent-memory` is a Python adapter that plugs persistent memory into multiple coding harnesses without owning the memory substrate. AWS Bedrock AgentCore Memory is the storage and extraction backend. The adapter is transport-only.

The shape of the value:

1. **Recording is deterministic, not model-dependent.** Lifecycle hooks (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) installed into each harness fire on every event regardless of model behaviour.
2. **Auto-injection delivers memory back into the agent.** At `SessionStart`, stable profile memories are prepended to the system prompt. At `UserPromptSubmit`, semantic-search topical memories are prepended to the user message. The agent sees a `<remembered>` block it learns to read.
3. **Five MCP tools handle agent-driven curation**: `search_memory`, `pin_memory`, `update_memory`, `delete_memory`, `profile_summary`. Recording and auto-retrieval are explicitly *not* MCP tools.
4. **AgentCore owns extraction and storage.** The adapter discovers configured strategies on the Memory at startup and queries the right namespaces. Strategy *choice* is a deployment-time decision.
5. **Two write paths, one Memory.** Curated extraction transcripts go via `CreateEvent` (strategies extract). Full-fidelity audit goes via `BatchCreateMemoryRecords` to `/audit/{actor}/{project}/{session}/` (no strategy, IAM-gated by `bedrock-agentcore:namespacePath`).
6. **Secrets are redacted pre-write and pre-inject.** A regex/heuristic scrubber chain runs on every string field. Fail-closed: scrubber failure drops the payload rather than risking a leak.
7. **Hook latency is decoupled from AWS.** Writes go to a local SQLite WAL spool synchronously (~5 ms) and a background drainer ships to AgentCore with batching, retry, idempotency, and dead-letter. Network outages are absorbed.
8. **Identity is verifiable.** `actor_id` derives from `sts:GetCallerIdentity`, matching the principal CloudTrail logs for the same calls. Override is allowed only for principals on a `trusted_impersonators` allowlist.

A single console entry point (`uv tool install agent-memory`) dispatches to hook / mcp-server / cli mode by argv. One install per machine; every harness on the machine inherits memory.

## User Stories

1. As a developer, I want my coding agent to remember my tooling preferences (e.g. `bun` over `npm`, `gofumpt` for Go, `ruff` for Python) across sessions, so that I never re-state them.
2. As a developer, I want my agent to remember project-specific facts ("auth flows through service X", "tests use `vitest --no-coverage`") so that I don't re-explain the codebase each session.
3. As a developer, I want one memory layer that works across Claude Code, Cursor, and Codex, so that switching tools doesn't lose accumulated context.
4. As a developer, I want to explicitly tell the agent "remember this" via an MCP tool, so that critical insights aren't lost to extraction's judgment.
5. As a developer, I want to correct or delete a memory the agent surfaced wrongly, so that bad memory doesn't compound over time.
6. As a developer, I want hooks to feel instant, so that AgentCore latency or network blips don't make the agent feel broken.
7. As a developer, I want session memories to keep accumulating even when offline, so that travel or spotty network doesn't lose data.
8. As a security engineer, I want secrets in hook payloads (Bash command lines, `.env` reads, prompt pastes) redacted before they hit AgentCore, so that the audit log isn't a credential leak.
9. As a security engineer, I want the audit log's `actor_id` to match the CloudTrail principal, so that "who did what" is verifiable end-to-end against AWS's own logs.
10. As a security engineer, I want IAM-grade scoping on memory namespaces (per-actor, per-project), so that one developer's memory is genuinely isolated from another's.
11. As a security engineer, I want CI bots that legitimately impersonate a developer (attribution to the triggering user) to be supported, but only via an explicit allowlist, so that impersonation cannot be used as a general spoofing primitive.
12. As an operator, I want a single CLI install per harness, so that onboarding a new developer is one command.
13. As an operator, I want the adapter to discover configured strategies on the Memory automatically, so that I don't have to keep AWS and adapter configs in sync.
14. As an operator, I want admin commands (spool status, drain-now, audit query, redaction-test, provision-memory), so that I can investigate and unblock without reading code.
15. As an operator, I want spool overflow and dead-letter conditions to be visible (markers, not silent loss), so that I notice when AgentCore is unhealthy or quotas are hit.
16. As an auditor, I want full-fidelity replay of any session ("everything actor X did in project Y last week") via a single namespace-prefixed `ListMemoryRecords`, so that incident response and compliance reviews are tractable.

## Implementation Decisions

### Module boundaries

Authoritative layout in `docs/implementation-plan.md`. Deep modules with simple surfaces:

- **`events`** — Pydantic `CanonicalEvent` plus per-event-type payloads (`SessionStartPayload`, `UserPromptPayload`, `PreToolPayload`, `PostToolPayload`, `StopPayload`), `EventContext`, `RedactionMark`. Versioned (`schema_version = "1"`). The internal contract every other module respects.
- **`identity`** — STS-based `actor_id` resolution, ARN parser (assumed-role, IAM user, role-only), override allowlist enforcement.
- **`tenancy`** — actor / project / session derivation. Project derivation order: env → `.agent-memory/config.toml` → `git remote get-url origin` parsed → `basename $PWD`. Session minted as UUIDv7 at `SessionStart`.
- **`redaction`** — scrubber set (`scrubbers.py`) plus pipeline (`pipeline.py`) that walks any `CanonicalEvent`'s string fields, applies replacements, returns `(scrubbed_event, redaction_marks)`. Fail-closed.
- **`backend`** — `agentcore.py` (boto3 wrappers for `CreateEvent`, `BatchCreateMemoryRecords`, `RetrieveMemoryRecords`, `ListMemoryRecords`, plus namespace builders) and `strategies.py` (discovery + config override merge).
- **`spool`** — `store.py` (SQLite WAL: append, ack, list-pending, evict-oldest, dead-letter, 100 MB cap default) and `drainer.py` (async batch shipper, exponential backoff, idempotency by per-event UUID, dead-letter after 24 h).
- **`extraction`** — synthesises the conversational transcript from filtered hook events for `CreateEvent`. Default filter retains user prompts, assistant final messages, and `Edit`/`Write`/`Bash` tool calls; skips `Read`/`Glob`/`Grep`/`LS`. Configurable.
- **`injection`** — `profile(actor_id)` and `topical(actor_id, project_id, query)` with pre-inject redaction, dedup across paths, token-budget caps, formats output as `<remembered source="profile|topical">…</remembered>` blocks.
- **`hooks/`** — five lifecycle handlers wired through `_common.record_event(...)`. `session_start.py` and `user_prompt_submit.py` additionally call `injection` and emit to stdout.
- **`mcp_server`** — five MCP tools over stdio (`mcp` Python SDK).
- **`installers/`** — per-harness JSON-config writers: `claude_code.py` (`.claude/settings.json`), `cursor.py` (`.cursor/hooks.json`), `codex.py` (`.codex/hooks.json` + `~/.codex/config.toml` flag). Idempotent.
- **`cli`** — admin entry points: `install`, `status`, `drain`, `audit`, `redaction-test`, `provision-memory`.

### Architectural commitments

Non-negotiable, sourced from `CONTEXT.md` and `docs/adr/0001–0004`:

- Adapter is **transport-only**; AgentCore owns extraction. (ADR-0001)
- Hooks (write + auto-inject) plus MCP (curate/search), with disjoint responsibilities. Tenancy is `actor + project + session`; org boundary = Memory ARN binding (no per-call `org_id`). (ADR-0002)
- Two write paths into one Memory: `CreateEvent` for the extraction transcript, `BatchCreateMemoryRecords` to `/audit/{actor}/{project}/{session}/` for audit. (ADR-0003)
- Hybrid I/O: synchronous reads, SQLite-spooled async writes. `actor_id` from `sts:GetCallerIdentity` with allowlisted impersonation override. (ADR-0004)

### Contracts that won't change without an ADR amendment

- Hook stdin → `CanonicalEvent` (Pydantic, validated) — schema versioned.
- `CanonicalEvent` → redaction pipeline → spool entry — every string field traversed, redactions metadata-recorded.
- Spool entry → drainer → `CreateEvent` *or* `BatchCreateMemoryRecords` keyed by stream tag.
- Retrieval response → pre-inject redaction → `<remembered>` block string → stdout (hooks) or MCP tool result.
- MCP tool input/output shapes follow the `mcp` Python SDK contracts; no custom transport.

### Distribution

Single `agent-memory` console entry installed via `uv tool install` / `pipx`. One binary, three modes (hook / mcp-server / cli) dispatched by argv. The drainer runs as a per-user daemon (systemd-user / launchd / fallback `nohup`); hooks treat it as already-running and don't multi-instance.

## Testing Decisions

Behaviour-focused. Tests assert what each module does at its boundary; internals stay free to refactor.

### Heaviest test investment (load-bearing for security, durability, correctness)

- **`redaction`** — golden-positive tests for every regex (each pattern triggers a typed replacement), golden-negative tests for false-positive resistance (git SHAs, base64 in commit messages, plausible-looking-but-not-secret hex), idempotency on already-redacted input, fail-closed when a scrubber crashes. This is the security boundary; under-testing is a CVE waiting.

- **`spool`** — append/ack round-trip, idempotency on retry, eviction with `spool_overflow` markers, dead-letter after threshold, drainer resumption after process crash, restart-safe via per-event UUID. Use a fake backend that returns controlled failure sequences (success / throttle / 5xx / network-timeout / partial-batch-failure) to drive the drainer through every state.

- **`identity`** — ARN parser matrix (assumed-role with SSO username, plain IAM user, role-only with no human attribution), override allowlist (allowed and rejected paths, malformed allowlist, override env var with no allowlist match), STS failure handling.

- **`backend/agentcore`** — every wrapper exercised via `botocore.stub.Stubber` with realistic AgentCore responses. Pagination on `ListMemoryRecords`, throttling, validation errors, large-payload truncation, namespace builder edge cases (trailing-slash invariant).

- **`backend/strategies`** — discovery with two strategies, three strategies, none. Config override precedence (override pins one role to a specific ID, leaves others to discovery).

- **`hooks`** — per-harness stdin parsing using real fixture payloads from Claude Code, Cursor, and Codex. Event construction, redaction call, spool write side-effect (mocked spool). Injection stdout for `SessionStart` and `UserPromptSubmit` (mocked retrieval).

- **`installers`** — golden-file comparison of generated hook configs per harness; idempotent install (running twice is a no-op); detection (skip harness whose dir doesn't exist).

### Lighter test investment (lower-risk integration glue)

- **`cli`** — smoke tests on entry points; the heavy lifting is in the modules they call.
- **`mcp_server`** — request/response per tool against a mocked backend. The `mcp` SDK handles transport.

### Patterns to mirror

- `botocore.stub.Stubber` examples for AgentCore mocking (no exact local analogue yet — borrow patterns from `boto3` documentation).
- `mcp` Python SDK example tests for tool-level testing.
- Bratanič's `agent-memory-hooks-neo4j` repo for hook-stdin fixtures across harnesses (the rest of his architecture is rejected, but the hook payload shapes are ground truth).

### End-to-end

Real-AgentCore runs happen on the developer's personal laptop (PR10 in the implementation plan), not in CI. PRs that touch `backend/agentcore.py` or namespace shapes carry a `needs end-to-end on personal laptop` annotation.

## Out of Scope

- **Demo backend** of any flavour — mem0 self-hosted, mem0 Cloud, custom AgentCore mock. Tests use mocked SDK responses; real testing happens against AgentCore on the developer's personal laptop.
- **Knowledge graph or custom dream-phase / extraction logic** inside this project. AgentCore strategies own this.
- **Non-AgentCore backends.** A pluggable driver layer is *not* designed in v1; re-introducible later by extracting `backend/agentcore.py` behind a Protocol.
- **LLM-based redaction pass** for context-dependent secrets. v1 is regex/heuristic only.
- **OIDC/SSO token-bound identity.** v1 uses STS-derived `actor_id`.
- **Multi-Memory profile switching** (one developer working across two orgs from the same machine). Single Memory ARN per adapter instance.
- **Air-gapped or non-AWS deployment.**
- **S3 tee for compliance retention** beyond AgentCore's window. The audit stream is in AgentCore only at v1.
- **Alerting on dead-letter accumulation** (visibility only via `agent-memory cli status`).
- **Per-call `org_id` field.** The Memory ARN is the org boundary.

## Further Notes

- `CONTEXT.md` is the live source of truth for terminology and architectural commitments. Read it before answering architectural questions; it may have evolved past this PRD.
- ADRs 0001–0004 capture the load-bearing decisions with their rejected alternatives. Each was the result of real grilling. **Don't relitigate them without new information.**
- `docs/implementation-plan.md` sequences the work into 10 PRs, each independently shippable, each leaving `main` green. PR1 is skeleton + event schema; PR10 is end-to-end on real AgentCore. Tactical decisions (TOML schema details, exact regex set, drainer process management) are intentionally deferred to the PR that needs them.
- AgentCore semantics are ground truth. When the adapter and AgentCore disagree, change the adapter. We are guests in AgentCore's house; portability is not promised at v1.
- Strategy choice on the AgentCore Memory is a **deployment-time** decision the operator makes at `CreateMemory`. A `provision-memory` admin CLI ships a recommended trio (`SEMANTIC` + `USER_PREFERENCE` + `SUMMARY`) but does not enforce it; the adapter discovers whatever the operator configured and adapts.
