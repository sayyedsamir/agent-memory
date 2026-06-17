"""Backend-neutral value types shared by every memory backend.

`MemoryRecord` is the read contract returned to `injection`, `mcp_toolset`,
`admin`, and `dashboard`. Keeping it here (rather than inside any one backend)
lets the AgentCore and Postgres clients return the identical shape, so callers
stay backend-agnostic.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any


def json_safe(value: Any) -> Any:
    """Recursively convert backend response values to JSON-serializable types.

    Originally for AgentCore's typed metadata (live `datetime` values that broke
    Starlette's JSONResponse); reused by the Postgres backend for `jsonb`
    columns that may carry datetimes.
    """
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


@dataclass(frozen=True)
class MemoryRecord:
    record_id: str
    text: str
    namespaces: list[str]
    metadata: dict[str, Any]
    score: float | None
    created_at: Any | None = None  # datetime when the backend returns it

    @classmethod
    def from_api(cls, summary: dict[str, Any]) -> "MemoryRecord":
        """Build from an AgentCore `memoryRecordSummary` dict (AgentCore-only)."""
        content = summary.get("content") or {}
        return cls(
            record_id=summary.get("memoryRecordId", "") or "",
            text=content.get("text") or "",
            namespaces=list(summary.get("namespaces") or []),
            metadata=json_safe(dict(summary.get("metadata") or {})),
            score=summary.get("score"),
            created_at=summary.get("createdAt"),
        )
