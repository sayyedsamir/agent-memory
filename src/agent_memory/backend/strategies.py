"""Strategy discovery against the configured AgentCore Memory.

Strategies are configured at the *control* plane (CreateMemory / UpdateMemory).
This module reads them via `bedrock-agentcore-control:GetMemory`, classifies each
configured strategy by its `type`, and produces a small `StrategyMap` keyed by
the three roles the adapter knows about (preferences, semantic, summary).

`config.toml` `[strategies]` overrides take precedence over discovered IDs:
operators can pin a specific strategy if they want, and otherwise the adapter
adapts to whatever the operator provisioned. Discovery failure (permission
denied, network error) fails-soft to an empty map — degrading gracefully is
better than crashing the hook.

No caching here. The hook subprocess lifetime is short and the adapter prefers
correctness ("operator changed a strategy → next hook picks it up") over a
~150ms control-plane round-trip per fire. If that becomes a real cost, slice 09's
long-running drainer is the natural place to add a persistent cache.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

import boto3

from agent_memory.config import Config


log = logging.getLogger(__name__)


# AgentCore strategy.type → role name we use across the adapter.
# "SUMMARIZATION" is AWS's name; we expose it as "summary" to match
# the human-readable role this strategy plays.
_TYPE_TO_ROLE: dict[str, str] = {
    "USER_PREFERENCE": "preferences",
    "SEMANTIC": "semantic",
    "SUMMARIZATION": "summary",
}


@dataclass(frozen=True)
class StrategyMap:
    """The IDs of the active strategies on the configured Memory, by role.

    A role is None when no strategy of that type is configured (or active).
    Callers that need a particular role must check None and degrade gracefully.
    """

    preferences: Optional[str] = None
    semantic: Optional[str] = None
    summary: Optional[str] = None

    @property
    def is_empty(self) -> bool:
        return not (self.preferences or self.semantic or self.summary)


def discover_strategies(
    config: Config, *, control_client: Any | None = None
) -> StrategyMap:
    """Return a `StrategyMap` for the configured Memory.

    Order of resolution per role:
      1. `config.strategies.<role>` if set (operator pinned).
      2. Discovered strategy of the matching type with status=ACTIVE.
      3. None.

    When all three roles are operator-pinned, GetMemory is skipped — the
    discovery round-trip would not change the result.
    """
    cfg = config.strategies
    if cfg.preferences and cfg.semantic and cfg.summary:
        return StrategyMap(
            preferences=cfg.preferences,
            semantic=cfg.semantic,
            summary=cfg.summary,
        )
    discovered = _discover_from_agentcore(config, control_client=control_client)
    return _merge_with_overrides(discovered, config)


def _discover_from_agentcore(
    config: Config, *, control_client: Any | None = None
) -> dict[str, str]:
    client = control_client or boto3.client(
        "bedrock-agentcore-control", region_name=config.aws_region
    )
    try:
        response = client.get_memory(memoryId=config.memory_id)
    except Exception as exc:  # fail-soft
        log.warning(
            "agent-memory: strategy discovery via GetMemory failed (%s); "
            "queries will fall back to config-pinned IDs only.",
            exc,
        )
        return {}

    strategies = (response.get("memory") or {}).get("strategies") or []
    out: dict[str, str] = {}
    for s in strategies:
        if s.get("status") and s["status"] != "ACTIVE":
            continue
        role = _TYPE_TO_ROLE.get(s.get("type", ""))
        if not role or role in out:
            continue  # first ACTIVE strategy of each role wins
        sid = s.get("strategyId")
        if isinstance(sid, str) and sid:
            out[role] = sid
    return out


def _merge_with_overrides(
    discovered: dict[str, str], config: Config
) -> StrategyMap:
    cfg = config.strategies
    return StrategyMap(
        preferences=cfg.preferences or discovered.get("preferences"),
        semantic=cfg.semantic or discovered.get("semantic"),
        summary=cfg.summary or discovered.get("summary"),
    )
