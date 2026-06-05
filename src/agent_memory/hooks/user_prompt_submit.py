"""UserPromptSubmit hook — record + emit topical block (slice 06).

Slice 07: discovers the SEMANTIC strategy from the configured Memory before
retrieving, with `[strategies] semantic` in `config.toml` taking precedence.
"""

from __future__ import annotations

from typing import IO

from agent_memory.backend.agentcore import AgentCoreClient
from agent_memory.backend.strategies import discover_strategies
from agent_memory.config import Config
from agent_memory.events import CanonicalEvent
from agent_memory.hooks._common import run_hook
from agent_memory.injection import topical
from agent_memory.tenancy import get_profile_memory_ids


def run(stdin: IO[str] | None = None, stderr: IO[str] | None = None,
        stdout: IO[str] | None = None) -> int:
    return run_hook(
        "user_prompt",
        stdin=stdin,
        stderr=stderr,
        stdout=stdout,
        injection_callback=_emit_topical,
    )


def _emit_topical(
    config: Config,
    event: CanonicalEvent,
    client: AgentCoreClient,
) -> str | None:
    prompt = str(event.payload.get("prompt") or "")
    strategies = discover_strategies(config)
    return topical(
        actor_id=event.actor_id,
        project_id=event.project_id,
        prompt=prompt,
        strategies=strategies,
        client=client,
        excluded_ids=get_profile_memory_ids(),
    )
