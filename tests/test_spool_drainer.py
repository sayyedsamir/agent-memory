"""Slice 09 — drainer behaviour against an in-process spool + mocked AgentCore."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from agent_memory.backend.agentcore import AgentCoreClient
from agent_memory.config import Config
from agent_memory.events import CanonicalEvent
from agent_memory.spool.drainer import (
    DEFAULT_BACKOFF_BASE,
    DEFAULT_MAX_BACKOFF,
    Drainer,
)
from agent_memory.spool.store import SpoolStore


# --- helpers --------------------------------------------------------------


def _event(payload: dict | None = None) -> CanonicalEvent:
    return CanonicalEvent(
        actor_id="alice@example.com",
        project_id="acme/repo",
        session_id=uuid4(),
        event_type="user_prompt",
        payload=payload or {"prompt": "hi"},
    )


def _config() -> Config:
    return Config(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123:memory/abc123",
        aws_region="us-west-2",
    )


@pytest.fixture
def store(tmp_path: Path) -> SpoolStore:
    s = SpoolStore(tmp_path / "spool.db")
    yield s
    s.close()


@pytest.fixture
def fake_client() -> MagicMock:
    fake = MagicMock()
    fake.batch_create_memory_records.return_value = {"successfulRecords": [], "failedRecords": []}
    fake.create_event.return_value = {"eventId": "evt"}
    return fake


@pytest.fixture
def drainer(store: SpoolStore, fake_client: MagicMock) -> Drainer:
    client = AgentCoreClient(_config(), boto_client=fake_client)
    return Drainer(store, client)


# --- empty drain ----------------------------------------------------------


def test_run_once_returns_zero_on_empty_spool(drainer: Drainer) -> None:
    assert drainer.run_once() == 0


# --- happy path: ship + ack ----------------------------------------------


def test_run_once_ships_audit_batch_and_acks(
    store: SpoolStore, drainer: Drainer, fake_client: MagicMock,
) -> None:
    a, b = _event({"prompt": "a"}), _event({"prompt": "b"})
    store.append(event=a, stream="audit")
    store.append(event=b, stream="audit")

    shipped = drainer.run_once()

    assert shipped == 2
    fake_client.batch_create_memory_records.assert_called_once()
    sent_records = fake_client.batch_create_memory_records.call_args.kwargs["records"]
    assert len(sent_records) == 2
    assert store.list_pending() == []  # both acked


def test_run_once_ships_extraction_one_at_a_time(
    store: SpoolStore, drainer: Drainer, fake_client: MagicMock,
) -> None:
    a, b = _event({"prompt": "a"}), _event({"prompt": "b"})
    store.append(event=a, stream="extraction")
    store.append(event=b, stream="extraction")

    shipped = drainer.run_once()

    assert shipped == 2
    assert fake_client.create_event.call_count == 2
    assert store.list_pending() == []


def test_extraction_uses_event_id_as_client_token(
    store: SpoolStore, drainer: Drainer, fake_client: MagicMock,
) -> None:
    ev = _event()
    store.append(event=ev, stream="extraction")

    drainer.run_once()

    kwargs = fake_client.create_event.call_args.kwargs
    assert kwargs["clientToken"] == str(ev.event_id)


# --- failure handling -----------------------------------------------------


def test_audit_batch_failure_records_failure_and_does_not_ack(
    store: SpoolStore, drainer: Drainer, fake_client: MagicMock,
) -> None:
    fake_client.batch_create_memory_records.side_effect = RuntimeError("Throttling")
    ev = _event()
    store.append(event=ev, stream="audit")

    shipped = drainer.run_once()

    assert shipped == 0
    # next_attempt_at advanced into the future → no longer pending right now.
    assert store.list_pending() == []
    later = store.list_pending(now=datetime.now(timezone.utc) + timedelta(hours=1))
    assert len(later) == 1
    assert later[0].attempt_count == 1


def test_extraction_failure_does_not_block_audit(
    store: SpoolStore, drainer: Drainer, fake_client: MagicMock,
) -> None:
    """Audit batch ships fine; extraction throws — audit still acked, extraction retried."""
    ev = _event()
    store.append(event=ev, stream="audit")
    store.append(event=ev, stream="extraction")
    fake_client.create_event.side_effect = RuntimeError("ValidationException")

    drainer.run_once()

    pending_now = store.list_pending()
    assert pending_now == []  # audit acked; extraction backed off into the future
    later = store.list_pending(now=datetime.now(timezone.utc) + timedelta(hours=1))
    assert [e.stream for e in later] == ["extraction"]


# --- backoff progression --------------------------------------------------


def test_backoff_doubles_per_attempt_until_max(drainer: Drainer) -> None:
    assert drainer._backoff_for(0) == DEFAULT_BACKOFF_BASE * 1
    assert drainer._backoff_for(1) == DEFAULT_BACKOFF_BASE * 2
    assert drainer._backoff_for(2) == DEFAULT_BACKOFF_BASE * 4
    assert drainer._backoff_for(3) == DEFAULT_BACKOFF_BASE * 8
    # eventually capped
    assert drainer._backoff_for(20) == DEFAULT_MAX_BACKOFF


# --- dead-letter sweep before draining ------------------------------------


def test_run_once_sweeps_stale_entries_before_shipping(
    store: SpoolStore, fake_client: MagicMock,
) -> None:
    client = AgentCoreClient(_config(), boto_client=fake_client)
    drainer = Drainer(store, client, dead_letter_after=10)

    # Append at t0; t0 + 1h is well past the 10s dead-letter threshold.
    t0 = datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    ev = _event()
    store.append(event=ev, stream="audit", now=t0)

    later = t0 + timedelta(hours=1)
    shipped = drainer.run_once(now=later)

    assert shipped == 0
    fake_client.batch_create_memory_records.assert_not_called()
    s = store.stats()
    assert s.dead_lettered == 1
    assert s.pending == 0


# --- drain_until_empty + run_forever --------------------------------------


def test_drain_until_empty_processes_all_then_exits(
    store: SpoolStore, drainer: Drainer, fake_client: MagicMock,
) -> None:
    for _ in range(3):
        store.append(event=_event(), stream="audit")
    for _ in range(2):
        store.append(event=_event(), stream="extraction")

    shipped = drainer.drain_until_empty()

    assert shipped == 5
    assert store.list_pending() == []


def test_run_forever_loops_until_stopped(
    drainer: Drainer, fake_client: MagicMock,
) -> None:
    """Sanity: run_forever calls run_once repeatedly between sleeps."""
    call_count = {"n": 0}

    def fake_sleep(_seconds):
        call_count["n"] += 1
        if call_count["n"] >= 3:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        drainer.run_forever(poll_interval=0.0, sleep_fn=fake_sleep)

    assert call_count["n"] >= 3


# --- idempotency on retry -------------------------------------------------


def test_retry_after_failure_uses_same_event_id(
    store: SpoolStore, drainer: Drainer, fake_client: MagicMock,
) -> None:
    """If extraction fails then later succeeds, the same `clientToken` is sent
    on both attempts — AgentCore can dedupe."""
    ev = _event()
    store.append(event=ev, stream="extraction")

    fake_client.create_event.side_effect = [RuntimeError("Throttling"), {"eventId": "ok"}]

    drainer.run_once()

    later = store.list_pending(now=datetime.now(timezone.utc) + timedelta(hours=1))
    assert len(later) == 1

    # Second drain at "later" — patches the effective `now` in record_failure
    # so the retry is due. Passing now=later to run_once.
    drainer.run_once(now=datetime.now(timezone.utc) + timedelta(hours=1))

    # Both attempts saw the same clientToken.
    tokens = [c.kwargs["clientToken"] for c in fake_client.create_event.call_args_list]
    assert tokens == [str(ev.event_id), str(ev.event_id)]
