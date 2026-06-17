"""UserPromptSubmit hook — record + emit topical block.

Embeds the prompt via the gateway and pgvector-searches the actor's semantic
memories. Fail-soft throughout: no DB / no gateway / slow embed → no block,
never a broken prompt.
"""

from __future__ import annotations

import logging
from typing import IO

from agent_memory.config import Config
from agent_memory.events import CanonicalEvent
from agent_memory.hooks._common import run_hook
from agent_memory.injection import topical
from agent_memory.tenancy import get_profile_memory_ids


log = logging.getLogger(__name__)


def run(stdin: IO[str] | None = None, stderr: IO[str] | None = None,
        stdout: IO[str] | None = None) -> int:
    return run_hook(
        "user_prompt",
        stdin=stdin,
        stderr=stderr,
        stdout=stdout,
        injection_callback=_emit_topical,
    )


def _emit_topical(config: Config, event: CanonicalEvent) -> str | None:
    prompt = str(event.payload.get("prompt") or "")
    if not prompt.strip():
        return None

    try:
        from agent_memory.backend.service_client import MemoryServiceClient

        client = MemoryServiceClient.from_config(config)
    except Exception as exc:
        log.warning("agent-memory: topical injection skipped (no service): %s", exc)
        return None

    try:
        return topical(
            actor_id=event.actor_id,
            project_id=event.project_id,
            prompt=prompt,
            client=client,
            excluded_ids=get_profile_memory_ids(),
        )
    finally:
        client.close()
