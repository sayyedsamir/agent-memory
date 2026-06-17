"""Audit-namespace parsing tests."""

from __future__ import annotations

import pytest

from agent_memory.backend.namespace import EventFilter, parse_audit_namespace


def test_full_audit_namespace():
    f = parse_audit_namespace("/audit/alice@x/acme%2Frepo/0190abc/")
    assert f == EventFilter(actor_id="alice@x", project_id="acme%2Frepo", session_id="0190abc")


def test_actor_prefix():
    assert parse_audit_namespace("/audit/alice/") == EventFilter(actor_id="alice")


def test_actor_project_prefix():
    assert parse_audit_namespace("/audit/alice/proj/") == EventFilter(
        actor_id="alice", project_id="proj"
    )


def test_bare_audit_is_unconstrained():
    assert parse_audit_namespace("/audit/") == EventFilter()
    assert parse_audit_namespace("audit") == EventFilter()


def test_tolerates_missing_slashes():
    assert parse_audit_namespace("audit/alice/proj") == EventFilter(
        actor_id="alice", project_id="proj"
    )


def test_rejects_non_audit():
    with pytest.raises(ValueError, match="not an audit namespace"):
        parse_audit_namespace("/strategies/abc/actors/alice/")
