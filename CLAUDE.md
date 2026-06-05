# CLAUDE.md

This file provides guidance to Claude Code when working in this repository.

## Engineering discipline

Always apply the rules in `.claude/rules/engineering-discipline.mdc`:
- Think before coding — state assumptions, surface tradeoffs, ask when unclear.
- Simplicity first — minimum code that solves the problem, nothing speculative.
- Surgical changes — touch only what the task requires, match existing style.
- Goal-driven execution — define success criteria, loop until verified.

## Skills

Project skills live in `.claude/skills/<name>/SKILL.md`. Load the full `SKILL.md` rather than working from summaries.

- **grill-with-docs** (`.claude/skills/grill-with-docs/SKILL.md`) — stress-test a plan against the domain model, sharpen terminology, update CONTEXT.md and ADRs inline. Trigger: `/grill-with-docs`
  When the user types `/grill-with-docs` or says "grill me", invoke the Skill tool with `skill: "grill-with-docs"` before doing anything else.

- **to-prd** (`.claude/skills/to-prd/SKILL.md`) — synthesize the current conversation into a PRD Markdown file under `docs/prd/`. Trigger: `/to-prd`
  When the user types `/to-prd`, invoke the Skill tool with `skill: "to-prd"` before doing anything else.

- **prd-to-tasks** (`.claude/skills/prd-to-tasks/SKILL.md`) — break a PRD into vertical-slice task files under `docs/prd/<slug>/tasks/`. Trigger: `/prd-to-tasks`
  When the user types `/prd-to-tasks`, invoke the Skill tool with `skill: "prd-to-tasks"` before doing anything else.
