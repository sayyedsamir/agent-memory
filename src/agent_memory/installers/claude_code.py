"""Claude Code installer.

Writes:
  - `<root>/.claude/settings.json` — five hook events, each invoking
    `agent-memory hook <event-name>`.
  - `<root>/.mcp.json` — registers `agent-memory` as a stdio MCP server.

Identification of agent-memory entries on disk:
  - hooks: any `{"type": "command", "command": "agent-memory hook ..."}`
    entry inside any matcher block. Matcher arrays that contain *only*
    agent-memory hooks are dropped on uninstall; mixed arrays keep their
    user-owned entries.
  - MCP server: the entry under `mcpServers["agent-memory"]`.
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


# (claude-code event name, agent-memory hook subcommand, matcher).
# Tool events use ".*" so we receive every Bash/Edit/Write/Read/etc. call.
# Non-tool events use "" because Claude Code doesn't apply the matcher there.
HOOK_EVENTS: list[tuple[str, str, str]] = [
    ("SessionStart", "session-start", ""),
    ("UserPromptSubmit", "user-prompt-submit", ""),
    ("PreToolUse", "pre-tool-use", ".*"),
    ("PostToolUse", "post-tool-use", ".*"),
    ("Stop", "stop", ""),
]

HOOK_COMMAND_PREFIX = "agent-memory hook "
MCP_SERVER_NAME = "agent-memory"


class ClaudeCodeInstaller:
    name = "claude-code"

    # --- detection -------------------------------------------------------

    def detect(self, *, command_resolver=shutil.which) -> bool:
        return command_resolver("claude") is not None

    # --- install / uninstall --------------------------------------------

    def install(self, root: Path) -> InstallResult:
        result = InstallResult(harness=self.name)

        settings_path = root / ".claude" / "settings.json"
        existing_settings = load_json_or_empty(settings_path)
        new_settings = _merge_hooks(existing_settings)
        result.actions.append(_write_or_unchanged(settings_path, existing_settings, new_settings))

        mcp_path = root / ".mcp.json"
        existing_mcp = load_json_or_empty(mcp_path)
        new_mcp = _merge_mcp_server(existing_mcp)
        result.actions.append(_write_or_unchanged(mcp_path, existing_mcp, new_mcp))

        return result

    def uninstall(self, root: Path) -> InstallResult:
        result = InstallResult(harness=self.name)

        settings_path = root / ".claude" / "settings.json"
        if settings_path.exists():
            existing = load_json_or_empty(settings_path)
            stripped = _strip_hooks(existing)
            result.actions.append(
                _remove_or_rewrite(settings_path, existing, stripped)
            )
        else:
            result.actions.append(InstallAction(settings_path, "skipped", "not present"))

        mcp_path = root / ".mcp.json"
        if mcp_path.exists():
            existing = load_json_or_empty(mcp_path)
            stripped = _strip_mcp_server(existing)
            result.actions.append(
                _remove_or_rewrite(mcp_path, existing, stripped)
            )
        else:
            result.actions.append(InstallAction(mcp_path, "skipped", "not present"))

        return result

    def generated_settings(self, root: Path) -> dict[str, dict]:
        """Return what install() would write, without touching disk. Used
        for golden-file tests."""
        return {
            ".claude/settings.json": _merge_hooks({}),
            ".mcp.json": _merge_mcp_server({}),
        }


# --- merge / strip helpers (pure functions) ------------------------------


def _merge_hooks(settings: dict) -> dict:
    out = dict(settings)
    hooks = dict(out.get("hooks") or {})
    for event_name, subcmd, matcher in HOOK_EVENTS:
        entries = list(hooks.get(event_name) or [])
        if any(_event_already_has_our_hook(e) for e in entries):
            # Already wired; leave user-owned matcher arrangement alone.
            hooks[event_name] = entries
            continue
        entries.append({
            "matcher": matcher,
            "hooks": [{"type": "command", "command": f"{HOOK_COMMAND_PREFIX}{subcmd}"}],
        })
        hooks[event_name] = entries
    out["hooks"] = hooks
    return out


def _strip_hooks(settings: dict) -> dict:
    out = dict(settings)
    hooks = dict(out.get("hooks") or {})
    if not hooks:
        return out

    for event_name, *_ in HOOK_EVENTS:
        entries = hooks.get(event_name)
        if not isinstance(entries, list):
            continue
        kept_entries = []
        for entry in entries:
            inner = entry.get("hooks") or []
            user_hooks = [h for h in inner if not _is_our_hook(h)]
            if user_hooks:
                kept_entries.append({**entry, "hooks": user_hooks})
        if kept_entries:
            hooks[event_name] = kept_entries
        else:
            hooks.pop(event_name, None)

    if hooks:
        out["hooks"] = hooks
    else:
        out.pop("hooks", None)
    return out


def _merge_mcp_server(mcp: dict) -> dict:
    out = dict(mcp)
    servers = dict(out.get("mcpServers") or {})
    servers[MCP_SERVER_NAME] = {
        "type": "stdio",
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


def _is_our_hook(hook: Any) -> bool:
    return (
        isinstance(hook, dict)
        and hook.get("type") == "command"
        and isinstance(hook.get("command"), str)
        and hook["command"].startswith(HOOK_COMMAND_PREFIX)
    )


def _event_already_has_our_hook(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    inner = entry.get("hooks") or []
    return any(_is_our_hook(h) for h in inner)


# --- write helpers -------------------------------------------------------


def _write_or_unchanged(path: Path, before: dict, after: dict) -> InstallAction:
    if before == after and path.exists():
        return InstallAction(path, "unchanged")
    write_json_pretty(path, after)
    return InstallAction(path, "wrote")


def _remove_or_rewrite(path: Path, before: dict, after: dict) -> InstallAction:
    if before == after:
        return InstallAction(path, "unchanged", "no agent-memory entries to remove")
    if not after:
        path.unlink()
        return InstallAction(path, "removed")
    write_json_pretty(path, after)
    return InstallAction(path, "wrote")
