# End-to-end on real AgentCore + README walkthrough

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

HITL — runs against real AgentCore on the developer's personal laptop with real credentials.

## What to build

The final integration check. Two artefacts:

1. **Smoke test script** (`scripts/e2e.sh` or similar): drives a synthetic session through every layer against a real AgentCore Memory. Steps: `provision-memory` (or use an existing ARN), install hooks for one harness, run a synthetic `SessionStart` + `UserPromptSubmit` + several tool events + `Stop`, wait for drainer to flush, verify (a) audit records exist under `/audit/`, (b) extracted records eventually appear under the strategy namespaces, (c) a follow-up SessionStart now injects a profile block. Cleans up at the end (deletes test session's records).

2. **README walkthrough**: linear, copy-pasteable instructions from `uv tool install agent-memory` through provisioning a Memory, installing hooks, opening Claude Code, running a few sessions, and observing that the second session injects memory from the first. Includes troubleshooting notes (auth chain, IAM permissions, common AgentCore region issues) and links to all four ADRs and CONTEXT.md.

This slice catches every cross-layer bug the unit tests miss. The smoke test is *not* in CI — it requires AgentCore credentials. It runs on the developer's laptop on demand and ahead of any release.

## Acceptance criteria

- [ ] Smoke test runs successfully on the developer's personal laptop with real AgentCore credentials.
- [ ] Smoke test exits non-zero on any verification failure (missing audit records, failed retrieval, etc.) with a clear error message identifying which layer failed.
- [ ] README walkthrough completes for a fresh user (verify by following it from a clean shell + clean home directory).
- [ ] First-session memory is observable in a second-session profile injection within 1–2 sessions of normal use.
- [ ] README links to all four ADRs (`docs/adr/0001`–`0004`) and `CONTEXT.md` so a new reader has a path into the design.
- [ ] Smoke test cleans up after itself (deletes the test session's records / drops the test Memory if it created one).

## Blocked by

- `12-cursor-codex-installers.md` — installs the harness used by the walkthrough.
- `13-admin-cli.md` — `provision-memory`, `status`, and `audit` are part of the walkthrough.

## User stories

All — this slice is the final verification that the end-to-end value the PRD promises actually ships.
