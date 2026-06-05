# All five hook handlers recording end-to-end

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

Extend the tracer slice so every lifecycle event is captured. Same sync write to AgentCore, same hardcoded tenancy — just complete coverage of the hook lifecycle.

- `hooks/_common.py` — shared `record_event(event_type, raw_hook_payload)`: builds `CanonicalEvent`, writes via `CreateEvent`. Single code path used by every hook.
- Five hook handlers wired to `_common`: `session_start`, `user_prompt_submit`, `pre_tool_use`, `post_tool_use`, `stop`.
- Per-event-type Pydantic payload models (`SessionStartPayload`, `UserPromptPayload`, `PreToolPayload`, `PostToolPayload`, `StopPayload`) — keep them thin; just enough fields to round-trip the harness's payload.
- Console entry dispatcher: `agent-memory hook <event-name>` invokes the right handler.
- Tests: each hook's stdin parsing against fixtures, event construction, side-effect assertion (mocked `CreateEvent` call).

## Acceptance criteria

- [ ] All five hook commands run and complete successfully against a mocked backend.
- [ ] Each hook produces a `CanonicalEvent` with the correct `event_type` discriminator.
- [ ] On the user's personal laptop, running a complete Claude Code session produces five distinct events visible in AgentCore (one `session_start`, ≥1 `user_prompt`, ≥0 `pre_tool` / `post_tool`, one `stop`).
- [ ] Hook fixtures live under `tests/fixtures/hook_payloads/` keyed by harness name (Claude Code only at this slice).
- [ ] No regression in slice 01 acceptance.

## Blocked by

- `01-tracer-hook-agentcore-roundtrip.md`

## User stories

1, 2, 16 (recording substrate; replay queries become possible once audit stream lands in slice 08).
