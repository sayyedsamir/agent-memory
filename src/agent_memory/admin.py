"""Admin CLI implementations.

  - `status` — spool stats + Postgres reachability
  - `audit`  — query the `events` table by actor/project[/session] + time window

Logic lives here so tests can drive it with a fake/real client; `cli.py` is a
thin argv wrapper.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from agent_memory.backend.namespace import EventFilter
from agent_memory.config import Config
from agent_memory.spool.store import SpoolStats, SpoolStore


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StatusReport:
    spool: SpoolStats
    service_reachable: bool
    service_error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "spool": {
                "pending": self.spool.pending,
                "acked": self.spool.acked,
                "dead_lettered": self.spool.dead_lettered,
                "size_bytes": self.spool.size_bytes,
            },
            "service": {
                "reachable": self.service_reachable,
                "error": self.service_error,
            },
        }


def collect_status(
    config: Config,
    *,
    spool: SpoolStore | None = None,
    client: Any | None = None,
) -> StatusReport:
    spool_stats = spool.stats() if spool else SpoolStats(0, 0, 0, 0)

    owns_client = client is None
    try:
        if client is None:
            from agent_memory.backend.service_client import MemoryServiceClient

            client = MemoryServiceClient.from_config(config)
        reachable = client.ping()
        error = None if reachable else "memory service unreachable"
        return StatusReport(
            spool=spool_stats, service_reachable=reachable, service_error=error
        )
    except Exception as exc:
        return StatusReport(spool=spool_stats, service_reachable=False, service_error=str(exc))
    finally:
        if owns_client and client is not None:
            client.close()


def render_status_human(report: StatusReport) -> str:
    lines = [
        "agent-memory status:",
        "  spool:",
        f"    pending:        {report.spool.pending}",
        f"    acked:          {report.spool.acked}",
        f"    dead-lettered:  {report.spool.dead_lettered}",
        f"    size:           {report.spool.size_bytes} bytes",
        "  memory service:",
        f"    reachable:      {report.service_reachable}",
    ]
    if report.service_error:
        lines.append(f"    error:          {report.service_error}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------


_DURATION_RE = re.compile(r"^(\d+)([smhd])$")


def parse_duration(s: str) -> timedelta:
    """Parse a short duration like `30s`, `15m`, `24h`, `7d`."""
    m = _DURATION_RE.match(s.strip())
    if not m:
        raise ValueError(f"invalid duration: {s!r} (expected forms: 30s 15m 24h 7d)")
    n, unit = int(m.group(1)), m.group(2)
    return {
        "s": timedelta(seconds=n),
        "m": timedelta(minutes=n),
        "h": timedelta(hours=n),
        "d": timedelta(days=n),
    }[unit]


def query_audit(
    client: Any,
    *,
    actor: str | None,
    project: str | None,
    since: timedelta | None = None,
    limit: int = 100,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return audit events for actor/project within the time window.

    Time filtering is pushed into SQL (`event_ts >= cutoff`)."""
    since_dt = None
    if since is not None:
        since_dt = (now or datetime.now(timezone.utc)) - since
    return client.query_events(
        EventFilter(actor_id=actor, project_id=project),
        since=since_dt,
        limit=limit,
    )


def render_audit_human(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "(no records)"
    lines = []
    for r in rows:
        ts = r.get("event_ts", "?")
        etype = r.get("event_type", "")
        eid = r.get("event_id", "")
        lines.append(f"{ts}  {etype}  {eid}")
    return "\n".join(lines)


def render_audit_json(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "event_id": str(r.get("event_id")),
            "event_ts": str(r.get("event_ts")) if r.get("event_ts") else None,
            "event_type": r.get("event_type"),
            "actor_id": r.get("actor_id"),
            "project_id": r.get("project_id"),
            "session_id": str(r.get("session_id")) if r.get("session_id") else None,
            "payload": r.get("payload"),
            "metadata": r.get("metadata"),
        }
        for r in rows
    ]
