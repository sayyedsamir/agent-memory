# MCP server with 5 tools

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

A stdio MCP server using the `mcp` Python SDK, invoked as `agent-memory mcp-server`. Exposes exactly five tools to the agent:

| Tool | Behavior |
|---|---|
| `search_memory(query, top_k=5, filters={})` | Semantic search the actor + project's `SEMANTIC` namespace; return results. |
| `pin_memory(content, tags=[], scope="actor"|"project")` | Direct write of a long-term record into the appropriate namespace via `BatchCreateMemoryRecords`. |
| `update_memory(memory_id, content?, tags?)` | Modify an existing record. |
| `delete_memory(memory_id)` | Delete an existing record. |
| `profile_summary()` | Return the same payload SessionStart injection (slice 05) constructs. |

Identity (`actor_id`, `project_id`) is resolved per slice 03 — the MCP server is started by the harness and inherits the same AWS credential chain as the hooks.

Pre-write redaction applies to `pin_memory` content; pre-inject redaction applies to `search_memory` and `profile_summary` results.

## Acceptance criteria

- [ ] `agent-memory mcp-server` runs as a stdio MCP server. `mcp` SDK protocol handshake completes.
- [ ] Each tool publishes a correct input schema (verified with a synthetic MCP client test).
- [ ] `search_memory("authentication", top_k=3)` returns up to 3 results scoped to the calling actor + project.
- [ ] `pin_memory("user prefers bun", tags=["tooling"], scope="actor")` writes a record visible via subsequent `search_memory`.
- [ ] `update_memory(id, content="...")` modifies the record; subsequent fetch reflects the change.
- [ ] `delete_memory(id)` removes the record; subsequent search no longer returns it.
- [ ] `profile_summary()` returns the same content slice 05 injects at SessionStart.
- [ ] Unit tests use a stubbed backend; one integration test runs against a real Memory.

## Blocked by

- `07-strategy-discovery.md` — MCP tools query/write into the same discovered namespaces as the hooks.

## User stories

4, 5.
