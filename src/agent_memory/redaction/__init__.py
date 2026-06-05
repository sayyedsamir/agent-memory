"""Pre-write redaction layer.

Walks every string leaf in a `CanonicalEvent` and applies regex-based
scrubbers. See `scrubbers.py` for the default set and `pipeline.py` for
the tree walker and fail-closed semantics.
"""

from __future__ import annotations

from .pipeline import redact_event
from .scrubbers import DEFAULT_SCRUBBERS, Scrubber

__all__ = ["redact_event", "DEFAULT_SCRUBBERS", "Scrubber"]
