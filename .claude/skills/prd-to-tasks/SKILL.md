---
name: prd-to-tasks
description: Break a PRD, spec, or plan into vertical-slice task files as local Markdown under docs/prd/ (not GitHub issues). Use when you want tracer-bullet tasks for local development.
---

Break work into **vertical slices** (tracer bullets): each slice is end-to-end through the stack that applies—not "all UI then all API."

## Defaults

- **Input:** Path to a PRD/spec Markdown file (e.g. `docs/prd/visit-summary-card.md`), or work from the PRD already in the conversation.
- **Output directory:** `docs/prd/<prd-stem>/tasks/` where `<prd-stem>` is the PRD filename **without** `.md` (e.g. PRD `docs/prd/visit-summary-card.md` → tasks under `docs/prd/visit-summary-card/tasks/`).
- **Task files:** `01-<kebab-title>.md`, `02-...md`, numbered in dependency order.

Create directories lazily. Use domain language from **CONTEXT.md** when it exists.

## Process

### 1. Gather context

If the user gives a file path, read that PRD/spec in full. If they reference "the PRD we wrote," use the most recent PRD path from the conversation.

### 2. Explore the codebase (optional)

Only if needed for realistic slice titles and acceptance criteria.

### 3. Draft vertical slices

Each slice:

- Delivers one **narrow, complete** path (demoable or verifiable alone when possible)
- Prefers **many thin slices** over few thick ones
- Labels each slice **HITL** (needs human—design sign-off, product call, ambiguous architecture) or **AFK** (implementable without blocking human steps). Prefer AFK where possible.

### 4. Quiz the user

Present a numbered list. For each slice show:

- **Title**
- **Type:** HITL / AFK
- **Blocked by:** slice numbers or "none"
- **User stories covered** (if the PRD listed them)

Ask: granularity OK? Dependencies correct? Merge/split? HITL/AFK labels right?

Iterate until approved.

### 5. Write local task files

For each approved slice, write one Markdown file using the template below. Use filenames `01-...md`, `02-...md` in **dependency order** (blockers first). In **Blocked by**, reference sibling files by title or number (e.g. "Blocked by: 01-wiring-api").

Do **not** create GitHub issues.

## Task file template

```markdown
# <Short title>

## Source PRD

Link or path: `<path-to-prd.md>`

## Type

HITL | AFK

## What to build

End-to-end behavior of this slice—integration story, not layer-by-layer file list.

Avoid stale file paths. Exception: short prototype snippet that locks a decision (trimmed).

## Acceptance criteria

- [ ] …
- [ ] …

## Blocked by

- None — can start immediately  
  **or**
- `02-other-slice.md` / slice title (describe dependency)

## User stories

Numbers or bullets from the PRD this slice satisfies (if applicable).
```

After writing, list the created paths and suggest implementation order.
