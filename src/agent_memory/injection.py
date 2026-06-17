"""Memory injection — read Postgres, format, hand to the harness.

`profile()` builds SessionStart's `<remembered source="profile">` block from the
actor's stored *preference* memories (an exact list, no vector search).
`topical()` builds UserPromptSubmit's `<remembered source="topical">` block by
embedding the prompt and pgvector-searching the actor's *semantic* memories.

Both re-run redaction defensively before emitting (a secret that escaped
pre-write redaction must not re-leak at injection) and fail soft — a read or
embed error skips injection rather than breaking the session.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from typing import Any, Iterable

from agent_memory.backend.types import MemoryRecord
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

    `status` disambiguates the ways a session-start ends with no block:
      - ``"retrieval_failed:…"`` — the DB read raised
      - ``"empty"``              — read ok, no preference memories
      - ``"ok:<n>"``             — n records included in the block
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
    client: Any,
    char_budget: int = DEFAULT_PROFILE_CHAR_BUDGET,
) -> ProfileResult:
    """Build the SessionStart profile block from the actor's preferences."""
    detail: dict[str, Any] = {"actor_id": actor_id}
    try:
        records = client.list_memories(
            actor_id=actor_id, type="preference", limit=20
        )
    except Exception as exc:  # fail-soft
        log.warning(
            "agent-memory: profile retrieval failed (%s); skipping injection.", exc
        )
        return ProfileResult(
            block=None, ids=[], status=f"retrieval_failed:{type(exc).__name__}",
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
    return ProfileResult(block=block, ids=ids, status=f"ok:{len(body_lines)}", detail=detail)


# ---------------------------------------------------------------------------
# Topical (UserPromptSubmit)
# ---------------------------------------------------------------------------


def topical(
    *,
    actor_id: str,
    project_id: str,
    prompt: str,
    client: Any,
    excluded_ids: Iterable[str] = (),
    char_budget: int = DEFAULT_TOPICAL_CHAR_BUDGET,
    top_k: int = DEFAULT_TOPICAL_TOP_K,
) -> str | None:
    """Build the UserPromptSubmit topical block via the memory service's search.

    The service embeds the prompt and runs the pgvector query. Returns None
    when: the prompt is empty, the service errors, all matches were already
    shown in the profile, or all matches were empty after redaction +
    truncation. Every failure is fail-soft.
    """
    if not prompt or not prompt.strip():
        return None

    try:
        records = client.search_memories(
            actor_id=actor_id,
            query=prompt,
            type="semantic",
            project_id=project_id,
            top_k=top_k,
        )
    except Exception as exc:  # fail-soft — service slow/down
        log.warning("agent-memory: topical retrieval failed (%s); skipping injection.", exc)
        return None

    excluded = set(excluded_ids)
    deduped = [r for r in records if r.record_id and r.record_id not in excluded]
    if not deduped:
        return None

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


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _apply_inline_redaction(record: MemoryRecord) -> MemoryRecord:
    if not record.text:
        return record
    scrubbed, _counts = apply_scrubbers(record.text, DEFAULT_SCRUBBERS)
    if scrubbed == record.text:
        return record
    return dataclasses.replace(record, text=scrubbed)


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
