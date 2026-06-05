# Implementation plan

Living document. Tracks the path from the current empty repo to a working v1.

## Module layout

```
agent-memory/
├── pyproject.toml
├── README.md
├── CONTEXT.md
├── docs/
│   ├── adr/
│   │   ├── 0001-adapter-as-transport.md
│   │   ├── 0002-hooks-plus-mcp.md
│   │   ├── 0003-split-write-path.md
│   │   └── 0004-spool-and-sts-identity.md
│   └── implementation-plan.md
├── src/
│   └── agent_memory/
│       ├── __init__.py
│       ├── config.py              # Loads ~/.config/agent-memory/config.toml + .agent-memory/config.toml + env
│       ├── identity.py            # sts:GetCallerIdentity → actor_id; override allowlist
│       ├── tenancy.py             # actor / project / session derivation
│       ├── events.py              # Pydantic canonical event schema
│       ├── redaction/
│       │   ├── __init__.py
│       │   ├── scrubbers.py       # regex set: AWS keys, GH PATs, JWTs, env-var patterns, …
│       │   └── pipeline.py        # apply scrubbers to all string fields; fail-closed
│       ├── backend/
│       │   ├── __init__.py
│       │   ├── agentcore.py       # boto3 wrapper: CreateEvent, BatchCreateMemoryRecords, RetrieveMemoryRecords, ListMemoryRecords
│       │   └── strategies.py      # discovery at startup; cache; config override
│       ├── spool/
│       │   ├── __init__.py
│       │   ├── store.py           # SQLite WAL: append, ack, evict, dead-letter
│       │   └── drainer.py         # per-user daemon: batch, retry, backoff
│       ├── extraction.py          # synthesise conversation transcript from hook events
│       ├── injection.py           # SessionStart profile + UserPromptSubmit topical retrieval & formatting
│       ├── hooks/
│       │   ├── __init__.py
│       │   ├── _common.py         # event construction, redaction, spool write
│       │   ├── session_start.py
│       │   ├── user_prompt_submit.py
│       │   ├── pre_tool_use.py
│       │   ├── post_tool_use.py
│       │   └── stop.py
│       ├── mcp_server.py          # 5 tools, stdio transport
│       ├── installers/
│       │   ├── __init__.py
│       │   ├── base.py
│       │   ├── claude_code.py     # writes .claude/settings.json
│       │   ├── cursor.py          # writes .cursor/hooks.json
│       │   └── codex.py           # writes .codex/hooks.json + ~/.codex/config.toml flag
│       └── cli.py                 # admin: install, status, drain, audit, redaction-test
└── tests/
    ├── conftest.py
    ├── fixtures/
    │   └── boto_stub.py           # boto3 stubber configured for AgentCore
    ├── test_redaction.py
    ├── test_tenancy.py
    ├── test_events.py
    ├── test_spool_store.py
    ├── test_spool_drainer.py
    ├── test_extraction.py
    ├── test_injection.py
    ├── test_hooks_session_start.py
    ├── test_hooks_user_prompt_submit.py
    ├── test_hooks_pre_tool_use.py
    ├── test_hooks_post_tool_use.py
    ├── test_hooks_stop.py
    ├── test_mcp_server.py
    └── test_backend_agentcore.py
```

Distribution: `uv tool install agent-memory` (or `pipx install`). Single `agent-memory` console entry point that dispatches to hook / mcp-server / cli mode based on the first argument and stdin shape.

## PR sequence

Each PR is independently shippable, has tests, and leaves `main` green.

### PR1 — Skeleton + canonical event schema
- `pyproject.toml` (Python 3.11+, deps: `pydantic`, `boto3`, `mcp`, `tomli`, `aiosqlite`).
- `src/` layout, console-entry stub.
- `events.py` — Pydantic models for `CanonicalEvent`, per-event-type payloads (`SessionStartPayload`, `UserPromptPayload`, `PreToolPayload`, `PostToolPayload`, `StopPayload`), `EventContext`, `RedactionMark`. `schema_version = "1"`.
- `config.py` — TOML loading, env override, schema validation.
- Tests: round-trip serialize, schema-version field, missing-required validation.

### PR2 — Identity + tenancy
- `identity.py` — `sts:GetCallerIdentity` call, ARN parser (assumed-role / IAM user), override allowlist enforcement.
- `tenancy.py` — `derive_actor_id`, `derive_project_id` (env → `.agent-memory/config.toml` → `git remote` → `basename pwd`), `mint_session_id` (UUIDv7).
- Tests: ARN parsing matrix, override allowlist (allowed and rejected), project derivation precedence, session UUIDv7 ordering.

### PR3 — Redaction layer
- `redaction/scrubbers.py` — regex set with named patterns and typed replacement (`<REDACTED:type>`).
- `redaction/pipeline.py` — walk Pydantic event tree, apply scrubbers to every string, return event + redaction metadata. Fail-closed: scrubber crash drops payload.
- Tests: known-positive (each pattern triggers), known-negative (git SHAs not redacted as random hex), idempotency (re-running on already-scrubbed input is a no-op), fail-closed behaviour.

