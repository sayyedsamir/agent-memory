"""Session-end distillation pass.

Spawned (detached) by the Stop hook. Reads the just-ended session's filtered
extraction turns from the spool, asks the harness's own model to distill durable
memories (`reasoning.distill`), and enqueues each as a `memory_write` spool row.
The drainer later embeds + upserts them.

Deliberately DB-light: the only hard dependency is the spool + the harness CLI.
Existing memories (for the model's dedup context) are fetched best-effort from
Postgres and skipped if it isn't reachable. Always exits 0 — a failed distill is
recoverable next session and must never disrupt anything.
"""

from __future__ import annotations

import logging
import subprocess
from typing import Optional

from agent_memory.backend.postgres import content_hash
from agent_memory.config import Config, load_config
from agent_memory.extraction import _render_turn
from agent_memory.reasoning import Candidate, GatewayChat, Runner, distill
from agent_memory.spool import SpoolStore, default_spool_path
from agent_memory.spool.store import SpoolEntry


log = logging.getLogger(__name__)


def run_distill(
    *,
    session_id: str,
    harness: Optional[str] = None,
    config: Optional[Config] = None,
    store: Optional[SpoolStore] = None,
    runner: Runner = subprocess.run,
    gateway_chat: Optional[GatewayChat] = None,
) -> int:
    """Distill one session. Returns 0 always (fail-open)."""
    owns_store = store is None
    try:
        config = config or load_config()
    except (FileNotFoundError, ValueError) as exc:
        log.warning("agent-memory distill: config unavailable: %s", exc)
        return 0

    store = store or SpoolStore(default_spool_path())
    try:
        entries = store.list_by_session(stream="extraction", session_id=session_id)
        if not entries:
            log.info("agent-memory distill: no extraction turns for session %s", session_id)
            return 0

        transcript = _render_transcript(entries)
        actor_id, project_id = _actor_project(entries)
        existing = _existing_memories(config, actor_id)

        candidates = distill(
            transcript=transcript,
            existing=existing,
            harness=harness,
            config=config,
            runner=runner,
            gateway_chat=gateway_chat,
        )

        enqueued = _enqueue_candidates(
            store, candidates, actor_id=actor_id, project_id=project_id,
            session_id=session_id, harness=harness,
        )
        # The extraction turns are consumed regardless of how many candidates
        # came back (including zero) — re-distilling them would waste model
        # calls. The audit stream retains the full record.
        store.ack(entries)
        log.info(
            "agent-memory distill: session %s -> %d candidate(s) enqueued",
            session_id, enqueued,
        )
        return 0
    except Exception:  # never let distillation disrupt anything
        log.exception("agent-memory distill: session %s failed", session_id)
        return 0
    finally:
        if owns_store:
            store.close()


def _render_transcript(entries: list[SpoolEntry]) -> str:
    lines = []
    for entry in entries:
        role, text = _render_turn(entry.event)
        if text and text.strip():
            lines.append(f"{role}: {text}")
    return "\n".join(lines)


def _actor_project(entries: list[SpoolEntry]) -> tuple[str, str]:
    ev = entries[0].event
    return ev.actor_id, ev.project_id


def _existing_memories(config: Config, actor_id: str) -> list[str]:
    """Best-effort dedup context: recent stored memories for this actor, fetched
    from the memory service. Empty if the service is unset/unreachable (distill
    must not depend on a live backend)."""
    if not config.service_url:
        return []
    try:
        from agent_memory.backend.service_client import MemoryServiceClient

        client = MemoryServiceClient.from_config(config)
        try:
            records = []
            for mtype in ("preference", "semantic"):
                records += client.list_memories(actor_id=actor_id, type=mtype, limit=25)
            return [r.text for r in records if r.text]
        finally:
            client.close()
    except Exception as exc:
        log.debug("agent-memory distill: existing-memory lookup skipped: %s", exc)
        return []


def _enqueue_candidates(
    store: SpoolStore,
    candidates: list[Candidate],
    *,
    actor_id: str,
    project_id: str,
    session_id: str,
    harness: Optional[str],
) -> int:
    enqueued = 0
    for cand in candidates:
        scope_project = project_id if cand.project_scoped else None
        ch = content_hash(cand.content)
        # Stable spool id so re-distilling the same fact is a no-op at the spool.
        payload_id = f"{cand.type}:{actor_id}:{scope_project or ''}:{ch}"
        payload = {
            "actor_id": actor_id,
            "project_id": scope_project,
            "type": cand.type,
            "content": cand.content,
            "metadata": {"tags": cand.tags, "harness": harness},
            "source": {"session_id": session_id, "harness": harness, "distilled": True},
        }
        if store.append_payload(
            payload_id=payload_id, stream="memory_write", payload=payload
        ):
            enqueued += 1
    return enqueued


def main(argv: list[str]) -> int:
    """`agent-memory distill --session=<id> [--harness=<name>]`."""
    session_id: Optional[str] = None
    harness: Optional[str] = None
    for a in argv:
        if a.startswith("--session="):
            session_id = a.split("=", 1)[1]
        elif a.startswith("--harness="):
            harness = a.split("=", 1)[1] or None

    if not session_id:
        # Manual invocation fallback: use the current session.
        try:
            from agent_memory.tenancy import current_session_id

            session_id = str(current_session_id())
        except Exception:
            log.warning("agent-memory distill: no --session and no current session")
            return 0

    return run_distill(session_id=session_id, harness=harness)
