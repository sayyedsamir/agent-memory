"""Slice 07 — strategy discovery via bedrock-agentcore-control:GetMemory.

Tests use an injected MagicMock control client. No real AWS calls.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from agent_memory.backend.strategies import (
    StrategyMap,
    _discover_from_agentcore,
    _merge_with_overrides,
    discover_strategies,
)
from agent_memory.config import Config, StrategiesConfig


# --- helpers --------------------------------------------------------------


def _config(
    *,
    preferences: str | None = None,
    semantic: str | None = None,
    summary: str | None = None,
) -> Config:
    return Config(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123:memory/abc123",
        aws_region="us-west-2",
        strategies=StrategiesConfig(
            preferences=preferences, semantic=semantic, summary=summary,
        ),
    )


def _strategy(
    sid: str, type_: str, *, status: str = "ACTIVE"
) -> dict[str, Any]:
    return {"strategyId": sid, "type": type_, "status": status}


def _control_client_with(*strategies: dict[str, Any]) -> MagicMock:
    fake = MagicMock()
    fake.get_memory.return_value = {"memory": {"strategies": list(strategies)}}
    return fake


# --- discovery ------------------------------------------------------------


def test_discover_returns_all_three_roles_when_all_configured() -> None:
    fake = _control_client_with(
        _strategy("userpref-1", "USER_PREFERENCE"),
        _strategy("semantic-1", "SEMANTIC"),
        _strategy("summary-1", "SUMMARIZATION"),
    )

    sm = discover_strategies(_config(), control_client=fake)

    assert sm == StrategyMap(
        preferences="userpref-1", semantic="semantic-1", summary="summary-1",
    )
    fake.get_memory.assert_called_once_with(memoryId="abc123")


def test_discover_returns_only_configured_role() -> None:
    fake = _control_client_with(_strategy("semantic-only", "SEMANTIC"))

    sm = discover_strategies(_config(), control_client=fake)

    assert sm == StrategyMap(semantic="semantic-only")
    assert sm.preferences is None
    assert sm.summary is None


def test_discover_returns_empty_when_no_strategies_on_memory() -> None:
    fake = _control_client_with()

    sm = discover_strategies(_config(), control_client=fake)

    assert sm.is_empty


def test_discover_skips_inactive_strategies() -> None:
    fake = _control_client_with(
        _strategy("userpref-active", "USER_PREFERENCE", status="ACTIVE"),
        _strategy("userpref-creating", "USER_PREFERENCE", status="CREATING"),
        _strategy("semantic-failed", "SEMANTIC", status="FAILED"),
    )

    sm = discover_strategies(_config(), control_client=fake)

    assert sm.preferences == "userpref-active"
    assert sm.semantic is None  # the only SEMANTIC strategy was FAILED


def test_discover_skips_unknown_strategy_types() -> None:
    """CUSTOM and EPISODIC strategies don't map to any known role yet."""
    fake = _control_client_with(
        _strategy("custom-1", "CUSTOM"),
        _strategy("episodic-1", "EPISODIC"),
        _strategy("userpref-1", "USER_PREFERENCE"),
    )

    sm = discover_strategies(_config(), control_client=fake)

    assert sm == StrategyMap(preferences="userpref-1")


def test_discover_first_active_strategy_per_role_wins() -> None:
    """Two SEMANTIC strategies — first one in the list is used."""
    fake = _control_client_with(
        _strategy("semantic-first", "SEMANTIC"),
        _strategy("semantic-second", "SEMANTIC"),
    )

    sm = discover_strategies(_config(), control_client=fake)

    assert sm.semantic == "semantic-first"


def test_discover_fails_soft_when_get_memory_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = MagicMock()
    fake.get_memory.side_effect = RuntimeError("AccessDeniedException")

    with caplog.at_level(logging.WARNING):
        sm = discover_strategies(_config(), control_client=fake)

    assert sm.is_empty
    assert any(
        "strategy discovery via GetMemory failed" in rec.message
        for rec in caplog.records
    )


# --- override precedence --------------------------------------------------


def test_config_override_wins_over_discovery() -> None:
    fake = _control_client_with(_strategy("userpref-discovered", "USER_PREFERENCE"))

    sm = discover_strategies(
        _config(preferences="userpref-pinned"), control_client=fake
    )

    assert sm.preferences == "userpref-pinned"


def test_config_override_for_one_role_does_not_affect_others() -> None:
    fake = _control_client_with(
        _strategy("userpref-discovered", "USER_PREFERENCE"),
        _strategy("semantic-discovered", "SEMANTIC"),
    )

    sm = discover_strategies(
        _config(preferences="userpref-pinned"), control_client=fake
    )

    assert sm.preferences == "userpref-pinned"  # override
    assert sm.semantic == "semantic-discovered"  # discovery


def test_all_three_pinned_skips_get_memory_call() -> None:
    """Optimisation: full config pinning bypasses the control-plane round-trip."""
    fake = MagicMock()  # would be called if discover failed to short-circuit

    sm = discover_strategies(
        _config(
            preferences="p1",
            semantic="s1",
            summary="su1",
        ),
        control_client=fake,
    )

    assert sm == StrategyMap(preferences="p1", semantic="s1", summary="su1")
    fake.get_memory.assert_not_called()


# --- internals ------------------------------------------------------------


def test_merge_keeps_overrides_and_fills_with_discovered() -> None:
    discovered = {"preferences": "disc-pref", "semantic": "disc-sem"}
    config = _config(preferences="pinned-pref")

    sm = _merge_with_overrides(discovered, config)

    assert sm == StrategyMap(
        preferences="pinned-pref", semantic="disc-sem", summary=None,
    )


def test_strategy_map_is_empty_when_all_none() -> None:
    assert StrategyMap().is_empty
    assert not StrategyMap(preferences="x").is_empty
