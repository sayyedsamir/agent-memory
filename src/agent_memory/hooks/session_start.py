"""SessionStart hook — record + emit profile block.

When `AGENT_MEMORY_DEBUG=1` is set, also emit a single-line HTML comment
summarising the profile-injection state so the user can tell "agent-memory ran
with no records to inject" apart from "agent-memory failed silently".
"""

from __future__ import annotations

import logging
import os
from typing import IO

from agent_memory.config import Config
from agent_memory.events import CanonicalEvent
from agent_memory.hooks._common import run_hook
from agent_memory.injection import profile
from agent_memory.tenancy import set_profile_memory_ids


log = logging.getLogger(__name__)

DEBUG_ENV = "AGENT_MEMORY_DEBUG"


def run(stdin: IO[str] | None = None, stderr: IO[str] | None = None,
        stdout: IO[str] | None = None) -> int:
    return run_hook(
        "session_start",
        stdin=stdin,
        stderr=stderr,
        stdout=stdout,
        injection_callback=_emit_profile,
    )


def _emit_profile(config: Config, event: CanonicalEvent) -> str | None:
    client = _make_client(config)
    if client is None:
        return None
    try:
        result = profile(actor_id=event.actor_id, client=client)
    finally:
        client.close()

    if result.ids:
        set_profile_memory_ids(result.ids)

    debug_line = _debug_breadcrumb(result) if _debug_enabled() else None
    if debug_line and result.block:
        return f"{debug_line}\n{result.block}"
    if debug_line:
        return debug_line
    return result.block


def _make_client(config: Config):
    """Build the memory-service client. Fail-soft to None (no injection) when
    `service_url` isn't configured — never break session start."""
    try:
        from agent_memory.backend.service_client import MemoryServiceClient

        return MemoryServiceClient.from_config(config)
    except Exception as exc:
        log.warning("agent-memory: profile injection skipped (no service): %s", exc)
        return None


def _debug_enabled() -> bool:
    return os.environ.get(DEBUG_ENV, "").lower() in ("1", "true", "yes", "on")


def _debug_breadcrumb(result) -> str:
    """One-line HTML comment readable from inside the model's context."""
    parts = [f"status={result.status}"]
    for k in ("actor_id",):
        v = result.detail.get(k)
        if v:
            parts.append(f"{k}={v}")
    return f"<!-- agent-memory profile: {' '.join(parts)} -->"
