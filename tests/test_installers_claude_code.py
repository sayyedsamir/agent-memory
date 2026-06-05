"""Slice 11 — Claude Code installer."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_memory.installers.claude_code import (
    HOOK_COMMAND_PREFIX,
    MCP_SERVER_NAME,
    ClaudeCodeInstaller,
    _is_our_hook,
)


GOLDEN_DIR = Path(__file__).parent / "fixtures" / "installer_golden" / "claude_code"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text())


def _read_golden(name: str) -> dict:
    return _read_json(GOLDEN_DIR / name)


# --- detect() -------------------------------------------------------------


def test_detect_true_when_claude_on_path() -> None:
    installer = ClaudeCodeInstaller()

    def fake_which(cmd: str) -> str | None:
        return "/usr/local/bin/claude" if cmd == "claude" else None

    assert installer.detect(command_resolver=fake_which) is True


def test_detect_false_when_claude_missing() -> None:
    installer = ClaudeCodeInstaller()
    assert installer.detect(command_resolver=lambda _: None) is False


# --- install on empty repo --------------------------------------------------


def test_install_into_empty_dir_writes_both_files(tmp_path: Path) -> None:
    installer = ClaudeCodeInstaller()
    result = installer.install(tmp_path)

    settings = _read_json(tmp_path / ".claude" / "settings.json")
    mcp = _read_json(tmp_path / ".mcp.json")
    assert settings == _read_golden("clean_install_settings.json")
    assert mcp == _read_golden("clean_install_mcp.json")
    assert result.changed is True
    assert {a.action for a in result.actions} == {"wrote"}


def test_generated_settings_matches_clean_install(tmp_path: Path) -> None:
    """generated_settings is the in-memory equivalent of install — golden test."""
    installer = ClaudeCodeInstaller()
    snap = installer.generated_settings(tmp_path)
    assert snap[".claude/settings.json"] == _read_golden("clean_install_settings.json")
    assert snap[".mcp.json"] == _read_golden("clean_install_mcp.json")


# --- idempotency ---------------------------------------------------------


def test_install_run_twice_produces_no_diff(tmp_path: Path) -> None:
    installer = ClaudeCodeInstaller()
    installer.install(tmp_path)
    settings_first = (tmp_path / ".claude" / "settings.json").read_text()
    mcp_first = (tmp_path / ".mcp.json").read_text()

    second = installer.install(tmp_path)

    assert (tmp_path / ".claude" / "settings.json").read_text() == settings_first
    assert (tmp_path / ".mcp.json").read_text() == mcp_first
    assert second.changed is False
    assert all(a.action == "unchanged" for a in second.actions)


# --- merge with existing user content ------------------------------------


def test_install_preserves_user_hooks_and_servers(tmp_path: Path) -> None:
    """A repo with pre-existing user hooks and MCP servers gets agent-memory
    entries appended, not overwritten."""
    settings_path = tmp_path / ".claude" / "settings.json"
    mcp_path = tmp_path / ".mcp.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [
                        {"type": "command", "command": "echo user-bash-hook"},
                    ],
                },
            ],
        },
        "model": "claude-opus-4-7",
    }))
    mcp_path.write_text(json.dumps({
        "mcpServers": {
            "user-server": {"type": "stdio", "command": "user-cmd", "args": []},
        },
    }))

    ClaudeCodeInstaller().install(tmp_path)

    settings = _read_json(settings_path)
    mcp = _read_json(mcp_path)

    # User hook + agent-memory hook coexist under PreToolUse.
    pre = settings["hooks"]["PreToolUse"]
    assert len(pre) == 2
    user_entry = next(e for e in pre if e["matcher"] == "Bash")
    our_entry = next(e for e in pre if e["hooks"][0]["command"].startswith(HOOK_COMMAND_PREFIX))
    assert user_entry["hooks"][0]["command"] == "echo user-bash-hook"
    assert our_entry["matcher"] == ".*"

    # Top-level keys we don't manage are untouched.
    assert settings["model"] == "claude-opus-4-7"

    # Both MCP servers present.
    assert "user-server" in mcp["mcpServers"]
    assert mcp["mcpServers"][MCP_SERVER_NAME]["command"] == "agent-memory"


def test_install_does_not_duplicate_when_already_wired(tmp_path: Path) -> None:
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": "agent-memory hook session-start"},
                    ],
                },
            ],
        },
    }))

    ClaudeCodeInstaller().install(tmp_path)

    sessions = _read_json(settings_path)["hooks"]["SessionStart"]
    our_entries = [
        e for e in sessions
        if any(_is_our_hook(h) for h in e.get("hooks", []))
    ]
    assert len(our_entries) == 1


# --- uninstall -----------------------------------------------------------


def test_uninstall_removes_only_our_entries(tmp_path: Path) -> None:
    """Repo with both user hooks/servers and ours; uninstall leaves user ones."""
    installer = ClaudeCodeInstaller()
    settings_path = tmp_path / ".claude" / "settings.json"
    mcp_path = tmp_path / ".mcp.json"

    # Pre-existing user content.
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo u"}]},
            ],
        },
    }))
    mcp_path.write_text(json.dumps({
        "mcpServers": {"user-server": {"command": "user-cmd"}},
    }))

    # Install adds ours on top, then uninstall strips ours.
    installer.install(tmp_path)
    installer.uninstall(tmp_path)

    settings = _read_json(settings_path)
    mcp = _read_json(mcp_path)

    # User hook survives; agent-memory PreToolUse entry is gone.
    pre = settings["hooks"]["PreToolUse"]
    assert len(pre) == 1
    assert pre[0]["hooks"][0]["command"] == "echo u"

    # Other event arrays we added are now empty → key removed entirely.
    for evt in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"):
        assert evt not in settings["hooks"]

    # User MCP server intact, ours removed.
    assert "user-server" in mcp["mcpServers"]
    assert MCP_SERVER_NAME not in mcp["mcpServers"]


def test_uninstall_deletes_files_when_empty_after_strip(tmp_path: Path) -> None:
    """If after stripping there's nothing left in the file, delete it
    entirely — leave the directory clean."""
    installer = ClaudeCodeInstaller()
    installer.install(tmp_path)

    installer.uninstall(tmp_path)

    assert not (tmp_path / ".claude" / "settings.json").exists()
    assert not (tmp_path / ".mcp.json").exists()


def test_uninstall_when_files_dont_exist_is_no_op(tmp_path: Path) -> None:
    installer = ClaudeCodeInstaller()
    result = installer.uninstall(tmp_path)
    assert result.changed is False
    assert all(a.action == "skipped" for a in result.actions)


def test_uninstall_when_files_have_no_agent_memory_entries_is_unchanged(
    tmp_path: Path,
) -> None:
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    user_settings = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo u"}]}]}}
    settings_path.write_text(json.dumps(user_settings, indent=2))

    result = ClaudeCodeInstaller().uninstall(tmp_path)

    # File untouched.
    assert _read_json(settings_path) == user_settings
    settings_action = next(a for a in result.actions if "settings.json" in str(a.path))
    assert settings_action.action == "unchanged"


# --- helpers -------------------------------------------------------------


def test_is_our_hook_recognises_command_prefix() -> None:
    assert _is_our_hook({"type": "command", "command": "agent-memory hook session-start"})
    assert _is_our_hook({"type": "command", "command": "agent-memory hook stop"})
    assert not _is_our_hook({"type": "command", "command": "echo hi"})
    assert not _is_our_hook({"type": "command", "command": "agent-memory mcp-server"})
    assert not _is_our_hook("just a string")
