# Cursor + Codex installers

## Source PRD

`docs/prd/agent-memory-v1.md`

## Type

AFK

## What to build

Apply the installer pattern from slice 11 to two more harnesses.

- **Cursor** (`installers/cursor.py`): writes `.cursor/hooks.json` (preferred). If only the legacy `.cursor/settings.json` shape is supported by the local Cursor version, fall back to that. Registers the MCP server via Cursor's MCP config.
- **Codex** (`installers/codex.py`): writes `.codex/hooks.json` and ensures `~/.codex/config.toml` contains `codex_hooks = true`. Registers the MCP server.

Both follow the framework from slice 11: idempotent, merges with existing user content, golden-file tested, removable via `uninstall`.

Hook stdin shape may differ between harnesses — the per-hook handlers from slice 02 must accept all three. Add Cursor and Codex stdin fixtures to the test suite and verify the existing handlers parse them correctly (or extend them).

## Acceptance criteria

- [ ] `agent-memory install` on a machine with all three harnesses configures all three correctly.
- [ ] Generated configs match committed golden fixtures for each harness.
- [ ] `~/.codex/config.toml` is patched to contain `codex_hooks = true` only when not already set; existing TOML content is preserved.
- [ ] All five hook subcommands accept Cursor and Codex stdin payloads from committed fixtures and produce successful events.
- [ ] `agent-memory uninstall` reverses all three harnesses cleanly.
- [ ] On a machine with only Codex, only the Codex installer runs; Cursor and Claude Code are skipped without error.

## Blocked by

- `11-claude-code-installer.md` — uses the framework that slice establishes.

## User stories

3, 12.
