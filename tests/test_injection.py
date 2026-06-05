"""Slice 05 — profile retrieval and `<remembered>` block formatting.

Tests don't talk to AgentCore. The AgentCoreClient is constructed against a
MagicMock'd boto client whose `list_memory_records` is preset per-test to
return realistic AWS-shaped responses (or to raise).
"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from agent_memory.backend.agentcore import AgentCoreClient, MemoryRecord
from agent_memory.backend.strategies import StrategyMap
from agent_memory.config import Config, StrategiesConfig
from agent_memory.injection import (
    DEFAULT_PROFILE_CHAR_BUDGET,
    DEFAULT_TOPICAL_CHAR_BUDGET,
    DEFAULT_TOPICAL_TOP_K,
    profile,
    topical,
)
from tests.conftest import load_hook_fixture


PREF_STRATEGIES = StrategyMap(preferences="userpref-abc123")
SEMANTIC_STRATEGIES = StrategyMap(semantic="semantic-def456")
EMPTY_STRATEGIES = StrategyMap()


# --- helpers --------------------------------------------------------------


def _config_with_pref_strategy(strategy_id: str = "userpref-abc123") -> Config:
    return Config(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123456789012:memory/abc123",
        aws_region="us-west-2",
        actor_id="alice@example.com",
        project_id="acme/repo",
        strategies=StrategiesConfig(preferences=strategy_id),
    )


def _summary(text: str, *, record_id: str = "rec-1", score: float | None = None) -> dict[str, Any]:
    """Shape that ListMemoryRecords returns in `memoryRecordSummaries`."""
    return {
        "memoryRecordId": record_id,
        "content": {"text": text},
        "namespaces": ["/strategies/userpref-abc123/actors/alice@example.com/"],
        "metadata": {},
        "score": score,
    }


def _client_with_records(*texts: str) -> tuple[AgentCoreClient, MagicMock]:
    fake = MagicMock()
    fake.list_memory_records.return_value = {
        "memoryRecordSummaries": [
            _summary(t, record_id=f"rec-{i}") for i, t in enumerate(texts)
        ],
        "nextToken": None,
    }
    cfg = _config_with_pref_strategy()
    return AgentCoreClient(cfg, boto_client=fake), fake


# --- happy path -----------------------------------------------------------


def test_profile_returns_remembered_block_with_one_preference() -> None:
    client, fake = _client_with_records("prefers `bun` over `npm` for installs")
    cfg = _config_with_pref_strategy()

    result = profile(actor_id="alice@example.com", strategies=PREF_STRATEGIES, client=client)
    block, ids = result.block, result.ids

    assert block is not None
    assert block.startswith('<remembered source="profile">')
    assert block.endswith("</remembered>")
    assert "- prefers `bun` over `npm` for installs" in block
    assert ids == ["rec-0"]

    fake.list_memory_records.assert_called_once()
    kwargs = fake.list_memory_records.call_args.kwargs
    assert kwargs["memoryId"] == "abc123"
    assert kwargs["namespace"] == "/strategies/userpref-abc123/actors/alice@example.com/"


def test_profile_includes_multiple_preferences_as_bulleted_lines() -> None:
    client, _ = _client_with_records(
        "uses bun over npm",
        "writes Go with gofumpt",
        "prefers ruff for Python",
    )
    cfg = _config_with_pref_strategy()
    result = profile(actor_id="alice@example.com", strategies=PREF_STRATEGIES, client=client)
    block, ids = result.block, result.ids

    assert block is not None
    for pref in ("uses bun over npm", "writes Go with gofumpt", "prefers ruff for Python"):
        assert f"- {pref}" in block
    assert ids == ["rec-0", "rec-1", "rec-2"]


def test_namespace_uses_actor_id_and_strategy_id_with_trailing_slash() -> None:
    client, fake = _client_with_records("anything")
    cfg = _config_with_pref_strategy(strategy_id="userpref-xyz789")

    profile(actor_id="bob@example.com", strategies=StrategyMap(preferences="userpref-xyz789"), client=client)

    ns = fake.list_memory_records.call_args.kwargs["namespace"]
    assert ns == "/strategies/userpref-xyz789/actors/bob@example.com/"
    assert ns.endswith("/")  # AgentCore prefix-collision invariant


# --- edge cases -----------------------------------------------------------


def test_profile_returns_none_when_no_preferences_strategy_configured(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Config(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123:memory/m1",
        aws_region="us-west-2",
        strategies=StrategiesConfig(),  # preferences=None
    )
    fake = MagicMock()
    client = AgentCoreClient(cfg, boto_client=fake)

    with caplog.at_level(logging.WARNING):
        block = profile(actor_id="alice", strategies=EMPTY_STRATEGIES, client=client).block

    assert block is None
    fake.list_memory_records.assert_not_called()
    assert any(
        "no preferences strategy configured" in rec.message
        for rec in caplog.records
    )


def test_profile_returns_none_when_namespace_is_empty() -> None:
    fake = MagicMock()
    fake.list_memory_records.return_value = {"memoryRecordSummaries": [], "nextToken": None}
    cfg = _config_with_pref_strategy()
    client = AgentCoreClient(cfg, boto_client=fake)

    block = profile(actor_id="alice@example.com", strategies=PREF_STRATEGIES, client=client).block

    assert block is None


def test_profile_returns_none_when_records_have_only_empty_text() -> None:
    fake = MagicMock()
    fake.list_memory_records.return_value = {
        "memoryRecordSummaries": [_summary(""), _summary("   ")],
    }
    cfg = _config_with_pref_strategy()
    client = AgentCoreClient(cfg, boto_client=fake)

    block = profile(actor_id="alice@example.com", strategies=PREF_STRATEGIES, client=client).block

    assert block is None


def test_profile_fails_soft_on_retrieval_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = MagicMock()
    fake.list_memory_records.side_effect = RuntimeError("AccessDeniedException")
    cfg = _config_with_pref_strategy()
    client = AgentCoreClient(cfg, boto_client=fake)

    with caplog.at_level(logging.WARNING):
        block = profile(actor_id="alice@example.com", strategies=PREF_STRATEGIES, client=client).block

    assert block is None  # fail-soft, do NOT raise
    assert any(
        "profile retrieval failed" in rec.message for rec in caplog.records
    )


# --- status taxonomy (slice 14 / debug breadcrumb) ---------------------


def test_profile_result_status_no_strategy_when_strategies_empty() -> None:
    fake = MagicMock()
    cfg = _config_with_pref_strategy()
    client = AgentCoreClient(cfg, boto_client=fake)
    result = profile(
        actor_id="alice", strategies=EMPTY_STRATEGIES, client=client,
    )
    assert result.status == "no_strategy"
    assert result.block is None
    assert result.detail.get("actor_id") == "alice"


def test_profile_result_status_retrieval_failed_when_aws_raises() -> None:
    fake = MagicMock()
    fake.list_memory_records.side_effect = RuntimeError("AccessDeniedException")
    cfg = _config_with_pref_strategy()
    client = AgentCoreClient(cfg, boto_client=fake)
    result = profile(
        actor_id="alice@example.com", strategies=PREF_STRATEGIES, client=client,
    )
    assert result.status.startswith("retrieval_failed:")
    assert "RuntimeError" in result.status
    assert result.detail["strategy_id"] == "userpref-abc123"


def test_profile_result_status_empty_when_namespace_has_no_records() -> None:
    fake = MagicMock()
    fake.list_memory_records.return_value = {"memoryRecordSummaries": []}
    cfg = _config_with_pref_strategy()
    client = AgentCoreClient(cfg, boto_client=fake)
    result = profile(
        actor_id="alice@example.com", strategies=PREF_STRATEGIES, client=client,
    )
    assert result.status == "empty"
    assert result.detail["strategy_id"] == "userpref-abc123"
    assert "namespace" in result.detail


def test_profile_result_status_ok_with_record_count() -> None:
    client, _ = _client_with_records("a", "b", "c")
    result = profile(
        actor_id="alice@example.com", strategies=PREF_STRATEGIES, client=client,
    )
    assert result.status == "ok:3"
    assert result.block is not None
    assert len(result.ids) == 3


def test_profile_result_detail_carries_namespace_and_actor() -> None:
    client, _ = _client_with_records("anything")
    result = profile(
        actor_id="alice@example.com", strategies=PREF_STRATEGIES, client=client,
    )
    assert result.detail["actor_id"] == "alice@example.com"
    assert result.detail["strategy_id"] == "userpref-abc123"
    assert result.detail["namespace"] == "/strategies/userpref-abc123/actors/alice@example.com/"


# --- token budget ---------------------------------------------------------


def test_profile_truncates_long_preference_list_to_budget() -> None:
    long_pref = "x" * 600  # well over a single-pref share of the budget
    client, _ = _client_with_records(long_pref, long_pref, long_pref, long_pref)
    cfg = _config_with_pref_strategy()

    block = profile(
        actor_id="alice@example.com",
        strategies=PREF_STRATEGIES,
        client=client,
        char_budget=1500,
    ).block

    assert block is not None
    # Three full preferences fit (600*3 = 1800 > 1500); first one always fits.
    # Whatever the cut, the block must respect the budget within tolerance
    # (allow header/footer overhead).
    body_chars = sum(len(line) for line in block.split("\n"))
    assert body_chars <= 1500 + 200  # tags + bullets


def test_profile_keeps_first_preference_even_if_oversized() -> None:
    huge = "x" * 5000
    client, _ = _client_with_records(huge)
    cfg = _config_with_pref_strategy()

    block = profile(
        actor_id="alice@example.com",
        strategies=PREF_STRATEGIES,
        client=client,
        char_budget=100,  # smaller than the single record
    ).block

    # Slice spec: fail-closed on empty is `None`. We choose to keep the first
    # record even when oversized — better to inject something than nothing.
    assert block is not None
    assert "x" * 100 in block


def test_default_budget_constant_matches_spec() -> None:
    # Sanity: the default is the ~400-token (4 chars/token proxy) value
    # called out in CONTEXT.md and ADR-0002.
    assert DEFAULT_PROFILE_CHAR_BUDGET == 1600


# --- session_start hook integration ---------------------------------------


CLAUDE_CODE_SESSION_START = {
    "session_id": "claude-code-sess-abc123",
    "transcript_path": "/tmp/transcript.json",
    "cwd": "/Users/alice/projects/acme",
    "hook_event_name": "SessionStart",
    "source": "startup",
}


def test_session_start_emits_profile_block_to_stdout(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies
) -> None:
    """End-to-end through the SessionStart hook with a profile pre-seeded."""
    stub_strategies(preferences="userpref-abc123")

    fake_boto_client.list_memory_records.return_value = {
        "memoryRecordSummaries": [_summary("uses bun over npm")],
    }

    stdin = io.StringIO(json.dumps(CLAUDE_CODE_SESSION_START))
    stdout = io.StringIO()

    from agent_memory.hooks.session_start import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        rc = run(stdin=stdin, stdout=stdout)

    assert rc == 0
    out = stdout.getvalue()
    assert '<remembered source="profile">' in out
    assert "- uses bun over npm" in out


def test_cursor_session_start_wraps_profile_block_in_json(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies
) -> None:
    """Cursor parses hook stdout as JSON; raw <remembered> blocks fail."""
    stub_strategies(preferences="userpref-abc123")
    fake_boto_client.list_memory_records.return_value = {
        "memoryRecordSummaries": [_summary("uses bun over npm")],
    }

    fixture = load_hook_fixture("cursor", "session_start")
    stdin = io.StringIO(json.dumps(fixture))
    stdout = io.StringIO()

    from agent_memory.hooks.session_start import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        rc = run(stdin=stdin, stdout=stdout)

    assert rc == 0
    payload = json.loads(stdout.getvalue())
    assert "additional_context" in payload
    assert '<remembered source="profile">' in payload["additional_context"]
    assert "- uses bun over npm" in payload["additional_context"]


def test_cursor_user_prompt_submit_does_not_emit_raw_remembered_block(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies
) -> None:
    """Cursor beforeSubmitPrompt has no additional_context field."""
    stub_strategies(semantic="semantic-def456")
    fake_boto_client.retrieve_memory_records.return_value = {
        "memoryRecordSummaries": [
            {
                "memoryRecordId": "mem-1",
                "content": {"text": "auth uses JWT via AcmeAuth"},
                "namespaces": [],
                "metadata": {},
                "score": 0.95,
            }
        ],
    }

    fixture = load_hook_fixture("cursor", "user_prompt_submit")
    stdin = io.StringIO(json.dumps(fixture))
    stdout = io.StringIO()
    stderr = io.StringIO()

    from agent_memory.hooks.user_prompt_submit import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        rc = run(stdin=stdin, stdout=stdout, stderr=stderr)

    assert rc == 0
    payload = json.loads(stdout.getvalue())
    assert payload == {"continue": True}
    assert "<remembered" not in stdout.getvalue()
    assert "cannot inject topical memory" in stderr.getvalue()


def test_session_start_emits_nothing_when_no_strategy_configured(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies
) -> None:
    """No strategies discovered or pinned → no injection."""
    # stub_strategies default = empty StrategyMap
    stdin = io.StringIO(json.dumps(CLAUDE_CODE_SESSION_START))
    stdout = io.StringIO()

    from agent_memory.hooks.session_start import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        rc = run(stdin=stdin, stdout=stdout)

    assert rc == 0
    assert stdout.getvalue() == ""
    fake_boto_client.list_memory_records.assert_not_called()


# --- debug breadcrumb (slice 14 follow-up) ------------------------------


def test_session_start_emits_no_debug_comment_by_default(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without AGENT_MEMORY_DEBUG, stdout is unchanged from slice 05/06."""
    monkeypatch.delenv("AGENT_MEMORY_DEBUG", raising=False)
    stub_strategies(preferences="userpref-abc123")
    fake_boto_client.list_memory_records.return_value = {
        "memoryRecordSummaries": [_summary("uses bun over npm", record_id="m-1")],
    }
    stdin = io.StringIO(json.dumps(CLAUDE_CODE_SESSION_START))
    stdout = io.StringIO()

    from agent_memory.hooks.session_start import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        run(stdin=stdin, stdout=stdout)

    out = stdout.getvalue()
    assert "agent-memory profile:" not in out  # no debug line
    assert '<remembered source="profile">' in out


