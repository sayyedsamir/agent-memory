from __future__ import annotations

import logging
import subprocess
import sys
from typing import IO

from agent_memory.config import Config
from agent_memory.events import CanonicalEvent
from agent_memory.hooks._common import run_hook


log = logging.getLogger(__name__)


def run(stdin: IO[str] | None = None, stderr: IO[str] | None = None) -> int:
    # After the stop event is durably spooled, kick off distillation for the
    # just-ended session — detached, so the hook returns immediately.
    return run_hook(
        "stop", stdin=stdin, stderr=stderr, post_spool_callback=spawn_distill
    )


def spawn_distill(config: Config, event: CanonicalEvent, harness: str | None) -> None:
    """Spawn a detached `agent-memory distill` for the just-ended session.

    Runs in the session's own environment (inheriting PATH so the harness CLI —
    `claude` / `cursor-agent` — is reachable) but fully detached
    (`start_new_session=True`, stdio to /dev/null) so it outlives the hook and
    never blocks session end. Fail-open: a spawn failure is logged, not raised.
    """
    cmd = [
        sys.executable, "-m", "agent_memory.cli", "distill",
        f"--session={event.session_id}",
    ]
    if harness:
        cmd.append(f"--harness={harness}")
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as exc:  # pragma: no cover - OS-level spawn failure
        log.warning("agent-memory: failed to spawn distill: %s", exc)
