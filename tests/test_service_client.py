"""MemoryServiceClient driven through the real server app (in-process).

Starlette's TestClient is an httpx.Client subclass, so we inject it straight
into MemoryServiceClient — exercising client serialization + server parsing
end-to-end with no network and no DB (a fake service stands in for Postgres).
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

from starlette.testclient import TestClient

from agent_memory.backend.namespace import EventFilter
from agent_memory.backend.service_client import MemoryServiceClient
from agent_memory.server.app import create_server_app
from tests.test_server import FakeService


def _make(svc=None):
    svc = svc or FakeService()
    http = TestClient(create_server_app(svc))
    return MemoryServiceClient(client=http), svc


def test_ping():
    client, _ = _make()
    assert client.ping() is True


def test_ping_false_on_unreachable():
    client, _ = _make(FakeService(ping_ok=False))
    assert client.ping() is False


def test_insert_events_roundtrips_uuid_datetime():
    client, svc = _make()
    eid, sid = uuid4(), uuid4()
    n = client.insert_events([{
        "event_id": eid, "session_id": sid, "event_ts": datetime.now(timezone.utc),
        "actor_id": "alice", "project_id": "proj", "event_type": "user_prompt",
        "payload": {"prompt": "hi"}, "metadata": {},
    }])
    assert n == 1
    # server parsed the serialized strings back to real types
    assert isinstance(svc.events[0]["event_id"], UUID)
    assert isinstance(svc.events[0]["event_ts"], datetime)


def test_insert_events_empty_noop():
    client, svc = _make()
    assert client.insert_events([]) == 0
    assert svc.events == []


def test_upsert_memory_sends_content_no_embedding():
    client, svc = _make()
    rid = client.upsert_memory(actor_id="alice", type="semantic", content="uses redis",
                               project_id="proj", pinned=True)
    assert rid == "mem-1"
    assert svc.memories[0]["content"] == "uses redis"
    assert "embedding" not in svc.memories[0]  # client never sends vectors


def test_search_memories_returns_records():
    client, svc = _make()
    hits = client.search_memories(actor_id="alice", query="cache", project_id="proj")
    assert hits[0].record_id == "s1"
    assert hits[0].text == "uses redis"
    assert hits[0].score == 0.9
    assert svc.searched[0]["query"] == "cache"


def test_list_memories_returns_records():
    client, _ = _make()
    recs = client.list_memories(actor_id="alice", type="preference")
    assert recs[0].text == "prefers pytest"


def test_query_events():
    client, _ = _make()
    rows = client.query_events(EventFilter(actor_id="alice", project_id="proj"))
    assert rows[0]["actor_id"] == "alice"


def test_update_and_delete():
    client, svc = _make()
    client.update_memory(memory_id="m1", content="x")
    assert svc.updated[0]["content"] == "x"
    client.delete_memory(memory_id="m1")
    assert svc.deleted == ["m1"]
