"""Memory service HTTP app tests, against a fake MemoryService."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from starlette.testclient import TestClient

from agent_memory.backend.types import MemoryRecord
from agent_memory.server.app import create_server_app


class FakeService:
    def __init__(self, *, ping_ok=True):
        self.ping_ok = ping_ok
        self.events: list[dict] = []
        self.memories: list[dict] = []
        self.searched: list[dict] = []
        self.updated: list[dict] = []
        self.deleted: list[str] = []

    def ping(self):
        if not self.ping_ok:
            raise RuntimeError("db down")
        return True

    def insert_events(self, rows):
        self.events.extend(rows)
        return len(rows)

    def query_events(self, filt, *, since=None, limit=100):
        return [{
            "event_id": "e1", "actor_id": filt.actor_id, "project_id": filt.project_id,
            "session_id": "11111111-1111-1111-1111-111111111111",
            "event_type": "user_prompt", "event_ts": "2026-06-01T00:00:00+00:00",
            "payload": {"prompt": "hi"}, "metadata": {},
        }]

    def upsert_memory(self, **kw):
        self.memories.append(kw)
        return "mem-1"

    def update_memory(self, **kw):
        self.updated.append(kw)

    def delete_memory(self, *, memory_id):
        self.deleted.append(memory_id)

    def list_memories(self, **kw):
        return [MemoryRecord("p1", "prefers pytest", [], {}, None)]

    def search_memories(self, **kw):
        self.searched.append(kw)
        return [MemoryRecord("s1", "uses redis", ["/memories/semantic/proj/"], {}, 0.9)]


def _client(service=None):
    return TestClient(create_server_app(service or FakeService()))


def test_health_ok():
    assert _client().get("/health").json() == {"ok": True}


def test_health_unreachable_503():
    resp = _client(FakeService(ping_ok=False)).get("/health")
    assert resp.status_code == 503
    assert resp.json()["ok"] is False


def test_post_events_parses_uuid_and_datetime():
    svc = FakeService()
    eid, sid = uuid4(), uuid4()
    resp = _client(svc).post("/events", json={"rows": [{
        "event_id": str(eid), "session_id": str(sid),
        "event_ts": "2026-06-01T12:00:00+00:00", "actor_id": "alice",
        "project_id": "proj", "event_type": "user_prompt", "payload": {}, "metadata": {},
    }]})
    assert resp.json() == {"inserted": 1}
    row = svc.events[0]
    assert row["event_id"] == eid and isinstance(row["event_id"], UUID)
    assert row["event_ts"].year == 2026


def test_get_events():
    body = _client().get("/events", params={"actor": "alice"}).json()
    assert body["events"][0]["actor_id"] == "alice"


def test_post_memories_embeds_and_returns_id():
    svc = FakeService()
    resp = _client(svc).post("/memories", json={
        "actor_id": "alice", "type": "semantic", "content": "uses redis", "pinned": True,
    })
    assert resp.json() == {"id": "mem-1"}
    assert svc.memories[0]["content"] == "uses redis"
    assert svc.memories[0]["pinned"] is True


def test_post_memories_requires_content():
    resp = _client().post("/memories", json={"actor_id": "alice"})
    assert resp.status_code == 400


def test_get_memories_list():
    body = _client().get("/memories", params={"actor": "alice", "type": "preference"}).json()
    assert body["records"][0]["text"] == "prefers pytest"


def test_search_memories():
    svc = FakeService()
    body = _client(svc).post("/memories/search", json={"actor_id": "alice", "query": "cache"}).json()
    assert body["records"][0]["memory_id"] == "s1"
    assert body["records"][0]["score"] == 0.9
    assert svc.searched[0]["query"] == "cache"


def test_search_empty_query_returns_empty():
    body = _client().post("/memories/search", json={"actor_id": "alice", "query": ""}).json()
    assert body["records"] == []


def test_patch_and_delete():
    svc = FakeService()
    c = _client(svc)
    assert c.patch("/memories/m1", json={"content": "x"}).json()["updated"] is True
    assert svc.updated[0]["content"] == "x"
    assert c.delete("/memories/m1").json()["deleted"] is True
    assert svc.deleted == ["m1"]


# --- auth ------------------------------------------------------------------


def test_auth_required_when_token_set():
    app = create_server_app(FakeService(), token="secret")
    c = TestClient(app)
    assert c.post("/memories", json={"actor_id": "a", "content": "x"}).status_code == 401
    ok = c.post("/memories", json={"actor_id": "a", "content": "x"},
                headers={"Authorization": "Bearer secret"})
    assert ok.status_code == 200


def test_health_open_even_with_token():
    c = TestClient(create_server_app(FakeService(), token="secret"))
    assert c.get("/health").status_code == 200
