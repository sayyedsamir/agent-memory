"""Event-tree walker that applies scrubbers to every string leaf.

Strategy: serialise the event with ``model_dump(mode="python")``, walk
the resulting nested dict/list structure, scrub each string leaf, and
reconstruct via ``CanonicalEvent.model_validate``. This keeps the walker
agnostic to the per-event-type payload shapes — they are all just dicts
once dumped.

Idempotency: the typed marker ``<REDACTED:<name>>`` is deliberately
shaped so that no default scrubber pattern matches it. Re-applying
``redact_event`` on already-scrubbed input is a no-op (modulo the
``redactions`` metadata, which is only ever appended on a real-fire pass).

Fail-closed: any exception raised by a scrubber during a single field
traversal aborts the entire redaction. The returned event has an empty
payload and ``metadata.redaction_failure = True`` plus a textual reason.
We log at WARNING. The original metadata is preserved (sans the
``redactions`` list, which would be misleading to keep).
"""

from __future__ import annotations

import logging
from typing import Any

from agent_memory.events import CanonicalEvent

from .scrubbers import DEFAULT_SCRUBBERS, Scrubber, apply_scrubbers

logger = logging.getLogger(__name__)


def _walk(
    node: Any,
    path: str,
    scrubbers: list[Scrubber],
    redactions: list[dict[str, Any]],
) -> Any:
    """Recursively scrub all string leaves under ``node``.

    Mutations happen on a fresh structure — ``node`` itself is not
    modified. Each scrub appends a record to ``redactions``.
    """
    if isinstance(node, str):
        scrubbed, counts = apply_scrubbers(node, scrubbers)
        for name, count in counts.items():
            redactions.append({"path": path, "type": name, "count": count})
        return scrubbed
    if isinstance(node, dict):
        out_d: dict[Any, Any] = {}
        for k, v in node.items():
            child_path = f"{path}.{k}" if path else str(k)
            out_d[k] = _walk(v, child_path, scrubbers, redactions)
        return out_d
    if isinstance(node, list):
        out_l: list[Any] = []
        for i, v in enumerate(node):
            child_path = f"{path}[{i}]"
            out_l.append(_walk(v, child_path, scrubbers, redactions))
        return out_l
    if isinstance(node, tuple):
        return tuple(
            _walk(v, f"{path}[{i}]", scrubbers, redactions)
            for i, v in enumerate(node)
        )
    return node


def redact_event(
    event: CanonicalEvent,
    scrubbers: list[Scrubber] | None = None,
) -> CanonicalEvent:
    """Return a NEW event with every string leaf scrubbed.

    Records every redaction in ``metadata["redactions"]`` as a list of
    ``{"path": "<dotted>", "type": "<scrubber>", "count": <n>}`` entries.
    On any scrubber exception, returns a fail-closed event with an empty
    payload and ``metadata["redaction_failure"] == True``.
    """
    active = scrubbers if scrubbers is not None else DEFAULT_SCRUBBERS
    dumped = event.model_dump(mode="python")
    original_metadata = dumped.get("metadata", {}) or {}

    redactions: list[dict[str, Any]] = []
    try:
        new_payload = _walk(
            dumped.get("payload", {}) or {}, "payload", active, redactions
        )
        new_metadata = _walk(original_metadata, "metadata", active, redactions)
    except Exception as exc:  # fail-closed
        logger.warning(
            "redaction failed for event %s: %s; dropping payload",
            dumped.get("event_id"),
            exc,
        )
        failed_metadata = {
            **original_metadata,
            "redaction_failure": True,
            "redaction_failure_reason": str(exc),
        }
        # Strip any partial redactions list — it would be misleading.
        failed_metadata.pop("redactions", None)
        dumped["payload"] = {}
        dumped["metadata"] = failed_metadata
        return CanonicalEvent.model_validate(dumped)

    if redactions:
        # Append (don't overwrite) so a re-pass of an already-redacted event
        # adds zero new entries but doesn't clobber any caller-set list.
        existing = new_metadata.get("redactions") or []
        if not isinstance(existing, list):
            existing = []
        new_metadata["redactions"] = existing + redactions

    dumped["payload"] = new_payload
    dumped["metadata"] = new_metadata
    return CanonicalEvent.model_validate(dumped)
