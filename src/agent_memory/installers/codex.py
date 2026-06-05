"""Codex installer.

Writes:
  - `<root>/.codex/hooks.json` — five hook events, each invoking
    `agent-memory hook <event-name>`. Same JSON shape as Claude Code's
    settings (Codex's hook spec is JSON-shaped).
  - `~/.codex/config.toml` — ensures `codex_hooks = true` (top-level flag)
    and `[mcp_servers.agent-memory]` (with `command` and `args`) are present.
    Existing user keys and sections are preserved across the round-trip.

The TOML round-trip uses `tomli-w` for serialization. Comments in the
existing config.toml are *not* preserved across edits — this is documented
as an accepted cost of having a managed config file. If the user keeps
heavily-commented TOML, slice 13's admin CLI gives them a `status`
command to confirm the managed entries before a write.
"""

from __future__ import annotations

import shutil
import tomllib
from pathlib import Path
from typing import Any

import tomli_w

from agent_memory.installers.base import (
    InstallAction,
    InstallResult,
    load_json_or_empty,
    write_json_pretty,
)


HOOK_EVENTS: list[tuple[str, str]] = [
    ("session_start", "session-start"),
    ("user_prompt", "user-prompt-submit"),
    ("pre_tool", "pre-tool-use"),
    ("post_tool", "post-tool-use"),
    ("stop", "stop"),
]

HOOK_COMMAND_PREFIX = "agent-memory hook "
MCP_SERVER_NAME = "agent-memory"
MCP_SERVERS_KEY = "mcp_servers"
CODEX_HOOKS_FLAG = "codex_hooks"


def _user_config_path() -> Path:
    return Path.home() / ".codex" / "config.toml"


class CodexInstaller:
    name = "codex"

    def detect(self, *, command_resolver=shutil.which) -> bool:
        return command_resolver("codex") is not None

    def install(self, root: Path) -> InstallResult:
        result = InstallResult(harness=self.name)

        # 1. Project hooks.
        hooks_path = root / ".codex" / "hooks.json"
        existing = load_json_or_empty(hooks_path)
        merged = _merge_hooks(existing)
        result.actions.append(_write_or_unchanged_json(hooks_path, existing, merged))

        # 2. User-level config.toml — codex_hooks flag + MCP server entry.
        config_path = _user_config_path()
        cfg_action = _write_codex_config(config_path, mode="install")
        result.actions.append(cfg_action)

        return result

    def uninstall(self, root: Path) -> InstallResult:
        result = InstallResult(harness=self.name)

        hooks_path = root / ".codex" / "hooks.json"
        if hooks_path.exists():
            existing = load_json_or_empty(hooks_path)
            stripped = _strip_hooks(existing)
            result.actions.append(_remove_or_rewrite_json(hooks_path, existing, stripped))
        else:
            result.actions.append(InstallAction(hooks_path, "skipped", "not present"))

        config_path = _user_config_path()
        result.actions.append(_write_codex_config(config_path, mode="uninstall"))

        return result

    def generated_settings(self, root: Path) -> dict[str, Any]:
        cfg_target = _build_codex_config({})
        return {
            ".codex/hooks.json": _merge_hooks({}),
            "~/.codex/config.toml": cfg_target,
        }


# --- hook merge/strip (mirrors the Claude Code installer) ----------------


def _merge_hooks(settings: dict) -> dict:
    out = dict(settings)
    hooks = dict(out.get("hooks") or {})
    for event_name, subcmd in HOOK_EVENTS:
        entries = list(hooks.get(event_name) or [])
        if any(_is_our_entry(e) for e in entries):
            hooks[event_name] = entries
            continue
        entries.append({"command": f"{HOOK_COMMAND_PREFIX}{subcmd}"})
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
    return out


def _is_our_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("command"), str)
        and entry["command"].startswith(HOOK_COMMAND_PREFIX)
    )


# --- config.toml round-trip ----------------------------------------------


def _build_codex_config(existing: dict) -> dict:
    """Return the desired post-install state of `~/.codex/config.toml`."""
    out = dict(existing)
    out[CODEX_HOOKS_FLAG] = True
    servers = dict(out.get(MCP_SERVERS_KEY) or {})
    servers[MCP_SERVER_NAME] = {
        "command": "agent-memory",
        "args": ["mcp-server"],
    }
    out[MCP_SERVERS_KEY] = servers
    return out


def _strip_codex_config(existing: dict) -> dict:
    """Remove our MCP server entry. Leave `codex_hooks` alone — the user may
    have set it for other reasons, and removing a global flag is intrusive."""
    out = dict(existing)
    servers = dict(out.get(MCP_SERVERS_KEY) or {})
    servers.pop(MCP_SERVER_NAME, None)
    if servers:
        out[MCP_SERVERS_KEY] = servers
    else:
        out.pop(MCP_SERVERS_KEY, None)
    return out


def _write_codex_config(path: Path, *, mode: str) -> InstallAction:
    existing: dict = {}
    if path.exists():
        try:
            existing = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError:
            return InstallAction(
                path,
                "skipped",
                "config.toml is unparseable; not modifying",
            )

    if mode == "install":
        target = _build_codex_config(existing)
    elif mode == "uninstall":
        target = _strip_codex_config(existing)
    else:
        raise ValueError(f"unknown mode: {mode}")

    if target == existing:
        if not existing and mode == "uninstall":
            return InstallAction(path, "skipped", "not present")
        return InstallAction(path, "unchanged")

    if not target and mode == "uninstall" and not path.exists():
        return InstallAction(path, "skipped", "not present")

    if not target:
        # Uninstall left nothing — leave file alone if user had nothing else;
        # we don't want to nuke a user-owned empty config.
        if path.exists() and not existing:
            path.unlink()
            return InstallAction(path, "removed")
        return InstallAction(path, "unchanged")

    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = tomli_w.dumps(target)
    path.write_text(rendered)
    return InstallAction(path, "wrote")


# --- JSON write helpers --------------------------------------------------


def _write_or_unchanged_json(path: Path, before: dict, after: dict) -> InstallAction:
    if before == after and path.exists():
        return InstallAction(path, "unchanged")
    write_json_pretty(path, after)
    return InstallAction(path, "wrote")


def _remove_or_rewrite_json(path: Path, before: dict, after: dict) -> InstallAction:
    if before == after:
        return InstallAction(path, "unchanged", "no agent-memory entries to remove")
    if not after:
        path.unlink()
        return InstallAction(path, "removed")
    write_json_pretty(path, after)
    return InstallAction(path, "wrote")