### PR4 — Spool
- `spool/store.py` — SQLite WAL with `events(uuid, payload, created_at, ack_at, attempt_count, dead_letter_at)`. Append, list-pending, ack, evict-oldest, dead-letter. 100 MB default cap.
- `spool/drainer.py` — async drainer: pulls batches up to N=50, ships via injected backend, exponential backoff (1s → 5min), dead-letters after 24 h.
- Tests: append + ack round-trip, idempotency on retry, eviction with overflow marker, dead-letter after threshold, drainer resumption after crash (mock backend with controlled failures).

### PR5 — AgentCore backend
- `backend/agentcore.py` — boto3 client construction (default credential chain), wrappers for `CreateEvent`, `BatchCreateMemoryRecords`, `RetrieveMemoryRecords`, `ListMemoryRecords`. Namespace builders for `/audit/...` and strategy namespaces.
- `backend/strategies.py` — discovery at startup (lists strategies on the configured Memory ARN), caches `{role: SEMANTIC|USER_PREFERENCE|SUMMARY → strategyId}`. Config override merged on top.
- Tests: boto3-stubbed responses for each wrapper. Discovery with two strategies, three strategies, none. Config override precedence.

### PR6 — Hook handlers
- `hooks/_common.py` — `record_event(event_type, raw_hook_payload)`: build `CanonicalEvent` → redact → write to spool (audit + extraction streams). Read tenancy from cached identity.
- `hooks/session_start.py` — additionally calls `injection.profile()` and prints to stdout for harness injection.
- `hooks/user_prompt_submit.py` — additionally calls `injection.topical(prompt)` and prints.
- `hooks/pre_tool_use.py`, `post_tool_use.py`, `stop.py` — record only.
- Tests: each hook's stdin parsing (Claude Code / Cursor / Codex shapes), event construction, spool write side-effect (mocked), injection stdout (mocked retrieval).

### PR7 — Injection
- `injection.py` — `profile(actor_id)` queries the `USER_PREFERENCE` namespace (top-k by recency); `topical(actor_id, project_id, query)` queries `SEMANTIC` namespace (semantic search, top-k=3). Pre-inject redaction. Output formatting (`<remembered source="profile">…</remembered>`). Token budgets enforced (cuts off list when exceeded).
- Tests: empty results path, redaction on retrieved content (defense-in-depth), budget enforcement, dedup across profile and topical paths.

### PR8 — MCP server
- `mcp_server.py` — `mcp` (modelcontextprotocol Python SDK) stdio server with tool definitions for `search_memory`, `pin_memory`, `update_memory`, `delete_memory`, `profile_summary`. Uses the same backend module.
- Tests: each tool's request/response, parameter validation, backend integration (stubbed).

### PR9 — Per-harness installers
- `installers/base.py` — common interface: `detect()` (is the harness present?), `install()` (write hook config), `uninstall()`.
- `installers/claude_code.py` — writes `.claude/settings.json` hooks block. Invokes `agent-memory hook session-start` (etc.) as the command.
- `installers/cursor.py` — writes `.cursor/hooks.json`.
- `installers/codex.py` — writes `.codex/hooks.json` and ensures `~/.codex/config.toml` has `codex_hooks = true`.
- `cli.py install` — auto-detects installed harnesses, runs each installer.
- Tests: golden-file comparison of generated configs per harness; idempotent install (running twice is a no-op).

### PR10 — End-to-end on real AgentCore
- A `provision-memory` admin CLI command: creates a Memory resource with the recommended strategy trio (`SEMANTIC` + `USER_PREFERENCE` + `SUMMARY`) and namespace templates documented in CONTEXT.md.
- Smoke test script: runs a synthetic session through the full pipeline against a real AgentCore Memory.
- README walkthrough: from `uv tool install` to first injected memory.

## Open tactical decisions (handle in their PRs, no need to relitigate)

- Pydantic event field set (PR1).
- TOML config file schema (PR1).
- Exact regex set for default scrubbers (PR3).
- SQLite schema details and indexing (PR4).
- Drainer process management — systemd-user vs launchd vs simple `nohup` background (PR4 / PR9).
- Per-harness hook JSON exact shapes (PR9 — pin to the version of each harness available at PR time).
- Injection format string and token-budget tuning (PR7).
- MCP tool input schemas (PR8).

## Out of scope for v1

- Demo backend (mem0 or otherwise).
- LLM-based redaction pass.
- OIDC/SSO token-bound identity.
- Multi-Memory profile switching ("work" vs "personal").
- Provisioning automation beyond the single `provision-memory` CLI.
- Alerting on dead-letter accumulation.
- S3 tee for compliance retention beyond AgentCore's window.
- Air-gapped or non-AWS deployment.
