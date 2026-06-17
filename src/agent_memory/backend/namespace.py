"""Namespace parsing for the Postgres backend.

AgentCore addressed records by path strings. On Postgres, audit reads
(admin CLI, dashboard) still arrive as ``/audit/{actor}/{project}/{session}/``
path strings (exact or prefix); this module maps them to structured filters
over the ``events`` table so the path-string contract is honoured at the
boundary and the SQL layer works in plain columns.

The old ``/strategies/{id}/actors/{actor}/`` memory namespaces are NOT parsed
here — they encoded a strategy id that has no Postgres analog. Memory reads use
the structured `PostgresClient.list_memories` / `search_memories` methods with
an explicit ``type`` instead.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class EventFilter:
    """Structured filter over the events table. Any None field is unconstrained."""

    actor_id: Optional[str] = None
    project_id: Optional[str] = None
    session_id: Optional[str] = None


def parse_audit_namespace(path: str) -> EventFilter:
    """Parse ``/audit/{actor}/{project}/{session}/`` and its prefixes.

    Accepts any prefix depth:
      ``/audit/``                                  -> all
      ``/audit/{actor}/``                          -> actor
      ``/audit/{actor}/{project}/``                -> actor + project
      ``/audit/{actor}/{project}/{session}/``      -> actor + project + session
    Trailing/leading slashes are tolerated.
    """
    parts = [p for p in path.strip("/").split("/") if p != ""]
    if not parts or parts[0] != "audit":
        raise ValueError(f"not an audit namespace: {path!r}")
    rest = parts[1:]
    return EventFilter(
        actor_id=rest[0] if len(rest) >= 1 else None,
        project_id=rest[1] if len(rest) >= 2 else None,
        session_id=rest[2] if len(rest) >= 3 else None,
    )
