"""Slice 12 — Cursor installer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_memory.installers.cursor import (
    CURSOR_RULE,
    CURSOR_RULE_PATH,
    HOOK_COMMAND_PREFIX,
    MCP_SERVER_NAME,
    CursorInstaller,
    _is_our_entry,
)


GOLDEN_DIR = Path(__file__).parent / "fixtures" / "installer_golden" / "cursor"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text())


def _read_golden(name: str) -> dict:
    return _read_json(GOLDEN_DIR / name)


# --- detect ---------------------------------------------------------------


def test_detect_true_when_cursor_on_path() -> None:
    installer = CursorInstaller()
    assert installer.detect(command_resolver=lambda c: "/usr/local/bin/cursor" if c == "cursor" else None) is True


def test_detect_false_when_cursor_missing() -> None:
    assert CursorInstaller().detect(command_resolver=lambda _: None) is False


# --- install on empty -----------------------------------------------------


def test_install_into_empty_dir(tmp_path: Path) -> None:
    result = CursorInstaller().install(tmp_path)

    hooks = _read_json(tmp_path / ".cursor" / "hooks.json")
    mcp = _read_json(tmp_path / ".cursor" / "mcp.json")
    assert hooks == _read_golden("clean_install_hooks.json")
    assert mcp == _read_golden("clean_install_mcp.json")
    assert result.changed is True


def test_generated_settings_matches_golden(tmp_path: Path) -> None:
    snap = CursorInstaller().generated_settings(tmp_path)
    assert snap[".cursor/hooks.json"] == _read_golden("clean_install_hooks.json")
    assert snap[".cursor/mcp.json"] == _read_golden("clean_install_mcp.json")


# --- idempotency ----------------------------------------------------------


def test_install_writes_default_version_when_absent(tmp_path: Path) -> None:
    """Cursor refuses hooks.json without a numeric top-level `version`."""
    CursorInstaller().install(tmp_path)
    hooks = _read_json(tmp_path / ".cursor" / "hooks.json")
    assert hooks["version"] == 1


def test_install_preserves_user_set_version(tmp_path: Path) -> None:
    """If a future Cursor version bumps the schema and the user upgrades
    `version` manually, our installer must not clobber their value."""
    hooks_path = tmp_path / ".cursor" / "hooks.json"
    hooks_path.parent.mkdir(parents=True)
    hooks_path.write_text(json.dumps({"version": 2, "hooks": {}}))

    CursorInstaller().install(tmp_path)

    assert _read_json(hooks_path)["version"] == 2


def test_install_overrides_invalid_version_type(tmp_path: Path) -> None:
    """A user with a string `version` (or bool) is malformed-by-Cursor's-rules;
    rewrite to the default rather than propagate the bad value."""
    hooks_path = tmp_path / ".cursor" / "hooks.json"
    hooks_path.parent.mkdir(parents=True)
    hooks_path.write_text(json.dumps({"version": "1", "hooks": {}}))

    CursorInstaller().install(tmp_path)

    assert _read_json(hooks_path)["version"] == 1


def test_install_run_twice_is_idempotent(tmp_path: Path) -> None:
    inst = CursorInstaller()
    inst.install(tmp_path)
    first = (tmp_path / ".cursor" / "hooks.json").read_text()
    second = inst.install(tmp_path)
    assert (tmp_path / ".cursor" / "hooks.json").read_text() == first
    assert second.changed is False


# --- merge with user content ---------------------------------------------


def test_install_preserves_user_hooks_and_servers(tmp_path: Path) -> None:
    hooks_path = tmp_path / ".cursor" / "hooks.json"
    mcp_path = tmp_path / ".cursor" / "mcp.json"
    hooks_path.parent.mkdir(parents=True)
    hooks_path.write_text(json.dumps({
        "hooks": {
            "beforeSubmitPrompt": [{"command": "user-cmd"}],
        },
    }))
    mcp_path.write_text(json.dumps({
        "mcpServers": {"user-srv": {"command": "user-cmd"}},
    }))

    CursorInstaller().install(tmp_path)

    hooks = _read_json(hooks_path)
    mcp = _read_json(mcp_path)
    submit = hooks["hooks"]["beforeSubmitPrompt"]
    assert {e["command"] for e in submit} == {
        "user-cmd",
        f"{HOOK_COMMAND_PREFIX}user-prompt-submit",
    }
    assert "user-srv" in mcp["mcpServers"]
    assert mcp["mcpServers"][MCP_SERVER_NAME]["command"] == "agent-memory"


# --- uninstall ------------------------------------------------------------


def test_uninstall_strips_only_our_entries(tmp_path: Path) -> None:
    hooks_path = tmp_path / ".cursor" / "hooks.json"
    mcp_path = tmp_path / ".cursor" / "mcp.json"
    hooks_path.parent.mkdir(parents=True)
    hooks_path.write_text(json.dumps({
        "hooks": {
            "beforeSubmitPrompt": [{"command": "user-cmd"}],
        },
    }))
    mcp_path.write_text(json.dumps({
        "mcpServers": {"user-srv": {"command": "user-cmd"}},
    }))

    inst = CursorInstaller()
    inst.install(tmp_path)
    inst.uninstall(tmp_path)

    hooks = _read_json(hooks_path)
    mcp = _read_json(mcp_path)
    assert hooks["hooks"]["beforeSubmitPrompt"] == [{"command": "user-cmd"}]
    for evt in ("sessionStart", "preToolUse", "postToolUse", "stop"):
        assert evt not in hooks["hooks"]
    assert "user-srv" in mcp["mcpServers"]
    assert MCP_SERVER_NAME not in mcp["mcpServers"]


def test_uninstall_deletes_files_when_empty_after_strip(tmp_path: Path) -> None:
    inst = CursorInstaller()
    inst.install(tmp_path)
    inst.uninstall(tmp_path)
    assert not (tmp_path / ".cursor" / "hooks.json").exists()
    assert not (tmp_path / ".cursor" / "mcp.json").exists()


def test_uninstall_when_files_missing_is_no_op(tmp_path: Path) -> None:
    result = CursorInstaller().uninstall(tmp_path)
    assert result.changed is False
    assert all(a.action == "skipped" for a in result.actions)


# --- helpers --------------------------------------------------------------


def test_is_our_entry_recognises_command_prefix() -> None:
    assert _is_our_entry({"command": "agent-memory hook session-start"})
    assert not _is_our_entry({"command": "echo hi"})
    assert not _is_our_entry({"not_command": "x"})


# --- rule file (MCP-free tool transport) ----------------------------------


def _rule_path(root: Path) -> Path:
    return root / ".cursor" / "rules" / "agent-memory.mdc"


def _golden_rule() -> str:
    return (GOLDEN_DIR / "clean_install_rule.mdc").read_text()


def test_install_writes_rule_file(tmp_path: Path) -> None:
    CursorInstaller().install(tmp_path)
    golden = _golden_rule()
    assert _rule_path(tmp_path).read_text() == golden
    assert golden == CURSOR_RULE  # the golden tracks the module constant


def test_install_rule_has_always_apply_frontmatter(tmp_path: Path) -> None:
    """The rule must be always-injected so the agent sees the tools every session."""
    CursorInstaller().install(tmp_path)
    assert "alwaysApply: true" in _rule_path(tmp_path).read_text()


def test_generated_settings_includes_rule(tmp_path: Path) -> None:
    snap = CursorInstaller().generated_settings(tmp_path)
    assert snap[CURSOR_RULE_PATH] == _golden_rule()


def test_install_rule_idempotent(tmp_path: Path) -> None:
    inst = CursorInstaller()
    inst.install(tmp_path)
    first = _rule_path(tmp_path).read_text()
    second = inst.install(tmp_path)
    assert _rule_path(tmp_path).read_text() == first
    assert second.changed is False


def test_uninstall_removes_rule_file(tmp_path: Path) -> None:
    inst = CursorInstaller()
    inst.install(tmp_path)
    assert _rule_path(tmp_path).exists()
    inst.uninstall(tmp_path)
    assert not _rule_path(tmp_path).exists()


def test_uninstall_preserves_other_user_rules(tmp_path: Path) -> None:
    inst = CursorInstaller()
    inst.install(tmp_path)
    other = tmp_path / ".cursor" / "rules" / "my-rule.mdc"
    other.write_text("user rule\n")

    inst.uninstall(tmp_path)

    assert not _rule_path(tmp_path).exists()
    assert other.exists() and other.read_text() == "user rule\n"
