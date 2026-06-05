"""Slice 10 — `AgentMemoryToolset`: the five MCP tool methods.

Tests construct the toolset with explicit `actor_id`, `project_id`, and
`StrategyMap` so we don't go through `resolve_identity` (which would call
STS). The boto client is a MagicMock at the AgentCoreClient boundary.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from agent_memory.backend.agentcore import AgentCoreClient
from agent_memory.backend.strategies import StrategyMap
from agent_memory.config import Config
from agent_memory.mcp_toolset import AgentMemoryToolset, PinResult


# --- helpers --------------------------------------------------------------


def _config() -> Config:
    return Config(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123:memory/abc123",
        aws_region="us-west-2",
    )


def _toolset(
    *,
    fake: MagicMock | None = None,
    semantic: str | None = "semantic-def456",
    preferences: str | None = "userpref-abc123",
    actor_id: str = "alice@example.com",
    project_id: str = "acme/repo",
) -> tuple[AgentMemoryToolset, MagicMock]:
    fake = fake or MagicMock()
    client = AgentCoreClient(_config(), boto_client=fake)
    strategies = StrategyMap(preferences=preferences, semantic=semantic)
    ts = AgentMemoryToolset(
        config=_config(),
        client=client,
        strategies=strategies,
        actor_id=actor_id,
        project_id=project_id,
    )
    return ts, fake


def _record(rid: str, text: str, score: float = 0.9) -> dict:
    return {
        "memoryRecordId": rid,
        "content": {"text": text},
        "namespaces": [],
        "metadata": {},
        "score": score,
    }


# --- search_memory --------------------------------------------------------


def test_search_memory_returns_results_from_semantic_namespace() -> None:
    ts, fake = _toolset()
    fake.retrieve_memory_records.return_value = {
        "memoryRecordSummaries": [_record("mem-1", "auth uses JWT")],
    }

    out = ts.search_memory(query="how does auth work?")

    assert len(out) == 1
    assert out[0]["memory_id"] == "mem-1"
    assert out[0]["text"] == "auth uses JWT"
    fake.retrieve_memory_records.assert_called_once()
    kwargs = fake.retrieve_memory_records.call_args.kwargs
    assert kwargs["namespace"] == "/strategies/semantic-def456/actors/alice@example.com/"
    assert kwargs["searchCriteria"]["searchQuery"] == "how does auth work?"


def test_search_memory_returns_empty_for_blank_query() -> None:
    ts, fake = _toolset()
    assert ts.search_memory(query="") == []
    assert ts.search_memory(query="   ") == []
    fake.retrieve_memory_records.assert_not_called()


def test_search_memory_returns_empty_when_no_semantic_strategy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ts, fake = _toolset(semantic=None)
    with caplog.at_level(logging.WARNING):
        out = ts.search_memory(query="anything")
    assert out == []
    fake.retrieve_memory_records.assert_not_called()
    assert any("no semantic strategy configured" in r.message for r in caplog.records)


def test_search_memory_applies_pre_inject_redaction() -> None:
    ts, fake = _toolset()
    fake.retrieve_memory_records.return_value = {
        "memoryRecordSummaries": [
            _record("mem-1", "set GITHUB_TOKEN=ghp_aaaaaaaaaaaaaaaaaaaa1234567890ABCD"),
        ],
    }
    out = ts.search_memory(query="auth")
    assert "ghp_" not in out[0]["text"]
    assert "<REDACTED:github_pat>" in out[0]["text"]


def test_search_memory_respects_top_k() -> None:
    ts, fake = _toolset()
    fake.retrieve_memory_records.return_value = {"memoryRecordSummaries": []}
    ts.search_memory(query="x", top_k=10)
    assert fake.retrieve_memory_records.call_args.kwargs["searchCriteria"]["topK"] == 10


# --- pin_memory -----------------------------------------------------------


def test_pin_memory_writes_under_actor_namespace_by_default() -> None:
    ts, fake = _toolset()
    fake.batch_create_memory_records.return_value = {
        "successfulRecords": [{"memoryRecordId": "rec-new", "requestIdentifier": "x"}],
        "failedRecords": [],
    }

    result = ts.pin_memory(content="user prefers bun over npm")

    assert isinstance(result, PinResult)
    assert result.memory_id == "rec-new"
    assert result.namespace == "/pins/actor/alice@example.com/"
    rec = fake.batch_create_memory_records.call_args.kwargs["records"][0]
    assert rec["namespaces"] == ["/pins/actor/alice@example.com/"]
    assert rec["content"]["text"] == "user prefers bun over npm"


def test_pin_memory_project_scope_includes_project_in_namespace() -> None:
    ts, fake = _toolset()
    fake.batch_create_memory_records.return_value = {
        "successfulRecords": [{"memoryRecordId": "rec-pj", "requestIdentifier": "x"}],
        "failedRecords": [],
    }

    result = ts.pin_memory(content="auth flows through AcmeAuth", scope="project")

    assert result.namespace == "/pins/actor/alice@example.com/project/acme/repo/"
    rec = fake.batch_create_memory_records.call_args.kwargs["records"][0]
    assert rec["namespaces"] == ["/pins/actor/alice@example.com/project/acme/repo/"]


def test_pin_memory_applies_pre_write_redaction() -> None:
    ts, fake = _toolset()
    fake.batch_create_memory_records.return_value = {
        "successfulRecords": [{"memoryRecordId": "r", "requestIdentifier": "x"}],
        "failedRecords": [],
    }
    ts.pin_memory(content="GITHUB_TOKEN=ghp_aaaaaaaaaaaaaaaaaaaa1234567890ABCD")
    written = fake.batch_create_memory_records.call_args.kwargs["records"][0]["content"]["text"]
    assert "ghp_" not in written
    assert "<REDACTED:github_pat>" in written


def test_pin_memory_records_tags_in_metadata() -> None:
    ts, fake = _toolset()
    fake.batch_create_memory_records.return_value = {
        "successfulRecords": [{"memoryRecordId": "r", "requestIdentifier": "x"}],
        "failedRecords": [],
    }
    ts.pin_memory(content="hello", tags=["pref", "tooling"])
    rec = fake.batch_create_memory_records.call_args.kwargs["records"][0]
    assert rec["metadata"]["tags"] == {"stringListValue": ["pref", "tooling"]}
    assert rec["metadata"]["scope"] == {"stringValue": "actor"}


def test_pin_memory_rejects_empty_content() -> None:
    ts, _ = _toolset()
    with pytest.raises(ValueError, match="content must be non-empty"):
        ts.pin_memory(content="")
    with pytest.raises(ValueError):
        ts.pin_memory(content="   ")


def test_pin_memory_rejects_unknown_scope() -> None:
    ts, _ = _toolset()
    with pytest.raises(ValueError, match="scope must be"):
        ts.pin_memory(content="x", scope="org")


def test_pin_memory_raises_on_failed_record() -> None:
    ts, fake = _toolset()
    fake.batch_create_memory_records.return_value = {
        "successfulRecords": [],
        "failedRecords": [{"errorMessage": "ValidationException: bad ns"}],
    }
    with pytest.raises(RuntimeError, match="ValidationException"):
        ts.pin_memory(content="hello")


# --- update_memory --------------------------------------------------------


def test_update_memory_passes_content_through_redaction() -> None:
    ts, fake = _toolset()
    fake.batch_update_memory_records.return_value = {"successfulRecords": [{}], "failedRecords": []}

    ts.update_memory(memory_id="rec-1", content="GITHUB_TOKEN=ghp_aaaaaaaaaaaaaaaaaaaa1234567890ABCD")

    rec = fake.batch_update_memory_records.call_args.kwargs["records"][0]
    assert rec["memoryRecordId"] == "rec-1"
    assert "<REDACTED:github_pat>" in rec["content"]["text"]


def test_update_memory_can_modify_tags_only() -> None:
    ts, fake = _toolset()
    fake.batch_update_memory_records.return_value = {"successfulRecords": [{}], "failedRecords": []}

    ts.update_memory(memory_id="rec-1", tags=["new-tag"])

    rec = fake.batch_update_memory_records.call_args.kwargs["records"][0]
    assert "content" not in rec
    assert rec["metadata"]["tags"] == {"stringListValue": ["new-tag"]}


def test_update_memory_rejects_empty_memory_id() -> None:
    ts, _ = _toolset()
    with pytest.raises(ValueError, match="memory_id is required"):
        ts.update_memory(memory_id="", content="x")


def test_update_memory_rejects_when_neither_content_nor_tags_set() -> None:
    ts, _ = _toolset()
    with pytest.raises(ValueError, match="at least one of content or tags"):
        ts.update_memory(memory_id="rec-1")


def test_update_memory_raises_on_failed_record() -> None:
    ts, fake = _toolset()
    fake.batch_update_memory_records.return_value = {
        "successfulRecords": [],
        "failedRecords": [{"errorMessage": "AccessDeniedException"}],
    }
    with pytest.raises(RuntimeError, match="AccessDeniedException"):
        ts.update_memory(memory_id="rec-1", content="x")


# --- delete_memory --------------------------------------------------------


def test_delete_memory_calls_delete_memory_record() -> None:
    ts, fake = _toolset()
    ts.delete_memory(memory_id="rec-bye")
    fake.delete_memory_record.assert_called_once_with(
        memoryId="abc123", memoryRecordId="rec-bye",
    )


def test_delete_memory_rejects_empty_memory_id() -> None:
    ts, _ = _toolset()
    with pytest.raises(ValueError, match="memory_id is required"):
        ts.delete_memory(memory_id="")


# --- profile_summary ------------------------------------------------------


def test_profile_summary_returns_records_when_strategy_configured() -> None:
    ts, fake = _toolset()
    fake.list_memory_records.return_value = {
        "memoryRecordSummaries": [
            _record("pref-1", "uses bun over npm"),
            _record("pref-2", "writes Go with gofumpt"),
        ],
    }
    out = ts.profile_summary()
    assert len(out) == 2
    assert {r["memory_id"] for r in out} == {"pref-1", "pref-2"}
    assert any("bun over npm" in r["text"] for r in out)


def test_profile_summary_empty_when_no_preferences_strategy() -> None:
    ts, fake = _toolset(preferences=None)
    out = ts.profile_summary()
    assert out == []
    fake.list_memory_records.assert_not_called()


def test_profile_summary_empty_when_no_records() -> None:
    ts, fake = _toolset()
    fake.list_memory_records.return_value = {"memoryRecordSummaries": []}
    assert ts.profile_summary() == []


def test_profile_summary_applies_redaction() -> None:
    ts, fake = _toolset()
    fake.list_memory_records.return_value = {
        "memoryRecordSummaries": [
            _record("pref-1", "use AKIAIOSFODNN7EXAMPLE for builds"),
        ],
    }
    out = ts.profile_summary()
    assert "AKIA" not in out[0]["text"]
    assert "<REDACTED:aws_access_key>" in out[0]["text"]
