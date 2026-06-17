from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock

import pytest

from agent_memory.cli import HOOK_DISPATCH, main
from agent_memory.config import Config
from agent_memory.mcp_toolset import AgentMemoryToolset, PinResult


def test_cli_prints_usage_with_help_flag() -> None:
    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--help"])
    assert rc == 0
    assert "agent-memory" in out.getvalue()
    for name in HOOK_DISPATCH:
        assert name in out.getvalue()


def test_cli_unknown_command_returns_2() -> None:
    err = io.StringIO()
    with redirect_stderr(err):
        rc = main(["frobnicate"])
    assert rc == 2
    assert "unknown command" in err.getvalue()


def test_cli_hook_without_event_name_returns_2() -> None:
    err = io.StringIO()
    with redirect_stderr(err):
        rc = main(["hook"])
    assert rc == 2
    assert "missing event name" in err.getvalue()


def test_cli_hook_unknown_event_returns_2() -> None:
    err = io.StringIO()
    with redirect_stderr(err):
        rc = main(["hook", "made-up-event"])
    assert rc == 2
    assert "unknown event" in err.getvalue()


@pytest.mark.parametrize("name", list(HOOK_DISPATCH))
def test_each_hook_subcommand_dispatches_to_its_module(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = {}

    def fake_run(*args, **kwargs):
        called["yes"] = True
        return 0

    import importlib
    module = importlib.import_module(HOOK_DISPATCH[name])
    monkeypatch.setattr(module, "run", fake_run)
    rc = main(["hook", name])
    assert rc == 0
    assert called == {"yes": True}


# --- install / uninstall (slice 11) ---------------------------------------


def test_cli_install_writes_files_for_specified_harness(
    tmp_path: pytest.MonkeyPatch,
) -> None:
    """`--harness=` bypasses detection and runs that installer."""
    rc = main(["install", "--harness=claude-code", f"--root={tmp_path}"])
    assert rc == 0
    assert (tmp_path / ".claude" / "settings.json").exists()
    assert (tmp_path / ".mcp.json").exists()


def test_cli_install_skips_undetected_harnesses(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Auto-detect (no --harness flag) skips installers whose CLI is missing."""
    from agent_memory.installers.claude_code import ClaudeCodeInstaller

    monkeypatch.setattr(
        ClaudeCodeInstaller, "detect", lambda self, **kwargs: False,
    )

    rc = main(["install", f"--root={tmp_path}"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[skip] claude-code" in out
    assert not (tmp_path / ".claude" / "settings.json").exists()


def test_cli_install_unknown_harness_returns_2(
    tmp_path, capsys: pytest.CaptureFixture
) -> None:
    rc = main(["install", "--harness=nope", f"--root={tmp_path}"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "unknown harness 'nope'" in err
    assert "claude-code" in err


def test_cli_uninstall_removes_files(tmp_path) -> None:
    """End-to-end install then uninstall via the CLI."""
    rc1 = main(["install", "--harness=claude-code", f"--root={tmp_path}"])
    assert rc1 == 0
    rc2 = main(["uninstall", "--harness=claude-code", f"--root={tmp_path}"])
    assert rc2 == 0
    assert not (tmp_path / ".claude" / "settings.json").exists()
    assert not (tmp_path / ".mcp.json").exists()


# --- slice 13 admin commands ---------------------------------------------


def test_cli_status_with_json_output(write_config, capsys) -> None:
    """`agent-memory status --json` prints a parseable JSON report.

    With no service configured (the test env), the service section reports
    unreachable and the command exits non-zero — but the JSON is still valid
    and carries both `spool` and `service`.
    """
    import json

    rc = main(["status", "--json"])
    assert rc == 1  # service unreachable in tests
    parsed = json.loads(capsys.readouterr().out)
    assert "spool" in parsed
    assert "service" in parsed
    assert parsed["service"]["reachable"] is False


def test_cli_audit_unknown_arg_returns_2(write_config, capsys) -> None:
    rc = main(["audit", "--frob=x"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "unknown arg" in err


# --- memory tool subcommands (MCP-free CLI transport) ---------------------
#
# Happy paths stub `cli._make_toolset` with a MagicMock so call args can be
# asserted and no MemoryServiceClient/network is built; `write_config` makes
# `load_config()` succeed offline. ValueError-channel cases use a real toolset
# (its validation fires before the injected client is touched). Pure
# arg-parse errors return before config is loaded, so need neither.


def _fake_toolset(monkeypatch, **returns):
    ts = MagicMock(spec=AgentMemoryToolset)
    for name, value in returns.items():
        getattr(ts, name).return_value = value
    monkeypatch.setattr("agent_memory.cli._make_toolset", lambda config: ts)
    return ts


def _real_toolset():
    return AgentMemoryToolset(
        config=Config(service_url="http://x"),
        client=MagicMock(),
        actor_id="alice",
        project_id="acme/repo",
    )


def test_search_memory_prints_json_and_passes_args(write_config, monkeypatch, capsys) -> None:
    ts = _fake_toolset(monkeypatch, search_memory=[{"memory_id": "s1", "text": "x"}])
    rc = main(["search-memory", "cache layer?", "--top-k=7"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == [{"memory_id": "s1", "text": "x"}]
    ts.search_memory.assert_called_once_with(query="cache layer?", top_k=7, filters=None)


def test_search_memory_default_top_k(write_config, monkeypatch, capsys) -> None:
    ts = _fake_toolset(monkeypatch, search_memory=[])
    rc = main(["search-memory", "anything"])
    assert rc == 0
    ts.search_memory.assert_called_once_with(query="anything", top_k=5, filters=None)


def test_search_memory_filters_json(write_config, monkeypatch, capsys) -> None:
    ts = _fake_toolset(monkeypatch, search_memory=[])
    rc = main(["search-memory", "q", '--filters-json={"type": "semantic"}'])
    assert rc == 0
    ts.search_memory.assert_called_once_with(query="q", top_k=5, filters={"type": "semantic"})


def test_search_memory_bad_filters_json_returns_2(capsys) -> None:
    rc = main(["search-memory", "q", "--filters-json={oops"])
    assert rc == 2
    assert "not valid JSON" in capsys.readouterr().err


def test_search_memory_missing_query_returns_2(capsys) -> None:
    rc = main(["search-memory"])
    assert rc == 2
    assert "missing query" in capsys.readouterr().err


def test_search_memory_bad_top_k_returns_2(capsys) -> None:
    rc = main(["search-memory", "q", "--top-k=lots"])
    assert rc == 2
    assert "--top-k must be an integer" in capsys.readouterr().err


def test_pin_memory_round_trips(write_config, monkeypatch, capsys) -> None:
    ts = _fake_toolset(monkeypatch)
    ts.pin_memory.return_value = PinResult(
        memory_id="rec-1", namespace="/memories/semantic/acme/repo/"
    )
    rc = main(["pin-memory", "always rebase", "--scope=project", "--tag=git", "--tag=vcs"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {
        "memory_id": "rec-1",
        "namespace": "/memories/semantic/acme/repo/",
    }
    ts.pin_memory.assert_called_once_with(content="always rebase", tags=["git", "vcs"], scope="project")


def test_pin_memory_default_scope_no_tags(write_config, monkeypatch, capsys) -> None:
    ts = _fake_toolset(monkeypatch)
    ts.pin_memory.return_value = PinResult(memory_id="r", namespace="/n/")
    rc = main(["pin-memory", "prefers pytest"])
    assert rc == 0
    ts.pin_memory.assert_called_once_with(content="prefers pytest", tags=None, scope="actor")


def test_pin_memory_empty_content_returns_1(write_config, monkeypatch, capsys) -> None:
    monkeypatch.setattr("agent_memory.cli._make_toolset", lambda config: _real_toolset())
    rc = main(["pin-memory", "   "])
    assert rc == 1
    assert "error" in json.loads(capsys.readouterr().err)


def test_update_memory_content_and_tags(write_config, monkeypatch, capsys) -> None:
    ts = _fake_toolset(monkeypatch)
    rc = main(["update-memory", "m1", "--content=newer", "--tag=x"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"updated": True}
    ts.update_memory.assert_called_once_with(memory_id="m1", content="newer", tags=["x"])


def test_update_memory_no_fields_returns_1(write_config, monkeypatch, capsys) -> None:
    monkeypatch.setattr("agent_memory.cli._make_toolset", lambda config: _real_toolset())
    rc = main(["update-memory", "m1"])
    assert rc == 1
    assert "error" in json.loads(capsys.readouterr().err)


def test_update_memory_missing_id_returns_2(capsys) -> None:
    rc = main(["update-memory"])
    assert rc == 2
    assert "missing memory_id" in capsys.readouterr().err


def test_delete_memory(write_config, monkeypatch, capsys) -> None:
    ts = _fake_toolset(monkeypatch)
    rc = main(["delete-memory", "m1"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True}
    ts.delete_memory.assert_called_once_with(memory_id="m1")


def test_delete_memory_missing_id_returns_2(capsys) -> None:
    rc = main(["delete-memory"])
    assert rc == 2
    assert "missing memory_id" in capsys.readouterr().err


def test_profile_summary(write_config, monkeypatch, capsys) -> None:
    ts = _fake_toolset(monkeypatch, profile_summary=[{"memory_id": "p1", "text": "prefers pytest"}])
    rc = main(["profile-summary"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == [{"memory_id": "p1", "text": "prefers pytest"}]
    ts.profile_summary.assert_called_once_with()


def test_profile_summary_rejects_extra_args(capsys) -> None:
    rc = main(["profile-summary", "junk"])
    assert rc == 2
    assert "unexpected argument" in capsys.readouterr().err


def test_tool_command_config_missing_returns_2(monkeypatch, capsys) -> None:
    import agent_memory.config as config_mod

    def _raise():
        raise FileNotFoundError("no config")

    monkeypatch.setattr(config_mod, "load_config", _raise)
    rc = main(["profile-summary"])
    assert rc == 2
    assert "profile-summary" in capsys.readouterr().err


def test_help_lists_tool_commands() -> None:
    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--help"])
    assert rc == 0
    text = out.getvalue()
    for cmd in ("search-memory", "pin-memory", "update-memory", "delete-memory", "profile-summary"):
        assert cmd in text
