"""Slice 13 — admin CLI implementations.

Three new commands beyond what slices 04 and 09 already shipped:

  - `status`             — spool stats + AgentCore reachability check
  - `audit`              — query the `/audit/{actor}/{project}/` namespace
  - `provision-memory`   — create an AgentCore Memory with the recommended
                            strategy trio (HITL: real AWS resource creation)

Logic lives here so tests can drive it directly with mocked boto clients;
`cli.py` is a thin argv-parsing wrapper.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3

from agent_memory.backend.agentcore import MAX_LIST_RESULTS, AgentCoreClient, MemoryRecord
from agent_memory.config import Config
from agent_memory.spool.store import SpoolStats, SpoolStore


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StatusReport:
    spool: SpoolStats
    agentcore_reachable: bool
    agentcore_principal: str | None
    agentcore_error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "spool": {
                "pending": self.spool.pending,
                "acked": self.spool.acked,
                "dead_lettered": self.spool.dead_lettered,
                "size_bytes": self.spool.size_bytes,
            },
            "agentcore": {
                "reachable": self.agentcore_reachable,
                "principal": self.agentcore_principal,
                "error": self.agentcore_error,
            },
        }


def collect_status(
    config: Config,
    *,
    spool: SpoolStore | None = None,
    sts_client: Any | None = None,
) -> StatusReport:
    spool_stats = spool.stats() if spool else SpoolStats(0, 0, 0, 0)

    sts = sts_client or boto3.client("sts", region_name=config.aws_region)
    try:
        ident = sts.get_caller_identity()
        principal = ident.get("Arn")
        return StatusReport(
            spool=spool_stats,
            agentcore_reachable=True,
            agentcore_principal=principal,
            agentcore_error=None,
        )
    except Exception as exc:
        return StatusReport(
            spool=spool_stats,
            agentcore_reachable=False,
            agentcore_principal=None,
            agentcore_error=str(exc),
        )


def render_status_human(report: StatusReport) -> str:
    lines = [
        "agent-memory status:",
        f"  spool:",
        f"    pending:        {report.spool.pending}",
        f"    acked:          {report.spool.acked}",
        f"    dead-lettered:  {report.spool.dead_lettered}",
        f"    size:           {report.spool.size_bytes} bytes",
        f"  agentcore:",
        f"    reachable:      {report.agentcore_reachable}",
    ]
    if report.agentcore_principal:
        lines.append(f"    principal:      {report.agentcore_principal}")
    if report.agentcore_error:
        lines.append(f"    error:          {report.agentcore_error}")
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


def audit_namespace_prefix(actor_id: str, project_id: str | None) -> str:
    """Build the `/audit/...` prefix. If `project_id` is None, returns the
    actor-wide prefix (`/audit/{actor}/`)."""
    if project_id is None:
        return f"/audit/{actor_id}/"
    return f"/audit/{actor_id}/{project_id}/"


def query_audit(
    client: AgentCoreClient,
    *,
    actor: str,
    project: str | None,
    since: timedelta | None = None,
    limit: int = 100,
    now: datetime | None = None,
) -> list[MemoryRecord]:
    """Return audit records matching the namespace prefix and time window.

    Uses `namespace_path=` (prefix match) rather than `namespace=` (exact).
    Verified during slice-14 e2e: AgentCore's `namespace=` parameter only
    matches records stored under a configured strategy's namespace template,
    not arbitrary literal paths. Audit records live under arbitrary
    `/audit/...` paths so we need the prefix-match flavour.

    Time filtering is client-side; AgentCore doesn't support a timestamp
    predicate on this API.
    """
    prefix = audit_namespace_prefix(actor, project)
    capped_limit = min(max(1, limit), MAX_LIST_RESULTS)
    records = client.list_memory_records(
        namespace_path=prefix, max_results=capped_limit
    )

    if since is None:
        return records

    cutoff = (now or datetime.now(timezone.utc)) - since
    return [r for r in records if _record_after(r, cutoff)]


def _record_after(record: MemoryRecord, cutoff: datetime) -> bool:
    ca = record.created_at
    if ca is None:
        return True  # no timestamp → don't filter out
    if isinstance(ca, datetime):
        ts = ca
    else:
        try:
            ts = datetime.fromisoformat(str(ca))
        except (TypeError, ValueError):
            return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts >= cutoff


def render_audit_human(records: list[MemoryRecord]) -> str:
    if not records:
        return "(no records)"
    lines = []
    for r in records:
        ts = r.created_at if r.created_at is not None else "?"
        head = (r.text or "").splitlines()[0] if r.text else ""
        if len(head) > 80:
            head = head[:77] + "..."
        lines.append(f"{ts}  {r.record_id}  {head}")
    return "\n".join(lines)


def render_audit_json(records: list[MemoryRecord]) -> list[dict[str, Any]]:
    return [
        {
            "memory_id": r.record_id,
            "created_at": str(r.created_at) if r.created_at else None,
            "namespaces": r.namespaces,
            "text": r.text,
            "metadata": r.metadata,
        }
        for r in records
    ]


# ---------------------------------------------------------------------------
# provision-memory
# ---------------------------------------------------------------------------


# Strategy names we recommend. The operator can rename via the AWS console
# later; the adapter discovers by `type`, not by name.
# AgentCore validates names against `[a-zA-Z][a-zA-Z0-9_]{0,47}` — no hyphens.
DEFAULT_SEMANTIC_NAME = "agent_memory_semantic"
DEFAULT_USERPREF_NAME = "agent_memory_userpref"
DEFAULT_SUMMARY_NAME = "agent_memory_summary"
DEFAULT_EVENT_EXPIRY_DAYS = 30


@dataclass(frozen=True)
class ProvisionPlan:
    name: str
    region: str
    event_expiry_days: int
    strategies: list[str]
    description: str

    def render_human(self) -> str:
        return (
            f"agent-memory provision-memory plan:\n"
            f"  name:               {self.name}\n"
            f"  region:             {self.region}\n"
            f"  event expiry:       {self.event_expiry_days} days\n"
            f"  strategies:         {', '.join(self.strategies)}\n"
            f"  description:        {self.description}\n"
            f"\nRe-run with `--yes` to actually create the resource."
        )


# AgentCore CreateMemory accepts names matching this pattern only.
_AGENTCORE_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,47}$")


def build_provision_plan(name: str, *, region: str) -> ProvisionPlan:
    if not _AGENTCORE_NAME_RE.match(name):
        raise ValueError(
            f"invalid memory name {name!r}: must match "
            "[a-zA-Z][a-zA-Z0-9_]{0,47} (letters/digits/underscores, "
            "starting with a letter, max 48 chars). Hyphens and dots are "
            "rejected by AgentCore."
        )
    return ProvisionPlan(
        name=name,
        region=region,
        event_expiry_days=DEFAULT_EVENT_EXPIRY_DAYS,
        strategies=[
            f"SEMANTIC ({DEFAULT_SEMANTIC_NAME})",
            f"USER_PREFERENCE ({DEFAULT_USERPREF_NAME})",
            f"SUMMARIZATION ({DEFAULT_SUMMARY_NAME})",
        ],
        description="agent-memory adapter (recommended trio)",
    )


def provision_memory(
    plan: ProvisionPlan,
    *,
    control_client: Any | None = None,
) -> str:
    """Execute the provision plan. Returns the new Memory's ARN."""
    client = control_client or boto3.client(
        "bedrock-agentcore-control", region_name=plan.region
    )
    response = client.create_memory(
        name=plan.name,
        description=plan.description,
        eventExpiryDuration=plan.event_expiry_days,
        memoryStrategies=[
            {"semanticMemoryStrategy": {"name": DEFAULT_SEMANTIC_NAME}},
            {"userPreferenceMemoryStrategy": {"name": DEFAULT_USERPREF_NAME}},
            {"summaryMemoryStrategy": {"name": DEFAULT_SUMMARY_NAME}},
        ],
    )
    memory = response.get("memory") or {}
    arn = memory.get("arn") or ""
    if not arn:
        raise RuntimeError(f"create_memory returned no ARN: {response!r}")
    return arn
