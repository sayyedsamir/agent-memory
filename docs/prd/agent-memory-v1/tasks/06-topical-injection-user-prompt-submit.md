# Topical retrieval + injection at UserPromptSubmit (with pre-inject redaction)

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

The per-turn read path. At `UserPromptSubmit`, the hook semantic-searches the actor + project's `SEMANTIC` namespace using the current prompt as the query (top-k=3, ~1200 token budget). Results pass through the redaction pipeline a second time (defense-in-depth — a memory that slipped through pre-write redaction is not re-leaked at injection). Dedup against the SessionStart profile block: if a memory was already injected at session start (memory_id known via session state file), skip it here. Format as `<remembered source="topical">…</remembered>` and emit to stdout for the harness to prepend to the user message.

Empty results → no block emitted. Retrieval failure → fail-soft as in slice 05.

## Acceptance criteria

- [ ] At `UserPromptSubmit`, the adapter retrieves top-3 semantic matches for the prompt and emits a `<remembered source="topical">…</remembered>` block to stdout.
- [ ] Memories already shown in the SessionStart profile (by `memory_id`) do not appear in the topical block. Test: pre-seed one memory, set it in session state, run UserPromptSubmit with a query that matches — block does not include it.
- [ ] Retrieved content passes through the redaction pipeline before emission. Test: a memory containing a fake AWS key is emitted with the key redacted.
- [ ] Token budget enforced; lowest-score memories dropped when over budget.
- [ ] Empty results path emits no block.
- [ ] Failure path emits no block, logs a warning, exits 0.
- [ ] Unit tests cover dedup, budget, redaction-on-retrieval, empty, and failure paths.

## Blocked by

- `05-profile-injection-session-start.md` — uses the same retrieval/formatting infrastructure and dedups against profile injection.
- `04-pre-write-redaction.md` — needs the redaction pipeline to apply on retrieved content.

## User stories

1, 2, 8.
