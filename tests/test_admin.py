"""Slice 13 — admin command implementations (status / audit / provision-memory)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent_memory.admin import (
    DEFAULT_EVENT_EXPIRY_DAYS,
    DEFAULT_SEMANTIC_NAME,
    DEFAULT_SUMMARY_NAME,
    DEFAULT_USERPREF_NAME,
    StatusReport,
    audit_namespace_prefix,
    build_provision_plan,
    collect_status,
    parse_duration,
    provision_memory,
    query_audit,
    render_audit_human,
    render_audit_json,
    render_status_human,
)
from agent_memory.backend.agentcore import AgentCoreClient, MemoryRecord
from agent_memory.config import Config
from agent_memory.events import CanonicalEvent
from agent_memory.spool.store import SpoolStats, SpoolStore


def _config() -> Config:
    return Config(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123:memory/abc123",
        aws_region="us-west-2",
        actor_id="alice@example.com",
        project_id="acme/repo",
    )


# --- status ---------------------------------------------------------------


def test_collect_status_reports_spool_stats(tmp_path: Path) -> None:
    spool = SpoolStore(tmp_path / "spool.db")
    try:
        spool.append(
            event=CanonicalEvent(
                actor_id="a", project_id="p", session_id=__import__("uuid").uuid4(),
                event_type="user_prompt", payload={"prompt": "hi"},
            ),
            stream="audit",
        )
        sts = MagicMock()
        sts.get_caller_identity.return_value = {"Arn": "arn:aws:iam::123:user/alice"}

        report = collect_status(_config(), spool=spool, sts_client=sts)

        assert report.spool.pending == 1
        assert report.agentcore_reachable is True
        assert report.agentcore_principal == "arn:aws:iam::123:user/alice"
    finally:
        spool.close()


def test_collect_status_handles_missing_spool() -> None:
    sts = MagicMock()
    sts.get_caller_identity.return_value = {"Arn": "arn:aws:iam::123:user/alice"}
    report = collect_status(_config(), spool=None, sts_client=sts)
    assert report.spool == SpoolStats(0, 0, 0, 0)
    assert report.agentcore_reachable is True


def test_collect_status_marks_unreachable_on_sts_error() -> None:
    sts = MagicMock()
    sts.get_caller_identity.side_effect = RuntimeError("AccessDeniedException")
    report = collect_status(_config(), spool=None, sts_client=sts)
    assert report.agentcore_reachable is False
    assert "AccessDenied" in report.agentcore_error


def test_render_status_human_includes_principal_and_counts() -> None:
    report = StatusReport(
        spool=SpoolStats(pending=2, acked=5, dead_lettered=1, size_bytes=4096),
        agentcore_reachable=True,
        agentcore_principal="arn:aws:iam::123:user/alice",
        agentcore_error=None,
    )
    out = render_status_human(report)
    assert "pending:        2" in out
    assert "acked:          5" in out
    assert "dead-lettered:  1" in out
    assert "alice" in out


# --- duration parsing -----------------------------------------------------


@pytest.mark.parametrize(
    "input_,expected",
    [
        ("30s", timedelta(seconds=30)),
        ("15m", timedelta(minutes=15)),
        ("24h", timedelta(hours=24)),
        ("7d", timedelta(days=7)),
        ("1d", timedelta(days=1)),
    ],
)
def test_parse_duration_valid(input_: str, expected: timedelta) -> None:
    assert parse_duration(input_) == expected


@pytest.mark.parametrize("bad", ["", "1", "abc", "10", "1.5h", "1y", "30 s", "h30"])
def test_parse_duration_invalid_raises(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(bad)


# --- audit ----------------------------------------------------------------


def _record(rid: str, *, text: str = "", created_at: datetime | None = None) -> dict:
    return {
        "memoryRecordId": rid,
        "content": {"text": text},
        "namespaces": [],
        "metadata": {},
        "score": None,
        "createdAt": created_at,
    }


def _client_with_audit_records(*records: dict) -> tuple[AgentCoreClient, MagicMock]:
    fake = MagicMock()
    fake.list_memory_records.return_value = {"memoryRecordSummaries": list(records)}
    return AgentCoreClient(_config(), boto_client=fake), fake


def test_audit_namespace_prefix_with_project() -> None:
    assert audit_namespace_prefix("alice@example.com", "acme/repo") == "/audit/alice@example.com/acme/repo/"


def test_audit_namespace_prefix_actor_only_when_project_none() -> None:
    assert audit_namespace_prefix("alice@example.com", None) == "/audit/alice@example.com/"


def test_query_audit_uses_namespace_path_prefix_match() -> None:
    """Audit records live under arbitrary literal paths — `namespace=` (exact)
    only matches strategy-configured namespaces. Verified during slice-14 e2e."""
    client, fake = _client_with_audit_records(_record("r-1", text="a"))
    query_audit(client, actor="alice", project="acme/repo", limit=50)
    kwargs = fake.list_memory_records.call_args.kwargs
    assert kwargs.get("namespacePath") == "/audit/alice/acme/repo/"
    assert "namespace" not in kwargs
    assert kwargs["maxResults"] == 50


def test_query_audit_filters_records_older_than_since() -> None:
    now = datetime(2026, 5, 14, 12, 0, 0, tzinfo=timezone.utc)
    fresh = now - timedelta(minutes=10)
    stale = now - timedelta(hours=2)
    client, _ = _client_with_audit_records(
        _record("fresh", text="recent", created_at=fresh),
        _record("stale", text="old", created_at=stale),
    )

    out = query_audit(
        client, actor="alice", project="acme/repo",
        since=timedelta(hours=1), now=now,
    )

    assert {r.record_id for r in out} == {"fresh"}


def test_query_audit_keeps_record_with_unknown_timestamp() -> None:
    """Records without a `createdAt` aren't filtered — better to surface
    than silently drop."""
    client, _ = _client_with_audit_records(_record("no-ts", text="x", created_at=None))
    out = query_audit(
        client, actor="alice", project="acme/repo",
        since=timedelta(hours=1),
    )
    assert {r.record_id for r in out} == {"no-ts"}


def test_render_audit_human_handles_empty() -> None:
    assert render_audit_human([]) == "(no records)"


def test_render_audit_human_truncates_long_text() -> None:
    record = MemoryRecord(
        record_id="rec-1",
        text="x" * 200,
        namespaces=[],
        metadata={},
        score=None,
        created_at=datetime(2026, 5, 14, tzinfo=timezone.utc),
    )
    out = render_audit_human([record])
    line = out.splitlines()[0]
    # head is at most 80 chars + "..."; allow some margin for prefix.
    assert "..." in line


def test_render_audit_json_serialisable() -> None:
    record = MemoryRecord(
        record_id="rec-1",
        text="hello",
        namespaces=["/audit/alice/acme/repo/"],
        metadata={"k": "v"},
        score=None,
        created_at=datetime(2026, 5, 14, tzinfo=timezone.utc),
    )
    out = render_audit_json([record])
    assert out == [
        {
            "memory_id": "rec-1",
            "created_at": "2026-05-14 00:00:00+00:00",
            "namespaces": ["/audit/alice/acme/repo/"],
            "text": "hello",
            "metadata": {"k": "v"},
        }
    ]


# --- provision-memory -----------------------------------------------------


def test_build_provision_plan_includes_recommended_trio() -> None:
    plan = build_provision_plan("my_memory", region="us-west-2")
    assert plan.name == "my_memory"
    assert plan.region == "us-west-2"
    assert plan.event_expiry_days == DEFAULT_EVENT_EXPIRY_DAYS
    rendered = " ".join(plan.strategies)
    assert "SEMANTIC" in rendered
    assert "USER_PREFERENCE" in rendered
    assert "SUMMARIZATION" in rendered


def test_provision_memory_calls_create_memory_with_trio() -> None:
    fake = MagicMock()
    fake.create_memory.return_value = {
        "memory": {
            "arn": "arn:aws:bedrock-agentcore:us-west-2:123:memory/new-mem",
            "id": "new-mem",
        }
    }

    plan = build_provision_plan("my_memory", region="us-west-2")
    arn = provision_memory(plan, control_client=fake)

    assert arn == "arn:aws:bedrock-agentcore:us-west-2:123:memory/new-mem"
    kwargs = fake.create_memory.call_args.kwargs
    assert kwargs["name"] == "my_memory"
    assert kwargs["eventExpiryDuration"] == DEFAULT_EVENT_EXPIRY_DAYS
    strategies = kwargs["memoryStrategies"]
    types_present = {next(iter(s.keys())) for s in strategies}
    assert types_present == {
        "semanticMemoryStrategy",
        "userPreferenceMemoryStrategy",
        "summaryMemoryStrategy",
    }


def test_provision_memory_uses_default_strategy_names() -> None:
    fake = MagicMock()
    fake.create_memory.return_value = {"memory": {"arn": "arn:...", "id": "x"}}
    provision_memory(build_provision_plan("m", region="us-west-2"), control_client=fake)
    strategies = {
        next(iter(s.keys())): s[next(iter(s.keys()))]
        for s in fake.create_memory.call_args.kwargs["memoryStrategies"]
    }
    assert strategies["semanticMemoryStrategy"]["name"] == DEFAULT_SEMANTIC_NAME
    assert strategies["userPreferenceMemoryStrategy"]["name"] == DEFAULT_USERPREF_NAME
    assert strategies["summaryMemoryStrategy"]["name"] == DEFAULT_SUMMARY_NAME


def test_provision_memory_raises_when_no_arn_returned() -> None:
    fake = MagicMock()
    fake.create_memory.return_value = {"memory": {}}
    plan = build_provision_plan("m", region="us-west-2")
    with pytest.raises(RuntimeError, match="no ARN"):
        provision_memory(plan, control_client=fake)


def test_build_provision_plan_rejects_hyphen_in_name() -> None:
    with pytest.raises(ValueError, match="invalid memory name"):
        build_provision_plan("agent-memory-e2e", region="us-west-2")


def test_build_provision_plan_rejects_dot_in_name() -> None:
    with pytest.raises(ValueError, match="invalid memory name"):
        build_provision_plan("agent.memory", region="us-west-2")


def test_build_provision_plan_accepts_valid_name() -> None:
    plan = build_provision_plan("agent_memory_e2e_001", region="us-west-2")
    assert plan.name == "agent_memory_e2e_001"
