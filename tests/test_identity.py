"""Tests for git-based actor_id resolution + override allowlist."""

from __future__ import annotations

import logging

import pytest

from agent_memory.config import Config
from agent_memory.identity import (
    _resolve_actor_with_override,
    resolve_actor_id,
    resolve_git_identity,
)


def _config(**overrides) -> Config:
    base = dict(
        database_url="postgresql://localhost/agent_memory",
        actor_id=None,
        project_id=None,
        trusted_impersonators=[],
    )
    base.update(overrides)
    return Config(**base)


# ---------------------------------------------------------------------------
# resolve_git_identity: prefers email, falls back to name, then None.
# ---------------------------------------------------------------------------


def test_git_identity_prefers_email(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {}

    def fake_run(cmd, **kwargs):
        key = cmd[-1]
        calls[key] = True

        class R:
            returncode = 0
            stdout = "alice@company.com\n" if key == "user.email" else "Alice\n"

        return R()

    monkeypatch.setattr("agent_memory.identity.subprocess.run", fake_run)
    assert resolve_git_identity() == "alice@company.com"
    assert calls == {"user.email": True}  # short-circuits before user.name


def test_git_identity_falls_back_to_name(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd, **kwargs):
        key = cmd[-1]

        class R:
            returncode = 0 if key == "user.name" else 1
            stdout = "Alice Dev\n" if key == "user.name" else ""

        return R()

    monkeypatch.setattr("agent_memory.identity.subprocess.run", fake_run)
    assert resolve_git_identity() == "Alice Dev"


def test_git_identity_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd, **kwargs):
        class R:
            returncode = 1
            stdout = ""

        return R()

    monkeypatch.setattr("agent_memory.identity.subprocess.run", fake_run)
    assert resolve_git_identity() is None


def test_git_identity_soft_fails_when_git_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError("git not on PATH")

    monkeypatch.setattr("agent_memory.identity.subprocess.run", fake_run)
    assert resolve_git_identity() is None


# ---------------------------------------------------------------------------
# resolve_actor_id end-to-end
# ---------------------------------------------------------------------------


def test_resolve_actor_id_uses_git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", raising=False)
    assert resolve_actor_id(_config(), git_identity="bob@company.com") == "bob@company.com"


def test_resolve_actor_id_config_short_circuits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", raising=False)
    cfg = _config(actor_id="explicit")
    # git_identity provider must not even be consulted.
    def boom():
        raise AssertionError("git should not be consulted when actor_id is set")

    assert resolve_actor_id(cfg, git_identity=boom) == "explicit"


def test_resolve_actor_id_unknown_when_no_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", raising=False)
    assert resolve_actor_id(_config(), git_identity=lambda: None) == "unknown"


# ---------------------------------------------------------------------------
# Override allowlist (now matched against the git identity)
# ---------------------------------------------------------------------------


def test_override_honored_when_identity_matches_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", "triggered-by-carol")
    cfg = _config(trusted_impersonators=["ci-bot@"])
    actor_id, overridden_by = _resolve_actor_with_override(cfg, git_identity="ci-bot@company.com")
    assert actor_id == "triggered-by-carol"
    assert overridden_by == "ci-bot@company.com"


def test_override_honored_for_exact_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", "human-name")
    principal = "bot-account@company.com"
    cfg = _config(trusted_impersonators=[principal])
    actor_id, overridden_by = _resolve_actor_with_override(cfg, git_identity=principal)
    assert actor_id == "human-name"
    assert overridden_by == principal


def test_override_ignored_when_not_allowlisted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", "evil-mallory")
    cfg = _config(trusted_impersonators=["ci-bot@company.com"])
    with caplog.at_level(logging.WARNING, logger="agent_memory.identity"):
        actor_id, overridden_by = _resolve_actor_with_override(cfg, git_identity="alice@company.com")
    assert actor_id == "alice@company.com"
    assert overridden_by is None
    assert any(
        "is not on trusted_impersonators allowlist" in rec.getMessage()
        for rec in caplog.records
    )


def test_override_ignored_when_allowlist_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", "any-value")
    actor_id, overridden_by = _resolve_actor_with_override(_config(), git_identity="alice@company.com")
    assert actor_id == "alice@company.com"
    assert overridden_by is None


def test_no_override_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", raising=False)
    cfg = _config(trusted_impersonators=["alice@company.com"])
    actor_id, overridden_by = _resolve_actor_with_override(cfg, git_identity="alice@company.com")
    assert actor_id == "alice@company.com"
    assert overridden_by is None
