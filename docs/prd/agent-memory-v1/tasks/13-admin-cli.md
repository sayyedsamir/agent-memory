# Admin CLI

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

HITL — `provision-memory` creates real AWS resources and is gated behind `--yes`. The other four commands are AFK.

## What to build

Five admin entry points under `agent-memory <cmd>`:

- **`status`** — reports spool size (bytes + entries), pending count, dead-letter count, drainer last-success / last-failure timestamps, and an AgentCore reachability check (`sts:GetCallerIdentity` + a no-op `ListMemoryRecords` against a small known namespace). Exits 0 if healthy, non-zero if degraded.
- **`drain`** — blocks until the spool is fully shipped or the drainer reports an error. Useful for ops workflows ("flush before shutdown").
- **`audit --actor X --project Y --since <duration> [--json]`** — `ListMemoryRecords` with the `/audit/{actor}/{project}/` prefix, filtered by timestamp, formatted human-readable by default or JSON for piping. Paginates automatically.
- **`redaction-test`** — reads stdin, runs scrubbers in dry-run, prints the redacted output and a summary of matches per scrubber. Exits non-zero if any scrubber raised (for CI use).
- **`provision-memory [--name X] [--yes]`** — creates an AgentCore Memory resource with the recommended strategy trio (`SEMANTIC` + `USER_PREFERENCE` + `SUMMARY`), namespace templates documented in CONTEXT.md. Prints the resulting ARN. Refuses to run without `--yes` (real AWS resource creation).

## Acceptance criteria

- [ ] Each command runs successfully against a real AgentCore Memory and a populated spool.
- [ ] `status` accurately reports spool counts after a known set of writes; the AgentCore reachability check correctly fails when credentials are wrong (verified via wrong-profile env).
- [ ] `drain` blocks until pending == 0; with network disabled, surfaces a clear timeout error.
- [ ] `audit --actor alice --project acme/repo --since 1h --json` returns valid JSON; without `--json`, prints a readable table.
- [ ] `redaction-test` exits 0 on a clean input, non-zero on forced scrubber error, and prints per-scrubber match counts.
- [ ] `provision-memory` without `--yes` prints what it would do and exits non-zero. With `--yes`, creates the Memory and prints the ARN; the resulting Memory has the three strategies configured.
- [ ] Each command has at least one unit test (mocked spool + mocked AgentCore) and one integration smoke test.

## Blocked by

- `04-pre-write-redaction.md` — `redaction-test` exercises that pipeline.
- `08-audit-stream-split.md` — `audit` queries the `/audit/` namespace.
- `09-spool-and-drainer.md` — `status` and `drain` operate on the spool.

## User stories

14, 15.
