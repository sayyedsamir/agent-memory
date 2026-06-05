# agent-memory

Persistent memory adapter for AI coding agents (Claude Code, Cursor, Codex). Backed by AWS Bedrock AgentCore Memory.

The adapter is **transport-only** — it records sessions via hooks, queries memory via MCP, and injects retrieved memory into the agent's context. Storage and extraction live in AgentCore. See [`CONTEXT.md`](CONTEXT.md) for the design glossary and [`docs/adr/`](docs/adr/) for the load-bearing decisions.

## Status

All thirteen code slices are complete (slices 01–13 in [`docs/prd/agent-memory-v1/tasks/`](docs/prd/agent-memory-v1/tasks/)). The remaining slice 14 is HITL end-to-end verification on real AgentCore credentials — see "End-to-end verification" below.

## Architecture in one paragraph

Five lifecycle hooks (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) are installed into each harness via `agent-memory install`. Hooks normalise the harness's stdin into a canonical `CanonicalEvent`, redact secrets via a regex/heuristic chain, append to a local SQLite WAL spool, and (for `SessionStart` / `UserPromptSubmit`) emit a `<remembered>` block to stdout for the harness to prepend to the model context. A separate `agent-memory drainer` process pulls from the spool and ships to AgentCore: every event becomes an audit record under `/audit/{actor}/{project}/{session}/` via `BatchCreateMemoryRecords`; meaningful events also become a conversation turn via `CreateEvent` so AgentCore strategies can extract long-term records. The agent itself can call five MCP tools (`search_memory`, `pin_memory`, `update_memory`, `delete_memory`, `profile_summary`) for explicit curation. Identity is derived from `sts:GetCallerIdentity` so the audit log's `actor_id` matches the CloudTrail principal.

## Install

```sh
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
```

`agent-memory --help` should print usage.

## Configure

Create `~/.config/agent-memory/config.toml`:

```toml
memory_arn = "arn:aws:bedrock-agentcore:us-west-2:123456789012:memory/your-memory-id"
aws_region = "us-west-2"

# Optional — when omitted, identity.py derives actor_id from sts:GetCallerIdentity
# and tenancy.py derives project_id from git remote → cwd.
# actor_id = "alice@example.com"
# project_id = "acme/repo"

# Optional — set strategy IDs explicitly to bypass control-plane discovery.
# [strategies]
# preferences = "userpref-..."
# semantic    = "semantic-..."
# summary     = "summary-..."

# Optional — only honored for AGENT_MEMORY_ACTOR_ID_OVERRIDE on these principals.
# trusted_impersonators = ["arn:aws:iam::123456789012:role/CIRunner"]
```

AWS credentials follow boto3's default chain (env, `~/.aws/credentials`, IAM role).

## Provision an AgentCore Memory

Skip if you already have one:

```sh
agent-memory provision-memory --name=my-memory --region=us-west-2
# Prints the plan + exits non-zero. Re-run with --yes to actually create.

agent-memory provision-memory --name=my-memory --region=us-west-2 --yes
# created: arn:aws:bedrock-agentcore:us-west-2:123:memory/my-memory-...
```

Copy the printed ARN into `~/.config/agent-memory/config.toml`.

## Wire into a harness

In a project repo:

```sh
agent-memory install                       # auto-detects Claude Code / Cursor / Codex
agent-memory install --harness=claude-code # explicit
```

Reverse with `agent-memory uninstall`. Both are idempotent and preserve user-owned hooks/MCP servers.

## Run the drainer

A long-running per-user process that ships spooled writes to AgentCore:

```sh
nohup agent-memory drainer >/dev/null 2>&1 &
# or wrap in systemd-user / launchd for production
```

Hook-write latency is dominated by SQLite WAL (~5 ms) — drainer outages do not block the harness, and writes accumulate in the spool until connectivity returns.

## Operations

```sh
agent-memory status [--json]               # spool stats + AgentCore reachability
agent-memory dashboard [--port=7420] [--open]  # local web UI at 127.0.0.1
agent-memory drain                         # synchronous flush, exit when empty
agent-memory audit --since=24h [--json]    # list /audit/ records for the current actor+project
agent-memory redaction-test < some.txt     # dry-run scrubbers without writing anywhere
```

## End-to-end verification (slice 14, HITL)

Run **on a machine where AWS credentials resolve to a principal with the right `bedrock-agentcore:*` permissions on your Memory ARN.** Don't run this in CI — it makes real API calls and writes records you'll want to clean up afterwards (the script does this for you unless you pass `--skip-cleanup`).

```sh
.venv/bin/python scripts/e2e.py
```

The script walks through six steps:

1. **Reachability** — load config, derive `actor_id` / `project_id`, `sts:GetCallerIdentity`.
2. **Synthesise** a representative session (`SessionStart`, three user prompts, a Bash tool call, a Read, an Edit, `Stop`) and append events to the local spool.
3. **Drain** the spool synchronously to AgentCore via the same code path as the production drainer.
4. **Audit query** — `ListMemoryRecords` under `/audit/{actor}/{project}/{session}/`, verify all events appear.
5. **Extraction poll (slow)** — strategies extract asynchronously; the script polls the SEMANTIC + USER_PREFERENCE namespaces for up to 5 minutes. Skip with `--skip-extraction-check` if you don't want to wait.
6. **Cleanup** — delete the audit records the script created. Skip with `--skip-cleanup` to inspect manually.

Exit `0` is a clean pass. If a step fails, the script prints `FAIL: <reason>` to stderr and exits non-zero.

After the script passes, end-to-end against a real harness is the final check:

1. `agent-memory install --harness=claude-code` in a project repo.
2. Restart Claude Code in that repo, send a few prompts, exit.
3. Wait a few minutes for AgentCore extraction, then start a fresh Claude Code session.
4. The system prompt should carry a `<remembered source="profile">…</remembered>` block reflecting preferences from the prior session.

If something doesn't match — wire-shape errors, missing extraction, namespace mismatches — bring the failing step's output back and we'll fix it.

## Tests

```sh
.venv/bin/pytest
# 313 passed
```

All unit tests run against mocked boto3 clients. Real AgentCore is exercised only via `scripts/e2e.py`.

## Documentation

- [`CONTEXT.md`](CONTEXT.md) — glossary and architectural commitments.
- [`docs/adr/0001`–`0004`](docs/adr/) — load-bearing architectural decisions with rejected alternatives.
- [`docs/prd/agent-memory-v1.md`](docs/prd/agent-memory-v1.md) — product requirements.
- [`docs/prd/agent-memory-v1/tasks/`](docs/prd/agent-memory-v1/tasks/) — fourteen vertical-slice task files.
- [`docs/implementation-plan.md`](docs/implementation-plan.md) — module layout and PR sequencing.

## License

Apache-2.0.
