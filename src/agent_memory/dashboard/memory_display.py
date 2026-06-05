"""Human-readable formatting for memory records shown in the dashboard."""

from __future__ import annotations

import json
from typing import Any


def format_memory_display(text: str | None) -> dict[str, Any]:
    """Turn AgentCore memory text into dashboard-friendly fields.

    Profile / preference records are often JSON with ``preference``,
    ``context``, and ``categories`` keys. Semantic records are usually
    plain sentences — pass through unchanged.
    """
    raw = (text or "").strip()
    if not raw:
        return {
            "display_text": "",
            "preference": None,
            "context": None,
            "categories": [],
            "raw_text": raw,
        }

    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return _plain(raw)
        if not isinstance(obj, dict):
            return _plain(raw)

        preference = obj.get("preference") or obj.get("text")
        context = obj.get("context")
        categories = obj.get("categories") or []
        if not isinstance(categories, list):
            categories = []
        categories = [str(c) for c in categories if c]

        display = str(preference or context or raw)
        return {
            "display_text": display,
            "preference": str(preference) if preference else None,
            "context": str(context) if context else None,
            "categories": categories,
            "raw_text": raw,
        }

    return _plain(raw)


def _plain(raw: str) -> dict[str, Any]:
    return {
        "display_text": raw,
        "preference": None,
        "context": None,
        "categories": [],
        "raw_text": raw,
    }


def format_remembered_block(records: list[dict[str, Any]]) -> str:
    """Build a readable bullet list like hooks inject at SessionStart."""
    lines: list[str] = []
    for record in records:
        display = record.get("display_text") or record.get("text") or ""
        if not display:
            continue
        line = f"- {display}"
        cats = record.get("categories") or []
        if cats:
            line += f" [{', '.join(str(c) for c in cats)}]"
        lines.append(line)
    if not lines:
        return ""
    return "<remembered source=\"profile\">\n" + "\n".join(lines) + "\n</remembered>"
