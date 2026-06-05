"""SessionStart hook — record + emit profile block.

When `AGENT_MEMORY_DEBUG=1` is set in the environment, also emit a single-line
HTML comment summarising the profile-injection state so the user can tell
"agent-memory ran with no records to inject" apart from "agent-memory failed
silently". The comment lands in the model's system prompt alongside (or in
place of) the `<remembered>` block.
"""

from __future__ import annotations

import os
from typing import IO

from agent_memory.backend.agentcore import AgentCoreClient
from agent_memory.backend.strategies import discover_strategies
from agent_memory.config import Config
from agent_memory.events import CanonicalEvent
from agent_memory.hooks._common import run_hook
from agent_memory.injection import profile
from agent_memory.tenancy import set_profile_memory_ids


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


def _emit_profile(
    config: Config,
    event: CanonicalEvent,
    client: AgentCoreClient,
) -> str | None:
    strategies = discover_strategies(config)
    result = profile(
        actor_id=event.actor_id,
        strategies=strategies,
        client=client,
    )
    if result.ids:
        set_profile_memory_ids(result.ids)

    debug_line = _debug_breadcrumb(result) if _debug_enabled() else None
    if debug_line and result.block:
        return f"{debug_line}\n{result.block}"
    if debug_line:
        return debug_line
    return result.block


def _debug_enabled() -> bool:
    return os.environ.get(DEBUG_ENV, "").lower() in ("1", "true", "yes", "on")


def _debug_breadcrumb(result) -> str:
    """One-line HTML comment readable from inside the model's context.

    Example:
      <!-- agent-memory profile: status=ok:3 strategy_id=userpref-abc actor=samir -->
    """
    parts = [f"status={result.status}"]
    for k in ("strategy_id", "actor_id", "namespace"):
        v = result.detail.get(k)
        if v:
            parts.append(f"{k}={v}")
    return f"<!-- agent-memory profile: {' '.join(parts)} -->"
