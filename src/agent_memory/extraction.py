"""Audit + extraction stream construction (slice 08, ADR-0003).

The hook layer writes every event through `redact_event`. From there the same
post-redaction event fans out into two AgentCore APIs:

- **Audit stream** — every event becomes a `BatchCreateMemoryRecords` record
  under `/audit/{actor}/{project}/{session}/`. No strategy is configured for
  `/audit/*`, so AgentCore stores records verbatim and skips extraction.
  Records over the inline byte cap are truncated; the original SHA-256 is
  retained in metadata for verification.

- **Extraction stream** — a *filtered* subset of events becomes a single
  conversational turn via `CreateEvent`. AgentCore's configured strategies
  extract long-term records from this transcript. The default filter keeps
  user prompts, session starts, and `Edit`/`Write`/`Bash` tool calls;
  `Read`/`Glob`/`Grep`/`LS` noise and bare `Stop` markers are dropped.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from agent_memory.events import CanonicalEvent


# Tool calls that get rendered into the extraction transcript.
EXTRACTION_TOOL_ALLOWLIST: frozenset[str] = frozenset({"Edit", "Write", "Bash"})

# Inline byte cap per record content. Above this, the content is truncated
# and the original SHA-256 + size is recorded in metadata.
DEFAULT_INLINE_BYTE_CAP = 8 * 1024


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------


def is_meaningful_for_extraction(event: CanonicalEvent) -> bool:
    """Return True if the event should be written to the CreateEvent path.

    The audit path gets every event regardless; this filter only governs which
    events feed AgentCore strategies. The intent is signal vs. noise: a
    `Glob` for `**/*.py` doesn't teach the strategy anything useful, but
    a `Bash(bun install)` call does.
    """
    et = event.event_type
    if et in ("user_prompt", "session_start"):
        return True
    if et == "stop":
        return False
    if et in ("pre_tool", "post_tool"):
        tool = str(event.payload.get("tool_name") or "")
        return tool in EXTRACTION_TOOL_ALLOWLIST
    return False


# ---------------------------------------------------------------------------
# Extraction stream — CreateEvent payload
# ---------------------------------------------------------------------------


def synthesize_extraction_payload(event: CanonicalEvent) -> list[dict[str, Any]]:
    """Render the event as a single conversational turn for CreateEvent."""
    role, text = _render_turn(event)
    return [{"conversational": {"role": role, "content": {"text": text}}}]


def _render_turn(event: CanonicalEvent) -> tuple[str, str]:
    et = event.event_type
    p = event.payload
    if et == "user_prompt":
        return "USER", str(p.get("prompt") or "")
    if et == "session_start":
        cwd = p.get("cwd") or "?"
        source = p.get("source") or "startup"
        return "OTHER", f"[session_start] source={source} cwd={cwd}"
    if et == "pre_tool":
        tool = p.get("tool_name", "?")
        return "TOOL", f"[pre_tool] {tool} input={_safe_json(p.get('tool_input'))}"
    if et == "post_tool":
        tool = p.get("tool_name", "?")
        return "TOOL", f"[post_tool] {tool} response={_safe_json(p.get('tool_response'))}"
    if et == "stop":
        return "OTHER", "[stop]"
    return "OTHER", _safe_json(p)


def _safe_json(v: Any) -> str:
    try:
        return json.dumps(v, default=str)
    except (TypeError, ValueError):
        return str(v)


# ---------------------------------------------------------------------------
# Audit stream — BatchCreateMemoryRecords record
# ---------------------------------------------------------------------------


def event_row_from_canonical(event: CanonicalEvent) -> dict[str, Any]:
    """Render a CanonicalEvent as a row for the Postgres `events` table.

    Full fidelity — JSONB has no inline byte cap, so unlike the AgentCore
    `to_audit_record` path there is no truncation/SHA dance. `content_sha256`
    stays None (kept for schema parity / future large-blob offloading).
    """
    return {
        "event_id": event.event_id,
        "schema_version": event.schema_version,
        "actor_id": event.actor_id,
        "project_id": event.project_id,
        "session_id": event.session_id,
        "event_type": event.event_type,
        "event_ts": event.timestamp,
        "payload": event.payload,
        "metadata": event.metadata,
        "content_sha256": None,
    }


def audit_namespace(event: CanonicalEvent) -> str:
    """`/audit/{actor}/{project}/{session}/` — trailing slash is the AgentCore
    prefix-collision invariant for namespacePath IAM conditions."""
    return f"/audit/{event.actor_id}/{event.project_id}/{event.session_id}/"


def to_audit_record(
    event: CanonicalEvent, *, byte_cap: int = DEFAULT_INLINE_BYTE_CAP
) -> dict[str, Any]:
    """Render the event as a `BatchCreateMemoryRecords.records[]` entry."""
    full_text = event.model_dump_json()
    encoded = full_text.encode("utf-8")
    metadata: dict[str, Any] = {
        "event_type": event.event_type,
        "derived_from_session_id": str(event.session_id),
    }
    if event.metadata.get("harness"):
        metadata["harness"] = str(event.metadata["harness"])

    if len(encoded) > byte_cap:
        sha = hashlib.sha256(encoded).hexdigest()
        content_text = encoded[:byte_cap].decode("utf-8", errors="ignore")
        metadata["truncated"] = True
        metadata["content_sha256"] = sha
        metadata["original_size_bytes"] = len(encoded)
    else:
        content_text = full_text

    return {
        "requestIdentifier": str(event.event_id),
        "namespaces": [audit_namespace(event)],
        "content": {"text": content_text},
        "metadata": _to_attribute_values(metadata),
        "timestamp": event.timestamp,
    }


def _to_attribute_values(d: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Wrap raw values in AgentCore's metadata-value-typed-union shape.

    AgentCore expects each metadata value as one of:
      `{"stringValue": "..."}` | `{"numberValue": 1}` |
      `{"stringListValue": [...]}` | `{"dateTimeValue": <datetime>}`
    """
    out: dict[str, dict[str, Any]] = {}
    for k, v in d.items():
        if isinstance(v, bool):
            out[k] = {"stringValue": "true" if v else "false"}
        elif isinstance(v, (int, float)):
            out[k] = {"numberValue": v}
        elif isinstance(v, datetime):
            out[k] = {"dateTimeValue": v}
        elif isinstance(v, list) and all(isinstance(x, str) for x in v):
            out[k] = {"stringListValue": list(v)}
        else:
            out[k] = {"stringValue": str(v)}
    return out
