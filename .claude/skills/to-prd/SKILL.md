---
name: to-prd
description: Turn the current conversation into a PRD as a local Markdown file under docs/prd/. Use when you want a written PRD from chat context.
---

Synthesize the current conversation and codebase understanding into a **PRD Markdown file**. Do **not** interview the user—use what you already know from the thread; ask only short clarifications if something blocks writing.

## Defaults

- **Output directory:** `docs/prd/` at the repo root (create on first use).
- **Filename:** `docs/prd/<slug>.md` where `<slug>` is kebab-case from the feature name (e.g. `visit-summary-card.md`). Confirm the slug with the user if ambiguous.

Use **CONTEXT.md** / **docs/adr/** vocabulary when present. Respect ADRs for the area you touch.

## Process

1. Explore the repo if you have not already—enough to name real modules and boundaries.

2. Sketch major modules to build or modify. Prefer **deep modules** (simple surface, testable, stable API). Confirm with the user that module boundaries feel right and which areas should get automated tests called out in the PRD.

3. Write the PRD using the template below. Save to **`docs/prd/<slug>.md`**.

## PRD template

```markdown
# <Title>

## Problem Statement

The problem from the user's perspective.

## Solution

The solution from the user's perspective.

## User Stories

Numbered list. Each:

1. As a \<role\>, I want \<capability\>, so that \<benefit\>.

Be thorough across the feature.

## Implementation Decisions

- Modules to build or modify (names, responsibilities—not exhaustive file paths)
- Interfaces or contracts that change
- Architecture, schema, API behavior

Do **not** paste long file paths or raw code that will rot.

**Exception:** short fragments from a prototype that encode a decision (state machine shape, type sketch)—trim to the decision only.

## Testing Decisions

- What "good" tests look like for this work (behavior vs implementation)
- Which modules or layers to test
- Similar tests elsewhere to mirror

## Out of Scope

## Further Notes
```

After saving, tell the user the **exact path** and offer **prd-to-tasks** if they want the PRD split into local task files.
