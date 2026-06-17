# CONTEXT

Persistent memory adapter for AI coding agents. Records sessions via hooks, queries memories via MCP, injects memories into agent context.

> **BACKEND CHANGE (branch `feat/postgres-backend`, ADR-0005):** storage and embedding are no longer delegated to AgentCore. They are owned by a **backend memory service** (`agent-memory server`) on Postgres + pgvector, which the adapter talks to over HTTP (`MemoryServiceClient`). The service holds the embedding-gateway key and does all embedding; clients send text. Distillation stays **client-side** (it shells out to the harness's own model at session end). The glossary below is still accurate for hooks, MCP tools, tenancy, redaction, spool, and injection. The AgentCore-specific terms (**Driver**, **Memory ARN**, **Strategy**, STS identity) are superseded — see ADR-0005 and the README for the mapping: memory `type` ∈ preference/semantic/summary replaces strategies; `actor_id` comes from the git identity; the `events` + `memories` tables replace the audit/extraction streams; the adapter reaches them via `service_url` (`AGENT_MEMORY_SERVICE_URL`).

## Glossary

**Harness** — The agent scaffold around an LLM (Claude Code, Cursor, Codex, Cline). Our project plugs *into* harnesses; it is not itself a harness.

**Hook** — A shell-invoked lifecycle event handler (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`). Runs *outside* the harness's model session. Deterministic — fires regardless of model judgment. Hooks are the primary write path and the primary auto-injection path.

**MCP tool** — A tool the agent's LLM can consciously call mid-task. Five tools exposed: `search_memory` (semantic search), `pin_memory` (explicit "remember this"), `update_memory` (correct a stale memory), `delete_memory` (explicit forget), `profile_summary` (read-only digest of stable preferences). Recording and auto-retrieval are *not* MCP tools — they belong to hooks. **Two transports, one surface:** these same five tools are also exposed as **CLI subcommands** (`agent-memory search-memory`, `pin-memory`, `update-memory`, `delete-memory`, `profile-summary`) for harnesses where MCP is unavailable (e.g. Cursor with org-disabled MCP). Both transports delegate to one shared `dispatch_tool`, so semantics never drift; the Cursor installer writes an always-applied rule telling the agent to prefer native MCP tools when present and fall back to the CLI otherwise (see ADR-0006).

**Adapter** — This project. A transport-only layer between harnesses and a memory backend. Owns hooks, MCP tools, tenancy, the canonical event schema, and the redaction layer. Does *not* own storage or extraction.

**Driver** — A backend-specific implementation of the adapter's storage interface. One driver per backend: AgentCore (production), mem0 (demo). Drivers translate canonical operations to backend-native calls.

**Memory ARN / Memory resource** — The backend tenant container. On AgentCore, an AWS resource ARN. On mem0, a deployed instance. The adapter is configured with one (per running instance), and that resource defines the org boundary. Org is *not* a per-call field.

**Strategy** (AgentCore) — A configured extraction pipeline (Built-in / Built-in-overrides / Self-managed). Owns the LLM call that turns events into long-term records. *Not* abstracted by the adapter — flows through as backend-native config. Strategy choice is a deployment-time decision (operator configures the Memory resource), not an adapter design decision. The adapter discovers configured strategies at startup via the strategy-list API and caches their IDs and namespace templates; `config.toml` can override or pin specific strategies if needed.

**Actor** — The end user. Derived from `sts:GetCallerIdentity` at startup: SSO username for SSO principals, IAM username otherwise. CloudTrail-verifiable (the same principal logged by AWS). `AGENT_MEMORY_ACTOR_ID_OVERRIDE` is honored only when the caller principal appears on the config `trusted_impersonators` allowlist (e.g. CI bot impersonating the triggering developer); default is no override.

**Project** — The codebase the actor is working in. Derived in order: `AGENT_MEMORY_PROJECT_ID` env → `.agent-memory/config.toml` → `git remote get-url origin` parsed to `owner/repo` → `basename $PWD`.

**Session** — A single coding session. Minted by the adapter at `SessionStart` as a UUIDv7 (time-ordered). The harness's native session ID is preserved as `metadata.harness_session_id`.

**Audit stream** — Full-fidelity, append-only record of every hook event, written to AgentCore via `BatchCreateMemoryRecords` into the `/audit/{actorId}/{projectId}/{sessionId}/` namespace. No strategy is configured for `/audit/*`, so records are stored verbatim and not extracted. IAM gates access via the `bedrock-agentcore:namespacePath` condition.

**Extraction stream** — A synthesised conversational transcript (user prompts + assistant final messages + meaningful tool calls like `Edit`/`Write`/`Bash`, rendered turn-by-turn) written to AgentCore via `CreateEvent`. Configured strategies extract long-term records from this. Skips `Read`/`Glob`/`Grep`/`LS` noise.

**Profile injection** — Memory injected into the system prompt at `SessionStart`. Stable, identity-level (preferences, role, conventions). Token budget ~400.

**Topical injection** — Memory injected into the user message at `UserPromptSubmit`, semantically matched against the prompt. Top-k 3, token budget ~1200.

**Dream / extraction phase** — The LLM-driven distillation of raw events into long-term records. Owned by the *backend* (AgentCore strategies; mem0's `add()`-time extraction). The adapter does not run a dream phase.

**Redaction layer** — Regex/heuristic scrubbers applied to every string field in canonical events. Default set: AWS keys, GitHub PATs, JWTs, Slack tokens, private-key headers, env-var patterns (`PASSWORD=…`, `TOKEN=…`), high-entropy strings near sensitive keywords. Applied pre-write to AgentCore *and* pre-inject on retrieval. Fail-closed: scrubber failure drops the payload. Replacement is typed (`<REDACTED:github_pat>`) and metadata records every redaction.

**Local spool** — Per-machine SQLite database (`~/.local/state/agent-memory/spool.db`) where hook writes are durably appended before being shipped to AgentCore. A background drainer batches spool events to `CreateEvent` / `BatchCreateMemoryRecords` with exponential-backoff retry, idempotency via per-event UUID, and a configurable size cap (default 100 MB) with `spool_overflow` markers when evicted. Reads (retrieval for injection) skip the spool and call AgentCore directly, fail-soft on error. Optional 5-minute profile cache for SessionStart degradation.

## Architectural commitments

1. **Dual integration**: hooks (deterministic write/inject) + agent-driven tools for query/curate. The tool surface has two transports — MCP where enabled, a CLI + Cursor rule where MCP is disabled (ADR-0006).
2. **Adapter is transport-only**: extraction lives at the backend (AgentCore strategies / mem0 internals). The adapter does not own a knowledge graph or a dream phase.
3. **AgentCore-shaped driver interface**: events, actors, sessions, namespaces. mem0 driver maps to this via metadata-encoded namespaces.
4. **Tenancy**: `actor + project + session` per call. Org boundary = backend resource binding.
5. **Split write path**: full-fidelity audit + balanced extraction stream.
6. **Dual injection**: `SessionStart` (profile) + `UserPromptSubmit` (topical), plus the agent-driven tool surface (`search_memory` etc.) for explicit pulls — reachable over MCP or, where MCP is disabled, the CLI.
