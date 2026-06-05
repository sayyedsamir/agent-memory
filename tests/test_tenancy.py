"""Tests for project_id derivation, UUIDv7 minting, and session state file."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest

from agent_memory.config import Config
from agent_memory.tenancy import (
    _parse_owner_repo,
    current_session_id,
    mint_session_id,
    resolve_project_id,
)


def _config(**overrides) -> Config:
    base = dict(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123456789012:memory/abc123",
        aws_region="us-west-2",
        actor_id=None,
        project_id=None,
        trusted_impersonators=[],
    )
    base.update(overrides)
    return Config(**base)


# ---------------------------------------------------------------------------
# project_id precedence
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A non-git directory we can probe without picking up the test runner's
    own git remote."""
    monkeypatch.delenv("AGENT_MEMORY_PROJECT_ID", raising=False)
    return tmp_path


def test_project_env_var_wins_over_everything(
    isolated_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_MEMORY_PROJECT_ID", "env-team/env-repo")
    cfg = _config(project_id="config-team/config-repo")
    # local config file with yet another value
    local = isolated_cwd / ".agent-memory"
    local.mkdir()
    (local / "config.toml").write_text('project_id = "local-team/local-repo"\n')

    assert resolve_project_id(cfg, cwd=isolated_cwd) == "env-team/env-repo"


def test_config_project_id_used_when_env_unset(isolated_cwd: Path) -> None:
    cfg = _config(project_id="config-team/config-repo")
    assert resolve_project_id(cfg, cwd=isolated_cwd) == "config-team/config-repo"


def test_local_config_used_when_env_and_config_unset(isolated_cwd: Path) -> None:
    sub = isolated_cwd / "src" / "deep"
    sub.mkdir(parents=True)
    local = isolated_cwd / ".agent-memory"
    local.mkdir()
    (local / "config.toml").write_text('project_id = "local-team/local-repo"\n')

    # Walk up from a subdir — should still find the parent .agent-memory file.
    assert resolve_project_id(_config(), cwd=sub) == "local-team/local-repo"


def test_basename_fallback_when_no_git_and_no_local_config(
    isolated_cwd: Path,
) -> None:
    # Force git lookup to fail/return nothing by stubbing subprocess.run.
    with patch(
        "agent_memory.tenancy.subprocess.run",
        return_value=subprocess.CompletedProcess(args=[], returncode=128, stdout="", stderr=""),
    ):
        assert resolve_project_id(_config(), cwd=isolated_cwd) == isolated_cwd.name


def test_git_remote_used_above_basename(isolated_cwd: Path) -> None:
    fake_remote = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="git@github.com:acme/widget.git\n", stderr=""
    )
    with patch("agent_memory.tenancy.subprocess.run", return_value=fake_remote):
        assert resolve_project_id(_config(), cwd=isolated_cwd) == "acme/widget"


def test_local_config_overrides_git_remote(isolated_cwd: Path) -> None:
    local = isolated_cwd / ".agent-memory"
    local.mkdir()
    (local / "config.toml").write_text('project_id = "local-team/local-repo"\n')
    fake_remote = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="git@github.com:acme/widget.git\n", stderr=""
    )
    with patch("agent_memory.tenancy.subprocess.run", return_value=fake_remote):
        assert resolve_project_id(_config(), cwd=isolated_cwd) == "local-team/local-repo"


# ---------------------------------------------------------------------------
# Git remote URL parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("git@github.com:owner/repo.git", "owner/repo"),
        ("git@github.com:owner/repo", "owner/repo"),
        ("ssh://git@github.com/owner/repo.git", "owner/repo"),
        ("https://github.com/owner/repo.git", "owner/repo"),
        ("https://github.com/owner/repo", "owner/repo"),
        ("https://gitlab.example.com/group/subgroup/repo.git", "subgroup/repo"),
        ("", None),
        ("not-a-remote", None),
    ],
)
def test_parse_owner_repo(url: str, expected: str | None) -> None:
    assert _parse_owner_repo(url) == expected


# ---------------------------------------------------------------------------
# UUIDv7 minting
# ---------------------------------------------------------------------------


def test_mint_session_id_is_uuidv7() -> None:
    sid = mint_session_id()
    assert isinstance(sid, UUID)
    assert sid.version == 7
    # Variant bits per RFC 4122 §4.1.1 (10xx): UUID library reports "specified
    # in RFC 4122" as `RFC_4122` for variant 0b10.
    assert sid.variant == "specified in RFC 4122"


def test_mint_session_id_is_strictly_monotonic_across_1000_calls() -> None:
    ids = [mint_session_id() for _ in range(1000)]
    # Compare bytes (which is the same as comparing the 128-bit big-endian int).
    for prev, curr in zip(ids, ids[1:]):
        assert curr.bytes > prev.bytes, (
            f"UUIDv7 not monotonic: {prev} >= {curr}"
        )


# ---------------------------------------------------------------------------
# Session state file round-trip
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def test_session_state_file_round_trip_same_pid(fake_home: Path) -> None:
    first = current_session_id(harness_pid=12345)
    second = current_session_id(harness_pid=12345)
    assert first == second

    state_path = (
        fake_home / ".local" / "state" / "agent-memory" / "sessions" / "12345.json"
    )
    payload = json.loads(state_path.read_text())
    assert payload["session_id"] == str(first)
    assert "minted_at" in payload


def test_session_state_file_different_pids_get_different_ids(fake_home: Path) -> None:
    first = current_session_id(harness_pid=11111)
    second = current_session_id(harness_pid=22222)
    assert first != second


def test_current_session_id_defaults_to_parent_pid(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_memory.tenancy.os.getppid", lambda: 99999)
    sid = current_session_id()
    state_path = (
        fake_home / ".local" / "state" / "agent-memory" / "sessions" / "99999.json"
    )
    assert state_path.is_file()
    payload = json.loads(state_path.read_text())
    assert payload["session_id"] == str(sid)


def test_session_state_file_corrupted_remints(
    fake_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging as _logging

    state_dir = fake_home / ".local" / "state" / "agent-memory" / "sessions"
    state_dir.mkdir(parents=True)
    (state_dir / "55555.json").write_text("not json")

    with caplog.at_level(_logging.WARNING, logger="agent_memory.tenancy"):
        sid = current_session_id(harness_pid=55555)

    assert isinstance(sid, UUID)
    payload = json.loads((state_dir / "55555.json").read_text())
    assert payload["session_id"] == str(sid)
