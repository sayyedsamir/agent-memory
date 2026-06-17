"""Drainer behaviour against an in-process spool + fake memory-service client."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from agent_memory.events import CanonicalEvent
from agent_memory.spool.drainer import (
    DEFAULT_BACKOFF_BASE,
    DEFAULT_MAX_BACKOFF,
    Drainer,
)
from agent_memory.spool.store import SpoolStore


# --- fake service client ---------------------------------------------------


class FakeClient:
    """Mimics MemoryServiceClient (same method names; no embeddings)."""

    def __init__(self, *, fail_insert=False, fail_upsert=False):
        self.inserted: list[dict] = []
        self.upserts: list[dict] = []
        self.fail_insert = fail_insert
        self.fail_upsert = fail_upsert

    def insert_events(self, rows):
        if self.fail_insert:
            raise RuntimeError("service down")
        self.inserted.extend(rows)
        return len(rows)

    def upsert_memory(self, **kwargs):
        if self.fail_upsert:
            raise RuntimeError("upsert fail")
        self.upserts.append(kwargs)
        return "rec-id"


def _event(payload: dict | None = None) -> CanonicalEvent:
    return CanonicalEvent(
        actor_id="alice@example.com",
        project_id="acme/repo",
        session_id=uuid4(),
        event_type="user_prompt",
        payload=payload or {"prompt": "hi"},
    )


def _memory_candidate(content="uses pytest", **over) -> dict:
    cand = {
        "actor_id": "alice@example.com",
        "project_id": "acme/repo",
        "type": "semantic",
        "content": content,
        "metadata": {},
        "source": {"session_id": "s1"},
    }
    cand.update(over)
    return cand


@pytest.fixture
def store(tmp_path: Path) -> SpoolStore:
    s = SpoolStore(tmp_path / "spool.db")
    yield s
    s.close()


@pytest.fixture
def client() -> FakeClient:
    return FakeClient()


@pytest.fixture
def drainer(store, client) -> Drainer:
    return Drainer(store, client)


# --- empty ----------------------------------------------------------------


def test_run_once_returns_zero_on_empty(drainer):
    assert drainer.run_once() == 0


# --- audit ----------------------------------------------------------------


def test_audit_batch_inserted_and_acked(store, drainer, client):
    store.append(event=_event({"prompt": "a"}), stream="audit")
    store.append(event=_event({"prompt": "b"}), stream="audit")

    assert drainer.run_once() == 2
    assert len(client.inserted) == 2
    assert {r["payload"]["prompt"] for r in client.inserted} == {"a", "b"}
    assert store.list_pending() == []


def test_audit_failure_records_and_retries(store):
    drainer = Drainer(store, FakeClient(fail_insert=True))
    store.append(event=_event(), stream="audit")

    assert drainer.run_once() == 0
    assert store.list_pending() == []  # backed off into the future
    later = store.list_pending(now=datetime.now(timezone.utc) + timedelta(hours=1))
    assert len(later) == 1 and later[0].attempt_count == 1


# --- memory_write ----------------------------------------------------------


def test_memory_write_posts_content(store, drainer, client):
    store.append_payload(payload_id="h1", stream="memory_write", payload=_memory_candidate("a"))
    store.append_payload(payload_id="h2", stream="memory_write", payload=_memory_candidate("bb"))

    assert drainer.run_once() == 2
    assert len(client.upserts) == 2
    assert {u["content"] for u in client.upserts} == {"a", "bb"}
    assert client.upserts[0]["actor_id"] == "alice@example.com"
    assert "embedding" not in client.upserts[0]  # server embeds, not the client
    assert store.list_pending() == []


def test_upsert_failure_retries_only_that_entry(store):
    drainer = Drainer(store, FakeClient(fail_upsert=True))
    store.append_payload(payload_id="h1", stream="memory_write", payload=_memory_candidate())

    assert drainer.run_once() == 0
    later = store.list_pending(now=datetime.now(timezone.utc) + timedelta(hours=1))
    assert len(later) == 1


# --- extraction is NOT drained --------------------------------------------


def test_extraction_entries_are_skipped(store, drainer, client):
    store.append(event=_event(), stream="audit")
    store.append(event=_event(), stream="extraction")

    shipped = drainer.run_once()

    assert shipped == 1  # only the audit row
    assert len(client.inserted) == 1
    pending = store.list_pending()
    assert [e.stream for e in pending] == ["extraction"]


# --- backoff / dead-letter (unchanged machinery) --------------------------


def test_backoff_doubles_until_max(drainer):
    assert drainer._backoff_for(0) == DEFAULT_BACKOFF_BASE * 1
    assert drainer._backoff_for(1) == DEFAULT_BACKOFF_BASE * 2
    assert drainer._backoff_for(3) == DEFAULT_BACKOFF_BASE * 8
    assert drainer._backoff_for(20) == DEFAULT_MAX_BACKOFF


def test_sweeps_stale_entries_before_shipping(store, client):
    drainer = Drainer(store, client, dead_letter_after=10)
    t0 = datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    store.append(event=_event(), stream="audit", now=t0)

    shipped = drainer.run_once(now=t0 + timedelta(hours=1))

    assert shipped == 0
    assert client.inserted == []
    s = store.stats()
    assert s.dead_lettered == 1 and s.pending == 0


# --- drain_until_empty + run_forever --------------------------------------


def test_drain_until_empty_processes_all(store, drainer, client):
    for _ in range(3):
        store.append(event=_event(), stream="audit")
    for i in range(2):
        store.append_payload(payload_id=f"h{i}", stream="memory_write", payload=_memory_candidate(f"c{i}"))

    assert drainer.drain_until_empty() == 5
    assert store.list_pending() == []
    assert len(client.inserted) == 3
    assert len(client.upserts) == 2


def test_run_forever_loops_until_stopped(drainer):
    n = {"count": 0}

    def fake_sleep(_seconds):
        n["count"] += 1
        if n["count"] >= 3:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        drainer.run_forever(poll_interval=0.0, sleep_fn=fake_sleep)
    assert n["count"] >= 3