def test_session_start_emits_debug_comment_when_env_var_set(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With AGENT_MEMORY_DEBUG=1, a status comment line precedes any block."""
    monkeypatch.setenv("AGENT_MEMORY_DEBUG", "1")
    stub_strategies(preferences="userpref-abc123")
    fake_boto_client.list_memory_records.return_value = {
        "memoryRecordSummaries": [_summary("uses bun over npm", record_id="m-1")],
    }
    stdin = io.StringIO(json.dumps(CLAUDE_CODE_SESSION_START))
    stdout = io.StringIO()

    from agent_memory.hooks.session_start import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        run(stdin=stdin, stdout=stdout)

    out = stdout.getvalue()
    first_line = out.splitlines()[0]
    assert first_line.startswith("<!-- agent-memory profile: status=ok:1")
    assert "strategy_id=userpref-abc123" in first_line
    assert "actor_id=alice@example.com" in first_line
    assert '<remembered source="profile">' in out


def test_session_start_debug_comment_when_no_strategy(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No strategy configured → no <remembered> block, but debug surfaces it."""
    monkeypatch.setenv("AGENT_MEMORY_DEBUG", "1")
    # stub_strategies default = empty StrategyMap
    stdin = io.StringIO(json.dumps(CLAUDE_CODE_SESSION_START))
    stdout = io.StringIO()

    from agent_memory.hooks.session_start import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        run(stdin=stdin, stdout=stdout)

    out = stdout.getvalue()
    assert "status=no_strategy" in out
    assert '<remembered source="profile">' not in out


def test_session_start_debug_comment_when_namespace_empty(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Strategy configured but no records yet → status=empty visible in debug."""
    monkeypatch.setenv("AGENT_MEMORY_DEBUG", "1")
    stub_strategies(preferences="userpref-abc123")
    fake_boto_client.list_memory_records.return_value = {"memoryRecordSummaries": []}
    stdin = io.StringIO(json.dumps(CLAUDE_CODE_SESSION_START))
    stdout = io.StringIO()

    from agent_memory.hooks.session_start import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        run(stdin=stdin, stdout=stdout)

    out = stdout.getvalue()
    assert "status=empty" in out
    assert "strategy_id=userpref-abc123" in out


def test_session_start_debug_comment_when_retrieval_fails(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_MEMORY_DEBUG", "1")
    stub_strategies(preferences="userpref-abc123")
    fake_boto_client.list_memory_records.side_effect = RuntimeError("AccessDenied")
    stdin = io.StringIO(json.dumps(CLAUDE_CODE_SESSION_START))
    stdout = io.StringIO()

    from agent_memory.hooks.session_start import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        run(stdin=stdin, stdout=stdout)

    out = stdout.getvalue()
    assert "status=retrieval_failed:RuntimeError" in out


def test_session_start_persists_profile_memory_ids_to_session_state(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies
) -> None:
    """The IDs of memories injected at SessionStart are written to the
    per-harness session state file for slice-06 dedup."""
    stub_strategies(preferences="userpref-abc123")
    fake_boto_client.list_memory_records.return_value = {
        "memoryRecordSummaries": [
            _summary("uses bun", record_id="mem-1"),
            _summary("uses ruff", record_id="mem-2"),
        ],
    }
    stdin = io.StringIO(json.dumps(CLAUDE_CODE_SESSION_START))
    stdout = io.StringIO()

    from agent_memory.hooks.session_start import run
    from agent_memory.tenancy import get_profile_memory_ids

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        rc = run(stdin=stdin, stdout=stdout)

    assert rc == 0
    persisted = get_profile_memory_ids()
    assert persisted == ["mem-1", "mem-2"]


# --- topical (slice 06) ---------------------------------------------------


def _config_with_semantic_strategy(
    *,
    preferences: str | None = None,
    semantic: str = "semantic-def456",
) -> Config:
    return Config(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123456789012:memory/abc123",
        aws_region="us-west-2",
        actor_id="alice@example.com",
        project_id="acme/repo",
        strategies=StrategiesConfig(preferences=preferences, semantic=semantic),
    )


def _client_with_retrieve_records(*records: tuple[str, str]) -> tuple[AgentCoreClient, MagicMock]:
    """records = list of (record_id, text)."""
    fake = MagicMock()
    fake.retrieve_memory_records.return_value = {
        "memoryRecordSummaries": [
            {
                "memoryRecordId": rid,
                "content": {"text": text},
                "namespaces": [],
                "metadata": {},
                "score": 0.9,
            }
            for rid, text in records
        ],
    }
    cfg = _config_with_semantic_strategy()
    return AgentCoreClient(cfg, boto_client=fake), fake


def test_topical_returns_block_with_top_k_matches() -> None:
    client, fake = _client_with_retrieve_records(
        ("mem-a", "auth flows through service AcmeAuth"),
        ("mem-b", "JWT rotation handled by AcmeAuth nightly"),
    )
    cfg = _config_with_semantic_strategy()

    block = topical(
        actor_id="alice@example.com",
        project_id="acme/repo",
        prompt="how does auth work here?",
        strategies=SEMANTIC_STRATEGIES,
        client=client,
    )

    assert block is not None
    assert block.startswith('<remembered source="topical">')
    assert "AcmeAuth" in block
    fake.retrieve_memory_records.assert_called_once()


def test_topical_namespace_is_actor_scoped_and_ignores_project() -> None:
    """AgentCore strategy templates only know `actorId`/`strategyId`/`sessionId`;
    `projectId` isn't a substitutable variable. Project-level isolation lives
    in the audit stream and (future) metadata filters, not in the strategy
    namespace."""
    client, fake = _client_with_retrieve_records(("mem-a", "anything"))

    topical(
        actor_id="bob@example.com",
        project_id="otherorg/otherrepo",
        prompt="hi",
        strategies=StrategyMap(semantic="semantic-xyz999"),
        client=client,
    )

    ns = fake.retrieve_memory_records.call_args.kwargs["namespace"]
    assert ns == "/strategies/semantic-xyz999/actors/bob@example.com/"
    assert ns.endswith("/")


def test_topical_uses_searchquery_and_topk_in_search_criteria() -> None:
    client, fake = _client_with_retrieve_records(("m", "x"))
    cfg = _config_with_semantic_strategy()

    topical(
        actor_id="alice@example.com",
        project_id="acme/repo",
        prompt="what's the auth pattern?",
        strategies=SEMANTIC_STRATEGIES,
        client=client,
        top_k=5,
    )

    sc = fake.retrieve_memory_records.call_args.kwargs["searchCriteria"]
    assert sc["searchQuery"] == "what's the auth pattern?"
    assert sc["topK"] == 5


def test_topical_default_top_k_is_3() -> None:
    assert DEFAULT_TOPICAL_TOP_K == 3


def test_topical_returns_none_when_no_semantic_strategy_configured(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Config(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123:memory/m1",
        aws_region="us-west-2",
        strategies=StrategiesConfig(),  # semantic=None
    )
    fake = MagicMock()
    client = AgentCoreClient(cfg, boto_client=fake)

    with caplog.at_level(logging.WARNING):
        block = topical(
            actor_id="alice", project_id="p",
            prompt="hi", strategies=EMPTY_STRATEGIES, client=client,
        )

    assert block is None
    fake.retrieve_memory_records.assert_not_called()
    assert any(
        "no semantic strategy configured" in rec.message for rec in caplog.records
    )


def test_topical_returns_none_when_prompt_empty() -> None:
    client, fake = _client_with_retrieve_records(("m", "x"))
    cfg = _config_with_semantic_strategy()

    assert topical(
        actor_id="alice@example.com", project_id="acme/repo",
        prompt="", strategies=SEMANTIC_STRATEGIES, client=client,
    ) is None
    assert topical(
        actor_id="alice@example.com", project_id="acme/repo",
        prompt="   ", strategies=SEMANTIC_STRATEGIES, client=client,
    ) is None
    fake.retrieve_memory_records.assert_not_called()


def test_topical_returns_none_when_no_records_match() -> None:
    fake = MagicMock()
    fake.retrieve_memory_records.return_value = {"memoryRecordSummaries": []}
    cfg = _config_with_semantic_strategy()
    client = AgentCoreClient(cfg, boto_client=fake)

    block = topical(
        actor_id="alice@example.com", project_id="acme/repo",
        prompt="anything", strategies=SEMANTIC_STRATEGIES, client=client,
    )

    assert block is None


def test_topical_excludes_dedup_ids_from_block() -> None:
    client, _ = _client_with_retrieve_records(
        ("mem-shown-already", "this preference was injected at SessionStart"),
        ("mem-fresh", "this is a new topical match"),
    )
    cfg = _config_with_semantic_strategy()

    block = topical(
        actor_id="alice@example.com", project_id="acme/repo",
        prompt="anything", strategies=SEMANTIC_STRATEGIES, client=client,
        excluded_ids=["mem-shown-already"],
    )

    assert block is not None
    assert "this is a new topical match" in block
    assert "this preference was injected at SessionStart" not in block


def test_topical_returns_none_when_all_records_excluded() -> None:
    client, _ = _client_with_retrieve_records(
        ("mem-1", "one"), ("mem-2", "two"),
    )
    cfg = _config_with_semantic_strategy()

    block = topical(
        actor_id="alice@example.com", project_id="acme/repo",
        prompt="anything", strategies=SEMANTIC_STRATEGIES, client=client,
        excluded_ids=["mem-1", "mem-2"],
    )

    assert block is None


def test_topical_applies_pre_inject_redaction() -> None:
    """A memory containing a leaked secret gets redacted at injection time."""
    client, _ = _client_with_retrieve_records(
        ("mem-1", "set GITHUB_TOKEN=ghp_aaaaaaaaaaaaaaaaaaaa1234567890ABCD before push"),
    )
    cfg = _config_with_semantic_strategy()

    block = topical(
        actor_id="alice@example.com", project_id="acme/repo",
        prompt="anything", strategies=SEMANTIC_STRATEGIES, client=client,
    )

    assert block is not None
    assert "ghp_" not in block
    assert "<REDACTED:github_pat>" in block


def test_topical_fails_soft_on_retrieval_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = MagicMock()
    fake.retrieve_memory_records.side_effect = RuntimeError("ThrottlingException")
    cfg = _config_with_semantic_strategy()
    client = AgentCoreClient(cfg, boto_client=fake)

    with caplog.at_level(logging.WARNING):
        block = topical(
            actor_id="alice@example.com", project_id="acme/repo",
            prompt="anything", strategies=SEMANTIC_STRATEGIES, client=client,
        )

    assert block is None
    assert any(
        "topical retrieval failed" in rec.message for rec in caplog.records
    )


def test_topical_default_budget_constant_matches_spec() -> None:
    assert DEFAULT_TOPICAL_CHAR_BUDGET == 4800


# --- user_prompt_submit hook integration (slice 06) -----------------------


CLAUDE_CODE_USER_PROMPT_SUBMIT = {
    "session_id": "claude-code-sess-abc123",
    "transcript_path": "/tmp/transcript.json",
    "cwd": "/Users/alice/projects/acme",
    "hook_event_name": "UserPromptSubmit",
    "prompt": "how do I configure auth?",
}


def test_user_prompt_submit_emits_topical_block(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies
) -> None:
    stub_strategies(semantic="semantic-def456")
    fake_boto_client.retrieve_memory_records.return_value = {
        "memoryRecordSummaries": [
            {
                "memoryRecordId": "mem-1",
                "content": {"text": "auth uses JWT via AcmeAuth"},
                "namespaces": [],
                "metadata": {},
                "score": 0.95,
            }
        ],
    }

    stdin = io.StringIO(json.dumps(CLAUDE_CODE_USER_PROMPT_SUBMIT))
    stdout = io.StringIO()

    from agent_memory.hooks.user_prompt_submit import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        rc = run(stdin=stdin, stdout=stdout)

    assert rc == 0
    out = stdout.getvalue()
    assert '<remembered source="topical">' in out
    assert "JWT via AcmeAuth" in out


def test_user_prompt_submit_dedups_against_session_state(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies
) -> None:
    """A memory ID already shown at SessionStart is excluded from topical
    even if it would otherwise match the prompt."""
    stub_strategies(semantic="semantic-def456")

    # Pre-populate session state with the ID we want to exclude.
    from agent_memory.tenancy import set_profile_memory_ids
    set_profile_memory_ids(["mem-already-shown"])

    fake_boto_client.retrieve_memory_records.return_value = {
        "memoryRecordSummaries": [
            {
                "memoryRecordId": "mem-already-shown",
                "content": {"text": "prefers `bun` over `npm`"},
                "namespaces": [], "metadata": {}, "score": 0.9,
            },
            {
                "memoryRecordId": "mem-fresh",
                "content": {"text": "auth runs through AcmeAuth"},
                "namespaces": [], "metadata": {}, "score": 0.85,
            },
        ],
    }

    stdin = io.StringIO(json.dumps(CLAUDE_CODE_USER_PROMPT_SUBMIT))
    stdout = io.StringIO()

    from agent_memory.hooks.user_prompt_submit import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        rc = run(stdin=stdin, stdout=stdout)

    assert rc == 0
    out = stdout.getvalue()
    assert "auth runs through AcmeAuth" in out
    assert "prefers `bun` over `npm`" not in out


def test_user_prompt_submit_emits_nothing_when_no_semantic_strategy(
    fake_boto_client: MagicMock, write_config: Path, stub_strategies
) -> None:
    stdin = io.StringIO(json.dumps(CLAUDE_CODE_USER_PROMPT_SUBMIT))
    stdout = io.StringIO()

    from agent_memory.hooks.user_prompt_submit import run

    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        rc = run(stdin=stdin, stdout=stdout)

    assert rc == 0
    assert stdout.getvalue() == ""
    fake_boto_client.retrieve_memory_records.assert_not_called()
