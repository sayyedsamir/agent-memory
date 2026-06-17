"""Cursor installer.

Writes:
  - `<root>/.cursor/hooks.json` — five hook events, each invoking
    `agent-memory hook <event-name>`.
  - `<root>/.cursor/mcp.json` — registers `agent-memory` as a stdio MCP server.
  - `<root>/.cursor/rules/agent-memory.mdc` — an always-applied rule teaching the
    agent the five memory tools as `agent-memory` CLI commands. This is the
    fallback transport for orgs that disable MCP in Cursor (the rule tells the
    agent to prefer native MCP tools when present, else use the CLI). Unlike
    hooks.json/mcp.json — which deep-merge and preserve user-owned entries — this
    rule is a *wholly-owned managed artifact*: `install` rewrites it to canonical
    content and `uninstall` deletes it, so a manual edit to it is not preserved.

Hook event names verified against Cursor's published spec (the IDE rejects
unknown types at config-load time with an error listing the valid set).
Mapping:
  - sessionStart        ↔ session_start
  - beforeSubmitPrompt  ↔ user_prompt (fires before the prompt is sent to model)
  - preToolUse          ↔ pre_tool   (covers all tool types, not just shell)
  - postToolUse         ↔ post_tool
  - stop                ↔ stop

If Cursor's spec drifts in a future release, the installer's idempotency rule
still holds: it identifies our entries by command prefix, not event-name
structure, so manual edits to `.cursor/hooks.json` survive subsequent
`install` runs.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from agent_memory.installers.base import (
    InstallAction,
    InstallResult,
    load_json_or_empty,
    write_json_pretty,
)


# (cursor event name, agent-memory hook subcommand).
HOOK_EVENTS: list[tuple[str, str]] = [
    ("sessionStart", "session-start"),
    ("beforeSubmitPrompt", "user-prompt-submit"),
    ("preToolUse", "pre-tool-use"),
    ("postToolUse", "post-tool-use"),
    ("stop", "stop"),
]

HOOK_COMMAND_PREFIX = "agent-memory hook "
MCP_SERVER_NAME = "agent-memory"

# Cursor requires a top-level numeric `version` field on hooks.json.
# Bump if Cursor's schema versions change in a way that's incompatible.
HOOKS_SCHEMA_VERSION = 1

# Wholly-owned always-applied rule (see module docstring). The body documents
# the five memory tools as CLI commands and tells the agent to prefer native
# MCP tools when available, falling back to the CLI when MCP is disabled.
CURSOR_RULE_PATH = ".cursor/rules/agent-memory.mdc"
CURSOR_RULE = """---
description: Long-term memory tools (agent-memory)
alwaysApply: true
---

# Memory tools

This project has a persistent memory store. Recording past sessions and
injecting relevant context happen automatically via hooks — you do not call
those. The tools below are for *deliberate* recall and curation.

**Transport:** If native `agent-memory` MCP tools are available, prefer them.
Otherwise run the `agent-memory` CLI from the shell (it is on PATH wherever the
hooks run). Each command prints one JSON line to stdout.

**At the start of every task, proactively pull memory:**
- `agent-memory profile-summary` — the user's stable preferences/conventions.
- `agent-memory search-memory "<topic>" [--top-k=5]` — prior context on what
  you're about to work on. Search before assuming; the user expects you to
  remember earlier decisions.

**Curate when it matters:**
- `agent-memory pin-memory "<durable fact>" [--scope=actor|project] [--tag=T]`
  when the user states a lasting preference or project convention
  (`--scope=project` for this codebase, `actor` for cross-project).
- `agent-memory update-memory <id> [--content=...] [--tag=T]` to correct a stale
  memory (prefer this over deleting).
- `agent-memory delete-memory <id>` only to remove something clearly wrong.

