"""Dashboard tests against a fake memory-service client."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from agent_memory.backend.namespace import EventFilter
from agent_memory.backend.types import MemoryRecord
from agent_memory.config import Config
from agent_memory.dashboard.app import DashboardContext, create_app
from agent_memory.dashboard.audit import group_sessions, parse_audit_record, sort_events
from agent_memory.dashboard.service import ApiError, DashboardService


# --- fake service client ---------------------------------------------------


class FakeClient:
    def __init__(self, *, prefs=None, semantic=None, summary=None, events=None, reachable=True):
        self._by_type = {
            "preference": prefs or [],
            "semantic": semantic or [],
            "summary": summary or [],
        }
        self._events = events or []
        self._reachable = reachable
        self.upserts, self.updates, self.deletes = [], [], []

    def ping(self):
        return self._reachable

    def list_memories(self, *, actor_id, type, project_id=None, limit=20):
        return self._by_type.get(type, [])

    def search_memories(self, *, actor_id, query, type="semantic", project_id=None, top_k=3):
        return self._by_type["semantic"]

    def query_events(self, filt: EventFilter, *, since=None, limit=100):
        if filt.session_id:
            return [e for e in self._events if str(e["session_id"]) == filt.session_id]
        return self._events

    def upsert_memory(self, **kw): self.upserts.append(kw); return "new-id"
    def update_memory(self, **kw): self.updates.append(kw)
    def delete_memory(self, *, memory_id): self.deletes.append(memory_id)
    def close(self): pass


class FakeEmbedderUnused:  # not used; the service embeds, clients don't
    pass


def _rec(text, rid="r1", score=None):
    return MemoryRecord(record_id=rid, text=text, namespaces=[], metadata={}, score=score)


def _event(eid, sid, etype="user_prompt", prompt="hi"):
    return {
        "event_id": eid, "actor_id": "alice", "project_id": "proj",
        "session_id": sid, "event_type": etype,
        "event_ts": datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        "payload": {"prompt": prompt} if etype == "user_prompt" else {},
        "metadata": {"harness": "claude_code"},
    }


def _service(client=None, tmp_path=None):
    return DashboardService(
        config=Config(service_url="http://x"),
        client=client or FakeClient(),
        actor_id="alice", project_id="proj",
        project_root=tmp_path or Path("/tmp"),
    )


# --- service: overview / config -------------------------------------------


def test_overview_reports_service_and_spool(tmp_path):
    svc = _service(client=FakeClient(prefs=[_rec("prefers pytest")]), tmp_path=tmp_path)
    ov = svc.overview()
    assert ov["service"]["reachable"] is True
    assert "spool" in ov
    assert ov["scope"]["actor_id"] == "alice"
    assert ov["injection_preview"]["status"].startswith("ok")


def test_configuration_exposes_client_shape(tmp_path):
    cfg = _service(tmp_path=tmp_path).configuration()
    assert cfg["service_url_set"] is True
    assert "database_url_set" not in cfg


# --- service: memories -----------------------------------------------------


def test_list_memories_profile():
    svc = _service(client=FakeClient(prefs=[_rec("prefers pytest", "p1")]))
    out = svc.list_memories(kind="profile")
    assert out["records"][0]["text"] == "prefers pytest"


def test_list_memories_semantic_search_path():
    svc = _service(client=FakeClient(semantic=[_rec("uses redis", "s1", 0.9)]))
    out = svc.list_memories(kind="semantic", query="cache")
    assert out["records"][0]["text"] == "uses redis"


def test_list_memories_semantic_list_path():
    svc = _service(client=FakeClient(semantic=[_rec("uses redis", "s1")]))
    out = svc.list_memories(kind="semantic")  # no query → list
    assert out["records"][0]["memory_id"] == "s1"


def test_list_memories_invalid_kind():
    with pytest.raises(ApiError):
        _service().list_memories(kind="bogus")


def test_pin_update_delete_roundtrip():
    client = FakeClient()
    svc = _service(client=client)
    assert svc.pin_memory(content="always rebase", scope="project")["memory_id"] == "new-id"
    assert client.upserts[0]["pinned"] is True
    svc.update_memory(memory_id="m1", content="x")
    assert client.updates[0]["content"] == "x"
    svc.delete_memory(memory_id="m1")
    assert client.deletes == ["m1"]


# --- service: audit --------------------------------------------------------


def test_audit_sessions_groups(tmp_path):
    events = [_event("e1", "sess-1"), _event("e2", "sess-1", "stop")]
    svc = _service(client=FakeClient(events=events), tmp_path=tmp_path)
    out = svc.audit_sessions(hide_noise=False)
    assert out["total_events"] == 2
    assert out["sessions"][0]["session_id"] == "sess-1"
    assert out["sessions"][0]["event_count"] == 2


def test_audit_session_timeline():
    events = [_event("e1", "sess-9", prompt="do the thing")]
    svc = _service(client=FakeClient(events=events))
    detail = svc.audit_session("sess-9")
    assert detail["events"][0]["summary"] == "do the thing"
    assert detail["error"] is None


# --- audit helpers (pure) --------------------------------------------------


def test_parse_audit_record_from_event_row():
    view = parse_audit_record(_event("e1", "sess-1", prompt="hello"))
    assert view.event_type == "user_prompt"
    assert view.session_id == "sess-1"
    assert view.harness == "claude_code"
    assert view.summary == "hello"


def test_group_and_sort():
    events = [parse_audit_record(_event(f"e{i}", "s", prompt=f"p{i}")) for i in range(3)]
    sessions = group_sessions(events)
    assert sessions[0].event_count == 3
    assert [e.event_id for e in sort_events(events)] == ["e0", "e1", "e2"]


# --- app (Starlette) -------------------------------------------------------


@pytest.fixture
def dashboard_app(monkeypatch, tmp_path):
    cfg = Config(service_url="http://x")
    client = FakeClient(prefs=[_rec("prefers pytest", "p1")], events=[_event("e1", "sess-1")])

    def _load(cls, c, *, project_root):
        return DashboardContext(
            config=cfg, project_root=project_root,
            default_actor="alice", default_project="proj", client=client,
        )

    monkeypatch.setattr(DashboardContext, "load", classmethod(_load))
    return create_app(cfg, project_root=tmp_path)


def test_app_overview_endpoint(dashboard_app):
    resp = TestClient(dashboard_app).get("/api/overview")
    assert resp.status_code == 200
    assert resp.json()["service"]["reachable"] is True


def test_app_config_endpoint(dashboard_app):
    resp = TestClient(dashboard_app).get("/api/config")
    assert resp.status_code == 200
    assert resp.json()["service_url_set"] is True
