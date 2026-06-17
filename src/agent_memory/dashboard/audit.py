"""Audit record parsing and session grouping for the dashboard."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

# Single hook-only audit rows (orphaned pre/post tool) add noise to session lists.
_HOOK_ONLY_TYPES = frozenset({"pre_tool", "post_tool"})


@dataclass(frozen=True)
class AuditEventView:
    memory_id: str
    event_id: str | None
    session_id: str
    event_type: str
    timestamp: str | None
    harness: str | None
    summary: str
    payload: dict[str, Any] | None
    raw_truncated: bool


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    event_count: int
    first_at: str | None
    last_at: str | None
    harness: str | None
    event_types: list[str]
    preview: str
    is_noise: bool


def parse_audit_record(row: dict[str, Any]) -> AuditEventView:
    """Turn a Postgres `events` row dict into a dashboard-friendly event view.

    Rows come from `PostgresClient.query_events`: keys event_id, actor_id,
    project_id, session_id, event_type, event_ts, payload, metadata.
    """
    payload = row.get("payload") or {}
    metadata = row.get("metadata") or {}
    event_type = str(row.get("event_type") or "unknown")
    session_id = str(row.get("session_id") or "")
    event_id = str(row.get("event_id")) if row.get("event_id") else None

    ts = row.get("event_ts")
    if isinstance(ts, datetime):
        timestamp: str | None = ts.isoformat()
    else:
        timestamp = str(ts) if ts else None

    harness = metadata.get("harness")
    if harness is not None:
        harness = str(harness)

    summary = _event_summary(event_type, payload, "")
    return AuditEventView(
        memory_id=event_id or "",
        event_id=event_id,
        session_id=session_id or "unknown",
        event_type=event_type,
        timestamp=timestamp,
        harness=harness,
        summary=summary,
        payload=payload if isinstance(payload, dict) else None,
        raw_truncated=False,
    )


def _event_summary(
    event_type: str, payload: dict[str, Any] | None, raw_text: str
) -> str:
    if payload:
        if event_type == "user_prompt":
            prompt = str(payload.get("prompt") or "")
            return _truncate(prompt, 120)
        if event_type in ("pre_tool", "post_tool"):
            tool = payload.get("tool_name") or payload.get("tool") or "tool"
            return f"{tool}"
        if event_type == "session_start":
            return str(payload.get("source") or "session start")
        if event_type == "stop":
            return "session stop"
    first = raw_text.splitlines()[0] if raw_text else ""
    return _truncate(first, 120)


def _truncate(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _session_preview(events: list[AuditEventView]) -> str:
    for event in events:
        if event.event_type == "user_prompt":
            return event.summary
    for event in events:
        if event.event_type not in _HOOK_ONLY_TYPES:
            return event.summary
    return events[0].summary if events else ""


def _is_noise_session(events: list[AuditEventView]) -> bool:
    """True for single-event sessions that are only a hook fire (no prompt/stop)."""
    if len(events) != 1:
        return False
    return events[0].event_type in _HOOK_ONLY_TYPES


def group_sessions(
    events: list[AuditEventView],
    *,
    hide_noise: bool = False,
    min_events: int = 1,
) -> list[SessionSummary]:
    by_session: dict[str, list[AuditEventView]] = {}
    for event in events:
        by_session.setdefault(event.session_id, []).append(event)

    summaries: list[SessionSummary] = []
    for session_id, session_events in by_session.items():
        timestamps = [e.timestamp for e in session_events if e.timestamp]
        types = sorted({e.event_type for e in session_events})
        harnesses = [e.harness for e in session_events if e.harness]
        summaries.append(
            SessionSummary(
                session_id=session_id,
                event_count=len(session_events),
                first_at=min(timestamps) if timestamps else None,
                last_at=max(timestamps) if timestamps else None,
                harness=harnesses[0] if harnesses else None,
                event_types=types,
                preview=_session_preview(session_events),
                is_noise=_is_noise_session(session_events),
            )
        )

    summaries.sort(key=lambda s: (s.event_count, s.last_at or ""), reverse=True)

    if hide_noise:
        summaries = [s for s in summaries if not s.is_noise]
    if min_events > 1:
        summaries = [s for s in summaries if s.event_count >= min_events]

    return summaries


def sort_events(events: list[AuditEventView]) -> list[AuditEventView]:
    return sorted(
        events,
        key=lambda e: e.timestamp or "",
    )


def audit_event_to_dict(event: AuditEventView) -> dict[str, Any]:
    return {
        "memory_id": event.memory_id,
        "event_id": event.event_id,
        "session_id": event.session_id,
        "event_type": event.event_type,
        "timestamp": event.timestamp,
        "harness": event.harness,
        "summary": event.summary,
        "payload": event.payload,
        "raw_truncated": event.raw_truncated,
    }


def session_summary_to_dict(session: SessionSummary) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "event_count": session.event_count,
        "first_at": session.first_at,
        "last_at": session.last_at,
        "harness": session.harness,
        "event_types": session.event_types,
        "preview": session.preview,
        "is_noise": session.is_noise,
    }
