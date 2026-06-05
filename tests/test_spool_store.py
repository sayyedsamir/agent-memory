"""Slice 09 — SQLite-WAL spool store."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from agent_memory.events import CanonicalEvent
from agent_memory.spool.store import SpoolEntry, SpoolStore


def _event(payload: dict | None = None) -> CanonicalEvent:
    return CanonicalEvent(
        actor_id="alice@example.com",
        project_id="acme/repo",
        session_id=uuid4(),
        event_type="user_prompt",
        payload=payload or {"prompt": "hi"},
    )


@pytest.fixture
def store(tmp_path: Path) -> SpoolStore:
    s = SpoolStore(tmp_path / "spool.db")
    yield s
    s.close()


# --- append + list -------------------------------------------------------


def test_append_then_list_returns_entry(store: SpoolStore) -> None:
    ev = _event()
    inserted = store.append(event=ev, stream="audit")
    assert inserted is True

    pending = store.list_pending()
    assert len(pending) == 1
    e = pending[0]
    assert e.event_id == str(ev.event_id)
    assert e.stream == "audit"
    assert e.event.payload == {"prompt": "hi"}
    assert e.attempt_count == 0


def test_two_streams_one_event_yields_two_rows(store: SpoolStore) -> None:
    ev = _event()
    assert store.append(event=ev, stream="audit") is True
    assert store.append(event=ev, stream="extraction") is True

    pending = store.list_pending()
    assert {e.stream for e in pending} == {"audit", "extraction"}


def test_duplicate_append_is_idempotent(store: SpoolStore) -> None:
    ev = _event()
    assert store.append(event=ev, stream="audit") is True
    assert store.append(event=ev, stream="audit") is False

    assert len(store.list_pending()) == 1


def test_list_pending_orders_oldest_first(store: SpoolStore) -> None:
    older = _event({"prompt": "a"})
    newer = _event({"prompt": "b"})
    t1 = datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    t2 = t1 + timedelta(seconds=10)
    store.append(event=older, stream="audit", now=t1)
    store.append(event=newer, stream="audit", now=t2)

    pending = store.list_pending()
    assert pending[0].event.payload == {"prompt": "a"}
    assert pending[1].event.payload == {"prompt": "b"}


# --- ack -----------------------------------------------------------------


def test_ack_removes_entries_from_pending(store: SpoolStore) -> None:
    ev = _event()
    store.append(event=ev, stream="audit")

    pending = store.list_pending()
    store.ack(pending)

    assert store.list_pending() == []


def test_ack_does_not_affect_other_streams(store: SpoolStore) -> None:
    ev = _event()
    store.append(event=ev, stream="audit")
    store.append(event=ev, stream="extraction")

    audit_only = [e for e in store.list_pending() if e.stream == "audit"]
    store.ack(audit_only)

    remaining = store.list_pending()
    assert len(remaining) == 1
    assert remaining[0].stream == "extraction"


# --- record_failure + retry timing ---------------------------------------


def test_record_failure_increments_attempt_and_pushes_next_attempt(
    store: SpoolStore,
) -> None:
    ev = _event()
    t0 = datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    store.append(event=ev, stream="audit", now=t0)
    pending = store.list_pending(now=t0)

    store.record_failure(pending, error="ThrottlingException", backoff_seconds=30, now=t0)

    # Now: pending should be empty (next_attempt_at is now t0+30s, > t0).
    assert store.list_pending(now=t0) == []
    later = store.list_pending(now=t0 + timedelta(seconds=60))
    assert len(later) == 1
    assert later[0].attempt_count == 1


def test_record_failure_stores_truncated_error(store: SpoolStore) -> None:
    ev = _event()
    store.append(event=ev, stream="audit")
    pending = store.list_pending()
    huge = "x" * 5000
    store.record_failure(pending, error=huge, backoff_seconds=0)

    # Error string is truncated; we read it via the underlying conn.
    cur = store._conn.execute("SELECT last_error FROM events")
    stored = cur.fetchone()[0]
    assert len(stored) == 1000


# --- dead-letter sweep ----------------------------------------------------


def test_dead_letter_marks_entries_older_than_threshold(store: SpoolStore) -> None:
    old = _event({"prompt": "old"})
    fresh = _event({"prompt": "fresh"})
    t0 = datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    store.append(event=old, stream="audit", now=t0)
    store.append(event=fresh, stream="audit", now=t0 + timedelta(hours=23))

    # Sweep at t0 + 24h with threshold = 24h.
    now = t0 + timedelta(hours=24, seconds=1)
    n = store.dead_letter_after(24 * 3600, now=now)

    assert n == 1
    pending = store.list_pending(now=now)
    assert len(pending) == 1
    assert pending[0].event.payload == {"prompt": "fresh"}


def test_dead_letter_does_not_resurface_entries(store: SpoolStore) -> None:
    ev = _event()
    t0 = datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    store.append(event=ev, stream="audit", now=t0)

    later = t0 + timedelta(hours=25)
    store.dead_letter_after(24 * 3600, now=later)
    assert store.list_pending(now=later) == []

    even_later = later + timedelta(hours=1)
    n = store.dead_letter_after(24 * 3600, now=even_later)
    assert n == 0  # already dead-lettered, not double-counted


# --- stats ---------------------------------------------------------------


def test_stats_counts_pending_acked_and_dead_lettered(store: SpoolStore) -> None:
    a = _event({"prompt": "a"})
    b = _event({"prompt": "b"})
    c = _event({"prompt": "c"})
    t0 = datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    store.append(event=a, stream="audit", now=t0)
    store.append(event=b, stream="audit", now=t0)
    store.append(event=c, stream="audit", now=t0)

    pending = store.list_pending(now=t0)
    store.ack(pending[:1])
    store.dead_letter_after(0, now=t0 + timedelta(seconds=1))  # mark all stale → unacked become DL

    s = store.stats()
    assert s.acked == 1
    assert s.dead_lettered == 2
    assert s.pending == 0


# --- vacuum --------------------------------------------------------------


def test_vacuum_acked_removes_old_rows_only(store: SpoolStore) -> None:
    ev = _event()
    t0 = datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    store.append(event=ev, stream="audit", now=t0)
    store.ack(store.list_pending(now=t0), now=t0)

    just_after = t0 + timedelta(hours=1)
    n = store.vacuum_acked(24 * 3600, now=just_after)
    assert n == 0  # too fresh

    later = t0 + timedelta(hours=25)
    n = store.vacuum_acked(24 * 3600, now=later)
    assert n == 1


# --- evict_to (spool size cap) -------------------------------------------


def test_evict_to_removes_oldest_when_over_byte_cap(store: SpoolStore) -> None:
    """Append enough rows that the DB exceeds a small cap, then evict.

    Caps in the few-KB range force eviction within a fast test. We assert
    that the count drops (not the file size, which SQLite VACUUM affects
    non-deterministically across versions)."""
    big_payload = {"prompt": "x" * 1000}
    for _ in range(50):
        store.append(event=_event(big_payload), stream="audit")

    pending_before = len(store.list_pending(limit=200))
    assert pending_before == 50

    # Aggressively low cap so eviction has to remove rows.
    evicted = store.evict_to(byte_cap=4096)

    pending_after = len(store.list_pending(limit=200))
    assert pending_after < pending_before
    assert evicted == pending_before - pending_after


def test_evict_to_no_op_when_under_cap(store: SpoolStore) -> None:
    store.append(event=_event(), stream="audit")
    evicted = store.evict_to(byte_cap=10 * 1024 * 1024)  # 10 MB, generously over
    assert evicted == 0
    assert len(store.list_pending()) == 1


def test_evict_to_does_not_remove_acked_rows(store: SpoolStore) -> None:
    """Acked rows are vacuumed by `vacuum_acked`, not `evict_to`. Eviction
    targets unacked rows because those are the ones still owing AgentCore
    a write — losing them is the actual data loss."""
    ev = _event()
    store.append(event=ev, stream="audit")
    store.ack(store.list_pending())

    # Trigger eviction with an aggressive cap; nothing left to evict.
    store.evict_to(byte_cap=1)
    s = store.stats()
    assert s.acked == 1
    assert s.pending == 0


# --- dead letter listing --------------------------------------------------


def test_list_dead_lettered_returns_recent_entries(store: SpoolStore) -> None:
    ev = _event()
    t0 = datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    store.append(event=ev, stream="audit", now=t0)
    entry = store.list_pending(now=t0)[0]
    store.record_failure([entry], error="timeout", backoff_seconds=60, now=t0)
    store.dead_letter_after(threshold_seconds=0, now=t0 + timedelta(hours=25))

    dead = store.list_dead_lettered()
    assert len(dead) == 1
    assert dead[0].event_id == str(ev.event_id)
    assert dead[0].last_error == "timeout"
