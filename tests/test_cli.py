from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout

import pytest

from agent_memory.cli import HOOK_DISPATCH, main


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


def test_cli_status_with_json_output(
    write_config, fake_boto_client, monkeypatch, capsys
) -> None:
    """`agent-memory status --json` prints a parseable JSON report."""
    import json

    sts = type("S", (), {})()
    sts.get_caller_identity = lambda: {"Arn": "arn:aws:iam::123:user/alice"}

    def fake_boto(svc, **_kw):
        if svc == "sts":
            return sts
        return fake_boto_client

    monkeypatch.setattr("boto3.client", fake_boto)
    rc = main(["status", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert "spool" in parsed
    assert "agentcore" in parsed
    assert parsed["agentcore"]["reachable"] is True


def test_cli_provision_memory_without_yes_is_dry_run(
    write_config, capsys
) -> None:
    """Without `--yes`, the command prints the plan and exits non-zero
    without creating anything."""
    rc = main(["provision-memory", "--name=my_mem", "--region=us-west-2"])
    assert rc == 2
    out = capsys.readouterr().out
    assert "agent-memory provision-memory plan" in out
    assert "Re-run with `--yes`" in out


def test_cli_provision_memory_requires_name(write_config, capsys) -> None:
    rc = main(["provision-memory", "--region=us-west-2"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "--name=" in err


def test_cli_audit_unknown_arg_returns_2(write_config, capsys) -> None:
    rc = main(["audit", "--frob=x"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "unknown arg" in err
