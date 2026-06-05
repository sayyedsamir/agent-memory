# Installer framework + Claude Code installer

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

The first piece of the harness-onboarding story. Two parts:

1. **Installer framework** (`installers/base.py`): an interface with `detect()` (does this harness's config dir exist?), `install()` (write hook + MCP server config), `uninstall()` (remove only adapter-owned entries), and `generated_config()` (return the JSON the installer would write — used for golden-file tests).

2. **Claude Code installer** (`installers/claude_code.py`): writes the hooks block to `.claude/settings.json` (in the repo root if invoked there, else `~/.claude/settings.json`) and registers the `agent-memory mcp-server` MCP server. Each of the five hooks is wired to `agent-memory hook <name>`. Idempotent: running install twice produces no diff.

3. **CLI wiring**: `agent-memory install` auto-detects which harnesses are installed and runs each detected installer. `agent-memory uninstall` reverses for all harnesses.

This slice establishes the pattern for slice 12 (Cursor + Codex).

## Acceptance criteria

- [ ] `agent-memory install` on a machine with Claude Code wires all five hooks into `.claude/settings.json` and registers the MCP server.
- [ ] Generated `.claude/settings.json` matches a committed golden fixture exactly.
- [ ] `agent-memory install` run twice produces zero diff in `.claude/settings.json`.
- [ ] Pre-existing user-owned hooks or settings in `.claude/settings.json` are preserved (the installer merges, doesn't overwrite).
- [ ] `agent-memory uninstall` removes only the agent-memory-owned entries; other entries remain.
- [ ] On a machine with Claude Code missing, `install` skips the Claude Code installer with a logged note (does not fail).
- [ ] Unit tests cover detect (present/absent), install (golden-file match), idempotency, merge-with-existing-content, and uninstall.

## Blocked by

- `02-five-hook-handlers.md` — installer wires up the hook subcommands; they have to exist.
- `10-mcp-server-five-tools.md` — installer registers the MCP server; it has to exist.

## User stories

12.
