"""Tests for STS-based actor_id resolution + override allowlist."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from agent_memory.config import Config
from agent_memory.identity import (
    _resolve_actor_with_override,
    parse_actor_id_from_arn,
    resolve_actor_id,
)


# ---------------------------------------------------------------------------
# Local fixtures (deliberately not in conftest.py — slice 03 brief)
# ---------------------------------------------------------------------------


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


def _sts(arn: str) -> MagicMock:
    client = MagicMock()
    client.get_caller_identity.return_value = {
        "Arn": arn,
        "Account": "123456789012",
        "UserId": "AIDA-EXAMPLE",
    }
    return client


# ---------------------------------------------------------------------------
# ARN parser matrix
# ---------------------------------------------------------------------------


def test_arn_parser_assumed_role_with_sso_email() -> None:
    arn = (
        "arn:aws:sts::123456789012:assumed-role/"
        "AWSReservedSSO_DevAccess_abc123/alice@company.com"
    )
    assert parse_actor_id_from_arn(arn) == "alice@company.com"


def test_arn_parser_iam_user() -> None:
    arn = "arn:aws:iam::123456789012:user/alice"
    assert parse_actor_id_from_arn(arn) == "alice"


def test_arn_parser_role_only_falls_back_to_tail(caplog: pytest.LogCaptureFixture) -> None:
    arn = "arn:aws:iam::123456789012:role/InstanceRole"
    with caplog.at_level(logging.WARNING, logger="agent_memory.identity"):
        result = parse_actor_id_from_arn(arn)
    assert result == "InstanceRole"
    assert any(
        "Human attribution may be missing" in rec.getMessage()
        for rec in caplog.records
    )


def test_arn_parser_assumed_role_session_is_plain_username() -> None:
    # Not all assumed-role sessions are SSO emails — a CI runner might use
    # a non-email session-name. We pass it through verbatim because that's
    # what CloudTrail records.
    arn = "arn:aws:sts::123456789012:assumed-role/CIDeployer/build-12345"
    assert parse_actor_id_from_arn(arn) == "build-12345"


# ---------------------------------------------------------------------------
# resolve_actor_id end-to-end
# ---------------------------------------------------------------------------


def test_resolve_actor_id_returns_sso_email_for_assumed_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", raising=False)
    sts = _sts(
        "arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_X/alice@company.com"
    )
    assert resolve_actor_id(_config(), sts_client=sts) == "alice@company.com"


def test_resolve_actor_id_returns_username_for_iam_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", raising=False)
    sts = _sts("arn:aws:iam::123456789012:user/bob")
    assert resolve_actor_id(_config(), sts_client=sts) == "bob"


# ---------------------------------------------------------------------------
# Override allowlist
# ---------------------------------------------------------------------------


def test_override_honored_when_principal_matches_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", "triggered-by-carol")
    principal = "arn:aws:sts::123456789012:assumed-role/CIRole/build-007"
    sts = _sts(principal)
    cfg = _config(trusted_impersonators=["arn:aws:sts::123456789012:assumed-role/CIRole/"])

    actor_id, overridden_by = _resolve_actor_with_override(cfg, sts_client=sts)
    assert actor_id == "triggered-by-carol"
    assert overridden_by == principal


def test_override_honored_for_exact_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", "human-name")
    principal = "arn:aws:iam::123456789012:user/bot-account"
    sts = _sts(principal)
    cfg = _config(trusted_impersonators=[principal])

    actor_id, overridden_by = _resolve_actor_with_override(cfg, sts_client=sts)
    assert actor_id == "human-name"
    assert overridden_by == principal


def test_override_ignored_with_warning_when_principal_not_allowlisted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", "evil-mallory")
    principal = "arn:aws:iam::123456789012:user/alice"
    sts = _sts(principal)
    cfg = _config(trusted_impersonators=["arn:aws:iam::123456789012:user/ci-bot"])

    with caplog.at_level(logging.WARNING, logger="agent_memory.identity"):
        actor_id, overridden_by = _resolve_actor_with_override(cfg, sts_client=sts)

    assert actor_id == "alice"
    assert overridden_by is None
    assert any(
        "is not on trusted_impersonators allowlist" in rec.getMessage()
        for rec in caplog.records
    )


def test_override_ignored_when_allowlist_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", "any-value")
    sts = _sts("arn:aws:iam::123456789012:user/alice")

    actor_id, overridden_by = _resolve_actor_with_override(_config(), sts_client=sts)
    assert actor_id == "alice"
    assert overridden_by is None


def test_no_override_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", raising=False)
    sts = _sts("arn:aws:iam::123456789012:user/alice")
    cfg = _config(trusted_impersonators=["arn:aws:iam::123456789012:user/alice"])

    actor_id, overridden_by = _resolve_actor_with_override(cfg, sts_client=sts)
    assert actor_id == "alice"
    assert overridden_by is None


# ---------------------------------------------------------------------------
# STS failure: log + fall back to "unknown" rather than crash the hook.
# Rationale: the hook write path is the last line of audit defence; black-
# holing it on a transient AWS error or a missing-credential dev box would
# lose attribution we'd otherwise capture under "unknown" and recover later.
# ---------------------------------------------------------------------------


def test_sts_failure_falls_back_to_unknown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("AGENT_MEMORY_ACTOR_ID_OVERRIDE", raising=False)
    sts = MagicMock()
    sts.get_caller_identity.side_effect = RuntimeError("network gone")

    with caplog.at_level(logging.WARNING, logger="agent_memory.identity"):
        result = resolve_actor_id(_config(), sts_client=sts)

    assert result == "unknown"
    assert any("sts:GetCallerIdentity failed" in rec.getMessage() for rec in caplog.records)
