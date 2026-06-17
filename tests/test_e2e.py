"""End-to-end pipeline smoke test through the memory service (in-process).

hooks spool events → Stop-time distill (mocked harness model) → memory_write
spool → drainer POSTs to the memory service (real Postgres + a fake embedder)
→ retrieval reads them back. The service runs in-process via Starlette
TestClient; MemoryServiceClient drives it with no network.

`pg`-marked: auto-skips unless AGENT_MEMORY_TEST_DATABASE_URL is set.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from agent_memory.backend.namespace import EventFilter
from agent_memory.backend.postgres import PostgresClient
from agent_memory.backend.service_client import MemoryServiceClient
from agent_memory.config import Config, ReasoningConfig
from agent_memory.distill import run_distill
from agent_memory.events import CanonicalEvent
from agent_memory.server.app import create_server_app
from agent_memory.server.service import MemoryService
from agent_memory.spool.drainer import Drainer
from agent_memory.spool.store import SpoolStore


DIMS = 1536


class FakeEmbedder:
    """Deterministic 1536-dim vectors (varying by content length)."""

    def embed_one(self, text):
        return [float(len(text) % 7) + 0.01] * DIMS


def _evt(session_id, prompt):
    return CanonicalEvent(
        actor_id="e2e@example.com", project_id="acme/repo",
        session_id=session_id, event_type="user_prompt", payload={"prompt": prompt},
    )


@pytest.mark.pg
def test_full_pipeline(pg_conn, tmp_path: Path):
    # The memory service: real Postgres + fake embedder, served in-process.
    service = MemoryService(client=PostgresClient(conn=pg_conn), embedder=FakeEmbedder())
    http = TestClient(create_server_app(service))
    client = MemoryServiceClient(client=http)

    store = SpoolStore(tmp_path / "spool.db")
    session_id = uuid4()

    # 1. Hooks spool audit + extraction turns.
    for prompt in ("we use redis for caching", "and pytest for tests"):
        ev = _evt(session_id, prompt)
        store.append(event=ev, stream="audit")
        store.append(event=ev, stream="extraction")

    # 2. Stop-time distillation (mocked harness model) → memory_write rows.
    def gateway_chat(model, system, user):
        return (
            '[{"type":"semantic","content":"uses redis for caching","project_scoped":true},'
            '{"type":"preference","content":"prefers pytest","project_scoped":false}]'
        )

    run_distill(
        session_id=str(session_id), harness=None,
        config=Config(service_url=None, reasoning=ReasoningConfig(provider_chain=("gateway",))),
        store=store, gateway_chat=gateway_chat,
    )

    # 3. Drainer ships to the service (which embeds + stores).
    Drainer(store, client).drain_until_empty()

    # 4a. Audit events landed.
    assert len(client.query_events(EventFilter(actor_id="e2e@example.com"))) == 2

    # 4b. Distilled preference landed.
    prefs = client.list_memories(actor_id="e2e@example.com", type="preference")
    assert any(r.text == "prefers pytest" for r in prefs)

    # 4c. Semantic memory is retrievable by vector search.
    hits = client.search_memories(
        actor_id="e2e@example.com", query="uses redis for caching",
        project_id="acme/repo", top_k=3,
    )
    assert any(h.text == "uses redis for caching" for h in hits)

    store.close()
