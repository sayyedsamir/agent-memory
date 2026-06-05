# All five hook handlers recording end-to-end

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

Extend slice 01 to all five lifecycle hooks: `session_start`, `user_prompt_submit`, `pre_tool_use`, `post_tool_use`, `stop`. Each is a `agent-memory hook <name>` subcommand. A shared `record_event` helper builds the `CanonicalEvent` from event-type-specific Pydantic payloads (`SessionStartPayload`, `UserPromptPayload`, `PreToolPayload`, `PostToolPayload`, `StopPayload`) and writes via the existing AgentCore client.

Identity and tenancy are still hardcoded (slice 03 fixes that). Writes are still synchronous (slice 09 fixes that). Audit-stream split is still future (slice 08).

Hook stdin shapes follow Claude Code's lifecycle event format. Other harnesses come in slice 12; for this slice, only Claude Code fixtures are committed.

## Acceptance criteria

- [ ] All five `agent-memory hook <name>` subcommands accept Claude Code stdin payloads from committed fixtures and produce a successful `CreateEvent` call.
- [ ] `event_type` is a discriminated union; the right `payload` model validates per type.
- [ ] A complete synthetic session (1 session_start + 3 user prompts + 5 tool calls (pre+post each) + 1 stop = 15 events) produces 15 events visible via `ListEvents`.
- [ ] Stdin parsing is robust: malformed JSON returns a clean error, doesn't crash, doesn't write a partial event.
- [ ] Unit tests cover each hook handler's stdin parsing + payload construction + write call.
- [ ] `agent-memory hook` (no subcommand) prints usage with all five handlers listed.

## Blocked by

- `01-tracer-hook-agentcore-roundtrip.md` — needs the AgentCore client, the canonical event model, and the entry-point dispatch.

## User stories

1, 2, 16.
