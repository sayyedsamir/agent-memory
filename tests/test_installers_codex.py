"""Slice 12 — Codex installer (JSON hooks + TOML config round-trip)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from agent_memory.installers.codex import (
    CODEX_HOOKS_FLAG,
    HOOK_COMMAND_PREFIX,
    MCP_SERVER_NAME,
    MCP_SERVERS_KEY,
    CodexInstaller,
    _build_codex_config,
    _strip_codex_config,
    _is_our_entry,
)


GOLDEN_DIR = Path(__file__).parent / "fixtures" / "installer_golden" / "codex"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text())


def _read_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text())


# --- detect ---------------------------------------------------------------


def test_detect_true_when_codex_on_path() -> None:
    inst = CodexInstaller()
    assert inst.detect(command_resolver=lambda c: "/usr/local/bin/codex" if c == "codex" else None) is True


def test_detect_false_when_codex_missing() -> None:
    assert CodexInstaller().detect(command_resolver=lambda _: None) is False


# --- install on empty -----------------------------------------------------


def test_install_writes_project_hooks_and_user_config(tmp_path: Path) -> None:
    """`Path.home()` is redirected to tmp by the autouse `_isolate_home`
    fixture, so the user config lands under the test's temp dir."""
    inst = CodexInstaller()
    result = inst.install(tmp_path)

    hooks = _read_json(tmp_path / ".codex" / "hooks.json")
    assert hooks == _read_json(GOLDEN_DIR / "clean_install_hooks.json")

    config_path = Path.home() / ".codex" / "config.toml"
    parsed = _read_toml(config_path)
    assert parsed[CODEX_HOOKS_FLAG] is True
    assert MCP_SERVER_NAME in parsed[MCP_SERVERS_KEY]
    assert parsed[MCP_SERVERS_KEY][MCP_SERVER_NAME] == {
        "command": "agent-memory",
        "args": ["mcp-server"],
    }
    assert result.changed is True


# --- idempotency ----------------------------------------------------------


def test_install_run_twice_is_idempotent(tmp_path: Path) -> None:
    inst = CodexInstaller()
    inst.install(tmp_path)
    hooks_first = (tmp_path / ".codex" / "hooks.json").read_text()
    cfg_first = (Path.home() / ".codex" / "config.toml").read_text()

    second = inst.install(tmp_path)

    assert (tmp_path / ".codex" / "hooks.json").read_text() == hooks_first
    assert (Path.home() / ".codex" / "config.toml").read_text() == cfg_first
    assert second.changed is False


# --- merge with user content ---------------------------------------------


def test_install_preserves_user_keys_and_sections_in_config_toml(
    tmp_path: Path,
) -> None:
    """User-owned `[some_section]` and other top-level keys survive the
    round-trip even though comments are not preserved."""
    config_path = Path.home() / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        'model = "gpt-5"\n'
        '\n'
        '[mcp_servers.user_server]\n'
        'command = "user-cmd"\n'
        'args = ["--flag"]\n'
    )

    CodexInstaller().install(tmp_path)
    parsed = _read_toml(config_path)

    assert parsed["model"] == "gpt-5"
    assert "user_server" in parsed[MCP_SERVERS_KEY]
    assert parsed[MCP_SERVERS_KEY]["user_server"]["command"] == "user-cmd"
    assert parsed[MCP_SERVERS_KEY][MCP_SERVER_NAME]["command"] == "agent-memory"
    assert parsed[CODEX_HOOKS_FLAG] is True


def test_install_does_not_duplicate_when_already_wired(tmp_path: Path) -> None:
    """If `[mcp_servers.agent-memory]` already exists, install is a no-op
    on the config.toml beyond confirming the desired shape."""
    config_path = Path.home() / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        'codex_hooks = true\n'
        '\n'
        '[mcp_servers.agent-memory]\n'
        'command = "agent-memory"\n'
        'args = ["mcp-server"]\n'
    )
    inst = CodexInstaller()
    result = inst.install(tmp_path)

    cfg_actions = [a for a in result.actions if "config.toml" in str(a.path)]
    assert cfg_actions[0].action == "unchanged"


# --- uninstall ------------------------------------------------------------


def test_uninstall_strips_only_our_mcp_server(tmp_path: Path) -> None:
    """Uninstall removes our MCP server; leaves codex_hooks flag and other
    user content intact."""
    config_path = Path.home() / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        'model = "gpt-5"\n'
        '\n'
        '[mcp_servers.user_server]\n'
        'command = "user-cmd"\n'
    )

    inst = CodexInstaller()
    inst.install(tmp_path)
    inst.uninstall(tmp_path)

    parsed = _read_toml(config_path)
    assert parsed["model"] == "gpt-5"
    assert "user_server" in parsed[MCP_SERVERS_KEY]
    assert MCP_SERVER_NAME not in parsed[MCP_SERVERS_KEY]
    # codex_hooks flag survives — we don't remove a global flag we may not own.
    assert parsed[CODEX_HOOKS_FLAG] is True


def test_uninstall_strips_hook_entries_from_project_file(tmp_path: Path) -> None:
    inst = CodexInstaller()
    hooks_path = tmp_path / ".codex" / "hooks.json"
    hooks_path.parent.mkdir(parents=True)
    hooks_path.write_text(json.dumps({
        "hooks": {
            "user_prompt": [{"command": "user-cmd"}],
        },
    }))

    inst.install(tmp_path)
    inst.uninstall(tmp_path)

    parsed = _read_json(hooks_path)
    assert parsed["hooks"]["user_prompt"] == [{"command": "user-cmd"}]
    for evt in ("session_start", "pre_tool", "post_tool", "stop"):
        assert evt not in parsed["hooks"]


def test_uninstall_when_files_missing_is_no_op(tmp_path: Path) -> None:
    result = CodexInstaller().uninstall(tmp_path)
    assert result.changed is False


# --- pure helpers --------------------------------------------------------


def test_build_codex_config_sets_flag_and_server() -> None:
    out = _build_codex_config({})
    assert out[CODEX_HOOKS_FLAG] is True
    assert out[MCP_SERVERS_KEY][MCP_SERVER_NAME]["command"] == "agent-memory"


def test_build_codex_config_preserves_existing_keys() -> None:
    existing = {"model": "gpt-5", "mcp_servers": {"x": {"command": "y"}}}
    out = _build_codex_config(existing)
    assert out["model"] == "gpt-5"
    assert "x" in out[MCP_SERVERS_KEY]
    assert MCP_SERVER_NAME in out[MCP_SERVERS_KEY]


def test_strip_codex_config_removes_only_our_server() -> None:
    existing = {
        CODEX_HOOKS_FLAG: True,
        MCP_SERVERS_KEY: {
            MCP_SERVER_NAME: {"command": "agent-memory", "args": ["mcp-server"]},
            "user_srv": {"command": "user-cmd"},
        },
    }
    out = _strip_codex_config(existing)
    assert out[CODEX_HOOKS_FLAG] is True  # untouched
    assert "user_srv" in out[MCP_SERVERS_KEY]
    assert MCP_SERVER_NAME not in out[MCP_SERVERS_KEY]


def test_is_our_entry_recognises_command_prefix() -> None:
    assert _is_our_entry({"command": f"{HOOK_COMMAND_PREFIX}session-start"})
    assert not _is_our_entry({"command": "user-cmd"})