Secrets are redacted automatically before storage; never paste credentials.
"""


class CursorInstaller:
    name = "cursor"

    def detect(self, *, command_resolver=shutil.which) -> bool:
        return command_resolver("cursor") is not None

    def install(self, root: Path) -> InstallResult:
        result = InstallResult(harness=self.name)

        hooks_path = root / ".cursor" / "hooks.json"
        existing_hooks = load_json_or_empty(hooks_path)
        new_hooks = _merge_hooks(existing_hooks)
        result.actions.append(_write_or_unchanged(hooks_path, existing_hooks, new_hooks))

        mcp_path = root / ".cursor" / "mcp.json"
        existing_mcp = load_json_or_empty(mcp_path)
        new_mcp = _merge_mcp_server(existing_mcp)
        result.actions.append(_write_or_unchanged(mcp_path, existing_mcp, new_mcp))

        rule_path = root / CURSOR_RULE_PATH
        result.actions.append(_write_text_or_unchanged(rule_path, CURSOR_RULE))

        return result

    def uninstall(self, root: Path) -> InstallResult:
        result = InstallResult(harness=self.name)

        hooks_path = root / ".cursor" / "hooks.json"
        if hooks_path.exists():
            existing = load_json_or_empty(hooks_path)
            stripped = _strip_hooks(existing)
            result.actions.append(_remove_or_rewrite(hooks_path, existing, stripped))
        else:
            result.actions.append(InstallAction(hooks_path, "skipped", "not present"))

        mcp_path = root / ".cursor" / "mcp.json"
        if mcp_path.exists():
            existing = load_json_or_empty(mcp_path)
            stripped = _strip_mcp_server(existing)
            result.actions.append(_remove_or_rewrite(mcp_path, existing, stripped))
        else:
            result.actions.append(InstallAction(mcp_path, "skipped", "not present"))

        # The rule file is wholly ours — remove only this file, never the
        # `.cursor/rules/` dir (the user may keep other rules there).
        result.actions.append(_remove_text_if_present(root / CURSOR_RULE_PATH))

        return result

    def generated_settings(self, root: Path) -> dict[str, Any]:
        return {
            ".cursor/hooks.json": _merge_hooks({}),
            ".cursor/mcp.json": _merge_mcp_server({}),
            CURSOR_RULE_PATH: CURSOR_RULE,
        }


# --- merge / strip (pure functions) --------------------------------------


def _merge_hooks(settings: dict) -> dict:
    out = dict(settings)
    # Cursor refuses to load hooks.json without a numeric top-level `version`.
    # Preserve a user-set value (e.g. they upgraded the schema manually);
    # otherwise stamp our default.
    if not isinstance(out.get("version"), (int, float)) or isinstance(out.get("version"), bool):
        out["version"] = HOOKS_SCHEMA_VERSION
    hooks = dict(out.get("hooks") or {})
    for event_name, subcmd in HOOK_EVENTS:
        entries = list(hooks.get(event_name) or [])
        if any(_is_our_entry(e) for e in entries):
            hooks[event_name] = entries
            continue
        entries.append({
            "command": f"{HOOK_COMMAND_PREFIX}{subcmd}",
        })
        hooks[event_name] = entries
    out["hooks"] = hooks
    return out


def _strip_hooks(settings: dict) -> dict:
    out = dict(settings)
    hooks = dict(out.get("hooks") or {})
    if not hooks:
        return out

    for event_name, _ in HOOK_EVENTS:
        entries = hooks.get(event_name)
        if not isinstance(entries, list):
            continue
        kept = [e for e in entries if not _is_our_entry(e)]
        if kept:
            hooks[event_name] = kept
        else:
            hooks.pop(event_name, None)

    if hooks:
        out["hooks"] = hooks
    else:
        out.pop("hooks", None)

    # If the only thing left is our default `version` stamp (nothing else
    # the user owns), drop it so `_remove_or_rewrite` can delete the file.
    # Preserve any non-default version — the user upgraded it deliberately.
    remaining = {k: v for k, v in out.items() if k != "version"}
    if not remaining and out.get("version") == HOOKS_SCHEMA_VERSION:
        out.pop("version", None)

    return out


def _merge_mcp_server(mcp: dict) -> dict:
    out = dict(mcp)
    servers = dict(out.get("mcpServers") or {})
    servers[MCP_SERVER_NAME] = {
        "command": "agent-memory",
        "args": ["mcp-server"],
    }
    out["mcpServers"] = servers
    return out


def _strip_mcp_server(mcp: dict) -> dict:
    out = dict(mcp)
    servers = dict(out.get("mcpServers") or {})
    servers.pop(MCP_SERVER_NAME, None)
    if servers:
        out["mcpServers"] = servers
    else:
        out.pop("mcpServers", None)
    return out


def _is_our_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("command"), str)
        and entry["command"].startswith(HOOK_COMMAND_PREFIX)
    )


# --- write helpers -------------------------------------------------------


def _write_or_unchanged(path: Path, before: dict, after: dict) -> InstallAction:
    if before == after and path.exists():
        return InstallAction(path, "unchanged")
    write_json_pretty(path, after)
    return InstallAction(path, "wrote")


def _write_text_or_unchanged(path: Path, content: str) -> InstallAction:
    """Write a wholly-owned text file (the rule). String equality, not dict
    equality — the JSON helpers don't apply."""
    if path.exists() and path.read_text() == content:
        return InstallAction(path, "unchanged")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return InstallAction(path, "wrote")


def _remove_text_if_present(path: Path) -> InstallAction:
    if not path.exists():
        return InstallAction(path, "skipped", "not present")
    path.unlink()
    return InstallAction(path, "removed")


def _remove_or_rewrite(path: Path, before: dict, after: dict) -> InstallAction:
    if before == after:
        return InstallAction(path, "unchanged", "no agent-memory entries to remove")
    if not after:
        path.unlink()
        return InstallAction(path, "removed")
    write_json_pretty(path, after)
    return InstallAction(path, "wrote")
