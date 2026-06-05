"""Memory injection — read AgentCore, format, hand to the harness.

Slice 05 — `profile()` for SessionStart's `<remembered source="profile">` block.
Slice 06 — `topical()` for UserPromptSubmit's `<remembered source="topical">`
block. Topical includes a defense-in-depth pre-inject redaction re-pass and
dedup against the profile memories already shown earlier in the same session.

Slice 07 will replace the hardcoded namespace templates with strategy-based
discovery; for now the strategy IDs come from `config.toml` `[strategies]`.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from typing import Any, Iterable

from agent_memory.backend.agentcore import AgentCoreClient, MemoryRecord
from agent_memory.backend.strategies import StrategyMap
from agent_memory.redaction import DEFAULT_SCRUBBERS
from agent_memory.redaction.scrubbers import apply_scrubbers


log = logging.getLogger(__name__)


# Char-count proxies for the token budgets called out in CONTEXT.md.
DEFAULT_PROFILE_CHAR_BUDGET = 1600   # ~400 tokens at 4 chars/token
DEFAULT_TOPICAL_CHAR_BUDGET = 4800   # ~1200 tokens at 4 chars/token

DEFAULT_TOPICAL_TOP_K = 3


@dataclass(frozen=True)
class ProfileResult:
    """Result of a profile-injection call.

    The `status` field disambiguates the four ways a session-start can end up
    with no `<remembered>` block:

      - ``"no_strategy"``       — no preferences strategy configured/discovered
      - ``"retrieval_failed:…"`` — AgentCore retrieval raised
      - ``"empty"``             — strategy exists, retrieval ok, no records
      - ``"ok:<n>"``            — n records included in the block

    Lets the hook layer surface a debug breadcrumb in `AGENT_MEMORY_DEBUG=1`
    mode so users can tell "agent-memory ran but had nothing to inject"
    apart from "agent-memory silently broken".
    """

    block: str | None
    ids: list[str]
    status: str
    detail: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Profile (SessionStart)
# ---------------------------------------------------------------------------


def profile(
    *,
    actor_id: str,
    strategies: StrategyMap,
    client: AgentCoreClient,
    char_budget: int = DEFAULT_PROFILE_CHAR_BUDGET,
) -> ProfileResult:
    """Build the SessionStart profile block.

    Returns a `ProfileResult` with `(block, ids, status, detail)`. See
    `ProfileResult` for the status taxonomy. The SessionStart hook reads
    `status`/`detail` to emit a debug breadcrumb under `AGENT_MEMORY_DEBUG=1`,
    and persists `ids` to per-harness session state so UserPromptSubmit
    topical retrieval can dedup against it.
    """
    detail: dict[str, Any] = {"actor_id": actor_id}
    strategy_id = strategies.preferences
    if not strategy_id:
        log.warning(
            "agent-memory: no preferences strategy configured — set "
            "[strategies] preferences = '<id>' in config.toml. Skipping "
            "profile injection."
        )
        return ProfileResult(block=None, ids=[], status="no_strategy", detail=detail)

    detail["strategy_id"] = strategy_id
    namespace = _profile_namespace(strategy_id, actor_id)
    detail["namespace"] = namespace

    try:
        records = client.list_memory_records(namespace=namespace, max_results=20)
    except Exception as exc:  # fail-soft
        log.warning(
            "agent-memory: profile retrieval failed (%s); skipping injection.", exc
        )
        return ProfileResult(
            block=None,
            ids=[],
            status=f"retrieval_failed:{type(exc).__name__}",
            detail=detail,
        )

    if not records:
        return ProfileResult(block=None, ids=[], status="empty", detail=detail)

    selected = _truncate_to_budget(records, char_budget)
    body_lines = [f"- {r.text}" for r in selected if r.text and r.text.strip()]
    if not body_lines:
        return ProfileResult(block=None, ids=[], status="empty", detail=detail)

    block = (
        '<remembered source="profile">\n'
        + "\n".join(body_lines)
        + "\n</remembered>"
    )
    ids = [r.record_id for r in selected if r.record_id]
    return ProfileResult(
        block=block,
        ids=ids,
        status=f"ok:{len(body_lines)}",
        detail=detail,
    )


def _profile_namespace(strategy_id: str, actor_id: str) -> str:
    """Match the namespace AgentCore expands by default for built-in strategies:
    `/strategies/{memoryStrategyId}/actors/{actorId}/` (plural). Verified
    against `GetMemory` output during slice-14 e2e."""
    return f"/strategies/{strategy_id}/actors/{actor_id}/"


# ---------------------------------------------------------------------------
# Topical (UserPromptSubmit)
# ---------------------------------------------------------------------------


def topical(
    *,
    actor_id: str,
    project_id: str,
    prompt: str,
    strategies: StrategyMap,
    client: AgentCoreClient,
    excluded_ids: Iterable[str] = (),
    char_budget: int = DEFAULT_TOPICAL_CHAR_BUDGET,
    top_k: int = DEFAULT_TOPICAL_TOP_K,
) -> str | None:
    """Build the UserPromptSubmit topical block via semantic search.

    Returns None when:
      - no semantic strategy is configured,
      - the prompt is empty,
      - retrieval errors,
      - all matches were already shown in the SessionStart profile,
      - all matches were empty after redaction + truncation.
    """
    strategy_id = strategies.semantic
    if not strategy_id:
        log.warning(
            "agent-memory: no semantic strategy configured — set "
            "[strategies] semantic = '<id>' in config.toml. Skipping "
            "topical injection."
        )
        return None

    if not prompt or not prompt.strip():
        return None

    namespace = _semantic_namespace(strategy_id, actor_id, project_id)
    try:
        records = client.retrieve_memory_records(
            namespace=namespace, query=prompt, top_k=top_k,
        )
    except Exception as exc:  # fail-soft
        log.warning(
            "agent-memory: topical retrieval failed (%s); skipping injection.", exc
        )
        return None

    excluded = set(excluded_ids)
    deduped = [r for r in records if r.record_id and r.record_id not in excluded]
    if not deduped:
        return None

    # Defense-in-depth: pass each retrieved memory through the scrubber chain
    # before emitting. A secret that escaped pre-write redaction does not get
    # re-leaked at injection time.
    redacted = [_apply_inline_redaction(r) for r in deduped]

    selected = _truncate_to_budget(redacted, char_budget)
    body_lines = [f"- {r.text}" for r in selected if r.text and r.text.strip()]
    if not body_lines:
        return None

    return (
        '<remembered source="topical">\n'
        + "\n".join(body_lines)
        + "\n</remembered>"
    )


def _semantic_namespace(strategy_id: str, actor_id: str, project_id: str) -> str:
    """AgentCore's template-variable substitution only knows about
    `actorId`/`strategyId`/`sessionId` — `projectId` is ignored. Project-level
    isolation lives in the audit stream and in retrieval-time metadata
    filters; the strategy namespace is actor-scoped only."""
    del project_id  # unused at the strategy level (see docstring)
    return f"/strategies/{strategy_id}/actors/{actor_id}/"


def _apply_inline_redaction(record: MemoryRecord) -> MemoryRecord:
    if not record.text:
        return record
    scrubbed, _counts = apply_scrubbers(record.text, DEFAULT_SCRUBBERS)
    if scrubbed == record.text:
        return record
    return dataclasses.replace(record, text=scrubbed)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _truncate_to_budget(
    records: Iterable[MemoryRecord], budget: int
) -> list[MemoryRecord]:
    """Greedily fit records into the budget. Always include the first record
    even when oversized — better to inject something than nothing."""
    out: list[MemoryRecord] = []
    total = 0
    for r in records:
        text_len = len(r.text or "")
        if out and total + text_len > budget:
            break
        out.append(r)
        total += text_len
    return out
