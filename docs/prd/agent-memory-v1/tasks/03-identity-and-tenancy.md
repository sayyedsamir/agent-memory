# Identity from STS + tenancy derivation

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

Replace the hardcoded `actor_id` / `project_id` / `session_id` from slice 02 with real derivation per ADR-0002 and ADR-0004.

- **`actor_id`**: `sts:GetCallerIdentity` at adapter startup. Parse the principal ARN — assumed-role (extract SSO username from session name), IAM user (use the username), role-only (use ARN tail). Honor `AGENT_MEMORY_ACTOR_ID_OVERRIDE` only when the calling principal is on the `trusted_impersonators` allowlist in `config.toml`; otherwise log a warning and ignore.
- **`project_id`**: derive in order — `AGENT_MEMORY_PROJECT_ID` env → `.agent-memory/config.toml` in the cwd or any parent → `git remote get-url origin` parsed to `owner/repo` → `basename $PWD`.
- **`session_id`**: minted as UUIDv7 at `SessionStart`. Persisted to a per-harness session state file (e.g. `~/.local/state/agent-memory/sessions/{harness_pid}.json`) so subsequent hooks for the same session read the same ID. The harness's native session ID is preserved as `metadata.harness_session_id` on every event.

All five hooks now emit events with derived values. No hardcoded identity remains anywhere in the codebase.

## Acceptance criteria

- [ ] Calling the adapter under an SSO assumed-role principal yields `actor_id` = the SSO session-name email/username.
- [ ] Calling under a plain IAM user yields `actor_id` = the IAM username.
- [ ] `AGENT_MEMORY_ACTOR_ID_OVERRIDE=alice` is honored when the calling principal is on `trusted_impersonators`; otherwise ignored with a warning. Test both paths.
- [ ] In a git repo with origin set, `project_id` = `owner/repo`. Outside a repo, falls back to `basename $PWD`. Env override and config override take precedence in that order.
- [ ] Five hooks called in sequence within one harness lifetime share the same `session_id`. Spawning a second harness produces a different `session_id`.
- [ ] Each event carries `metadata.harness_session_id` matching the harness's own session ID.
- [ ] Unit tests cover the ARN parser matrix, override-allowlist accept/reject, project derivation precedence, and session UUIDv7 ordering.

## Blocked by

- `02-five-hook-handlers.md` — derivation replaces hardcoded values; hooks must exist first.

## User stories

9, 10, 11.
