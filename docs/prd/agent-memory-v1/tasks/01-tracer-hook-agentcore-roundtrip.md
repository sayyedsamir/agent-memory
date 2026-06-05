# Tracer hook → AgentCore round-trip

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

The smallest possible end-to-end path through the system: one hook fires, one event reaches AgentCore. No identity, no tenancy derivation, no redaction, no spool, no installer.

A single `UserPromptSubmit` hook handler reads stdin, constructs a minimal `CanonicalEvent` (Pydantic, `schema_version="1"`), and calls AgentCore `CreateEvent` synchronously. The `agent-memory` console entry point dispatches `agent-memory hook user-prompt-submit` to the handler. `actor_id`, `project_id`, and `memory_arn` come from a hardcoded `~/.config/agent-memory/config.toml`; `session_id` is a fresh UUID per hook fire (no propagation yet).

The user wires the hook into Claude Code by hand-editing `.claude/settings.json` once for verification — no installer module yet. AWS credentials use the default boto3 credential chain.

The point is: prove the round-trip on real AgentCore. Subsequent slices replace each placeholder.

## Acceptance criteria

- [ ] `pyproject.toml` defines an `agent-memory` console script. Running `agent-memory --help` lists `hook` and shows a usage line.
- [ ] `agent-memory hook user-prompt-submit` reads JSON from stdin and writes a `CreateEvent` call to AgentCore.
- [ ] `CanonicalEvent` Pydantic model serialises round-trip without loss. `schema_version` is `"1"`. Required fields: `event_id`, `timestamp`, `actor_id`, `project_id`, `session_id`, `event_type`, `payload`.
- [ ] On a real AgentCore Memory, executing the hook with a fixture stdin produces an event listable via `ListEvents` for that `actorId` + `sessionId`.
- [ ] Unit tests with `botocore.stub.Stubber` cover the happy path and one AWS error path (assert the error surfaces, doesn't get swallowed).
- [ ] A short README snippet documents the manual `.claude/settings.json` wiring for verification.

## Blocked by

- None — can start immediately.

## User stories

PRD stories 1, 2, 3 (this is the foundation that proves the integration concept; the value those stories describe doesn't ship until later slices).
