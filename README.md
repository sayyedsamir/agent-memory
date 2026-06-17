# agent-memory

Persistent memory adapter for AI coding agents (Claude Code, Cursor, Codex). Backed by **Postgres + pgvector**.

> **Backend:** this branch (`feat/postgres-backend`) runs on Postgres. The adapter records sessions via hooks, distills durable memories with the *client harness's own model* at session end, embeds them through a LiteLLM gateway, stores them in Postgres + pgvector, and injects retrieved memory into the agent's context. The earlier AWS Bedrock AgentCore implementation lives on `main`. See [`docs/adr/0005`](docs/adr/0005-postgres-backend-and-git-identity.md) for the migration decision and [`CONTEXT.md`](CONTEXT.md) for the glossary.

> ⚠️ **Temporary backend:** the local Postgres + memory-service stack in [Run the backend](#run-the-backend-temporary-for-testing) is a **stand-in for testing only**, so the full pipeline runs on a laptop until the shared dev environment is provisioned. Moving to the real backend is a config change (repoint `AGENT_MEMORY_SERVICE_URL` / `DATABASE_URL`), not a code change.

## Architecture in one paragraph

Five lifecycle hooks (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) are installed into each harness via `agent-memory install`. Hooks normalise the harness's stdin into a canonical `CanonicalEvent`, redact secrets via a regex/heuristic chain, and append to a local SQLite WAL spool (so the hook returns in ~5 ms regardless of DB state). At `SessionStart` / `UserPromptSubmit` they also emit a `<remembered>` block: profile injection lists the actor's stored *preferences*; topical injection embeds the prompt and pgvector-searches the actor's *semantic* memories. At `Stop`, a detached `agent-memory distill` pass reads the session's turns and asks the harness's **own** model (`claude -p`, `cursor-agent -p`, gateway fallback) to distill durable memory candidates, which it enqueues to the spool. A separate `agent-memory drainer` process pulls from the spool: audit events are inserted into the Postgres `events` table; distilled candidates are embedded via the gateway and upserted into `memories` (with an HNSW cosine index). The agent can call five MCP tools (`search_memory`, `pin_memory`, `update_memory`, `delete_memory`, `profile_summary`) for explicit curation. On harnesses where MCP is disabled (e.g. Cursor at the org level), the same five tools are available as `agent-memory` CLI subcommands; the Cursor installer writes an always-applied rule telling the agent to prefer native MCP and otherwise use the CLI (see [`docs/adr/0006`](docs/adr/0006-mcp-free-tool-transport.md)). Identity (`actor_id`) is derived from the local git identity.

## Quickstart

From zero to memory-backed sessions (each step is detailed in its section below):

1. **Install the CLI** — `uv venv && source .venv/bin/activate && uv pip install -e ".[dev]"`.
2. **Start the temporary test backend** — `docker compose up -d`, then `agent-memory migrate && agent-memory server`. *Local stand-in until the real dev environment is provisioned.*
3. **Configure** — `cp config.toml.example ~/.config/agent-memory/config.toml`, then `export OPENAI_API_KEY=...` and `OPENAI_BASE_URL=...` for the embedding gateway ([Configure](#configure)).
4. **Wire your harness** — run `agent-memory install` in your project repo (auto-detects Claude Code / Cursor / Codex).
5. **Run the drainer** — `nohup agent-memory drainer >/dev/null 2>&1 &` so spooled writes reach the service.
6. **Use it** — code as usual; memory is recorded and injected automatically. Pull or curate explicitly via the [memory tools](#memory-tools-cli) (MCP, or the CLI on Cursor where MCP is disabled).

## Install

```sh
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
```

`agent-memory --help` should print usage.

## Run the backend (temporary, for testing)

> **This Postgres + memory-service stack is a temporary local backend for testing only** — not the production target. It runs the whole pipeline on your machine until the shared dev environment is provisioned. The `docker compose` file lives in the repo root.

```sh
docker compose up -d                  # pgvector/pgvector:pg16 on :5432
export DATABASE_URL=postgresql://agent_memory:agent_memory@localhost:5432/agent_memory
agent-memory migrate                  # creates the events + memories tables
agent-memory server                   # memory service on http://127.0.0.1:7000
```

The **memory service** (`agent-memory server`) owns Postgres + embedding; clients
only speak HTTP to it. `DATABASE_URL` (env, server-side) and
`AGENT_MEMORY_SERVICE_URL` (env, client-side) both override their TOML values, so
**swapping this temporary stack for the real dev environment is a config change, not a
code change**: point `AGENT_MEMORY_SERVICE_URL` at the real service and drop the local
`docker compose` / `agent-memory server` steps.

## Configure

Copy the annotated example and edit it:

```sh
mkdir -p ~/.config/agent-memory
cp config.toml.example ~/.config/agent-memory/config.toml
# or keep it anywhere and point AGENT_MEMORY_CONFIG at it
```

One file serves both roles: the **client** (hooks, drainer, MCP/CLI tools, dashboard) needs `service_url`; the **server** (`agent-memory server`) needs `database_url` + `[embedding]`. On a single dev machine running both, keep everything in one file. [`config.toml.example`](config.toml.example) documents every key.

### Secrets: the embedding / gateway token & URL

Embeddings — and the headless reasoning fallback — go through a **LiteLLM / OpenAI-compatible gateway**. Its **API key is never written to the config file**: the config only names the env var that holds it (`[embedding].api_key_env`, default `OPENAI_API_KEY`). Set the token and gateway URL in your environment:

```sh
export OPENAI_API_KEY=sk-...                          # your gateway key
export OPENAI_BASE_URL=https://your-litellm-proxy/v1  # the gateway base URL
```

- The **server** always needs these — it does all embedding.
- The **client** needs them **only** if distillation falls back to the `gateway` provider (headless/CI, where the `claude` / `cursor-agent` CLIs aren't on PATH). With a real harness, the client distills via that harness's own model and needs no gateway key.
- To read the key from a differently-named variable, set `[embedding].api_key_env = "MY_VAR"`. To pin the URL in the file instead of the env, set `[embedding].base_url`.
- `model` / `dims` must match the embedding model your gateway exposes (default `oia-text-embedding-3-small`, 1536-dim); a mismatch fails loudly rather than corrupting the index.

### Environment variables

Env vars override their TOML counterparts, so the temporary stack swaps for the real dev environment with no code change.

| Variable | Used by | Purpose |
|---|---|---|
| `OPENAI_API_KEY` | server (+ client fallback) | Embedding/gateway API key. Name overridable via `[embedding].api_key_env`. |
| `OPENAI_BASE_URL` | server (+ client fallback) | Gateway base URL. Overridable via `[embedding].base_url`. |
| `DATABASE_URL` | server | Postgres DSN; overrides TOML `database_url`. Used by `server` + `migrate`. |
| `AGENT_MEMORY_SERVICE_URL` | client | Memory-service URL; overrides TOML `service_url`. |
| `AGENT_MEMORY_SERVICE_TOKEN` | client | Optional bearer token; overrides TOML `service_token`. |
| `AGENT_MEMORY_CONFIG` | both | Path to `config.toml` (else `~/.config/agent-memory/config.toml`). |
| `AGENT_MEMORY_PROJECT_ID` | client | Override the derived `project_id` (highest precedence). |
| `AGENT_MEMORY_ACTOR_ID_OVERRIDE` | client | Override `actor_id` — honored only for callers on `trusted_impersonators`. |
| `AGENT_MEMORY_DEBUG` | client | Set to enable verbose hook diagnostics for troubleshooting. |

## Wire into a harness

In a project repo:

```sh
agent-memory install                       # auto-detects Claude Code / Cursor / Codex
agent-memory install --harness=claude-code # explicit
```

Reverse with `agent-memory uninstall`. Both are idempotent and preserve user-owned hooks/MCP servers.

On **Cursor**, `install` additionally writes `.cursor/rules/agent-memory.mdc` — an always-applied rule exposing the five memory tools as CLI commands, so they work even when MCP is disabled at the org level. `.cursor/mcp.json` is still written and takes over automatically if MCP is re-enabled (the rule tells the agent to prefer native MCP). Unlike the merge-preserving hooks/MCP files, this rule is a managed artifact: `install` rewrites it, `uninstall` removes it.

## Run the drainer

A long-running per-user process that ships spooled writes to the memory service:

```sh
nohup agent-memory drainer >/dev/null 2>&1 &
# or wrap in systemd-user / launchd for production
```

Hook-write latency is dominated by SQLite WAL (~5 ms) — drainer or service outages do not block the harness, and writes accumulate in the spool until connectivity returns.

## Operations

```sh
agent-memory status [--json]               # spool stats + memory-service reachability
agent-memory dashboard [--port=7420] [--open]  # local web UI at 127.0.0.1
agent-memory drain                         # synchronous flush, exit when empty
agent-memory audit --since=24h [--json]    # list audit events for the current actor+project
agent-memory redaction-test < some.txt     # dry-run scrubbers without writing anywhere
```

## Memory tools (CLI)

The five agent-driven tools are also CLI commands — the transport for harnesses
where MCP is unavailable (the Cursor rule points the agent at these). Each prints
one JSON line to stdout:

```sh
agent-memory search-memory "topic" [--top-k=5]      # semantic search
agent-memory profile-summary                        # stable preferences
agent-memory pin-memory "fact" [--scope=actor|project] [--tag=t]
agent-memory update-memory <id> [--content=...] [--tag=t]
agent-memory delete-memory <id>
```

If the agent can't find `agent-memory`, ensure the venv `bin/` is on PATH in the
harness's shell — the same requirement the installed hooks already have.

## End-to-end verification

Full pipeline against a live backend:

```sh
docker compose up -d
export DATABASE_URL=postgresql://agent_memory:agent_memory@localhost:5432/agent_memory
agent-memory migrate && agent-memory server &          # service on :7000
export AGENT_MEMORY_SERVICE_URL=http://localhost:7000
curl -s localhost:7000/health                          # {"ok": true}
```

Then drive a session: fire a hook (spools locally) → `agent-memory distill --session=<id>`
(uses the harness CLI; mock it in tests) → `agent-memory drain` (ships to the service,
which embeds + stores) → `curl -s localhost:7000/memories/search -d '{"actor_id":"…","query":"…"}'`
should return the stored memory.

Against a real harness: `agent-memory install --harness=claude-code`, run a session,
exit; a fresh session's system prompt should carry a `<remembered source="profile">`
block reflecting the prior session.

## Tests

```sh
.venv/bin/pytest                      # unit tests (no network, no DB)
AGENT_MEMORY_TEST_DATABASE_URL=postgresql://… .venv/bin/pytest -m pg   # + real pgvector
```

Unit tests use fakes and drive the `MemoryServiceClient` through an in-process ASGI
transport over the server app; `pg`-marked tests exercise real Postgres + pgvector and
auto-skip when `AGENT_MEMORY_TEST_DATABASE_URL` is unset.

## Documentation

- [`CONTEXT.md`](CONTEXT.md) — glossary and architectural commitments.
- [`docs/adr/`](docs/adr/) — load-bearing decisions; `0005` covers the Postgres + memory-service architecture (supersedes the AgentCore-era `0001`–`0004`).
- [`docs/prd/agent-memory-v1.md`](docs/prd/agent-memory-v1.md) — product requirements.

## License

Apache-2.0.
