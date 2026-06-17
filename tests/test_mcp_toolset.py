"""`AgentMemoryToolset`: the five MCP tool methods, against a fake client.

Toolset is built with explicit actor_id/project_id plus an injected fake
memory-service client. No embedder client-side — the service embeds.
"""

from __future__ import annotations

import pytest

from agent_memory.backend.types import MemoryRecord
from agent_memory.config import Config
from agent_memory.mcp_toolset import AgentMemoryToolset, PinResult


class FakeClient:
    def __init__(self, *, prefs=None, semantic=None):
        self._prefs = prefs or []
        self._semantic = semantic or []
        self.searched: list[dict] = []
        self.upserts: list[dict] = []
        self.updates: list[dict] = []
        self.deletes: list[str] = []

    def list_memories(self, *, actor_id, type, project_id=None, limit=20):
        return self._prefs if type == "preference" else self._semantic

    def search_memories(self, *, actor_id, query, type="semantic", project_id=None, top_k=3):
        self.searched.append({"query": query, "project_id": project_id})
        return self._semantic

    def upsert_memory(self, **kwargs):
        self.upserts.append(kwargs)
        return "new-id"

    def update_memory(self, **kwargs):
        self.updates.append(kwargs)

    def delete_memory(self, *, memory_id):
        self.deletes.append(memory_id)


def _toolset(client=None):
    return AgentMemoryToolset(
        config=Config(service_url="http://x"),
        client=client or FakeClient(),
        actor_id="alice",
        project_id="acme/repo",
    )


def _rec(text, rid="r1", score=0.8):
    return MemoryRecord(record_id=rid, text=text, namespaces=[], metadata={}, score=score)


# --- read tools ------------------------------------------------------------


def test_search_memory_passes_query_text():
    client = FakeClient(semantic=[_rec("uses redis", "s1")])
    out = _toolset(client).search_memory(query="cache layer?")
    assert client.searched[0]["query"] == "cache layer?"
    assert out[0]["memory_id"] == "s1"
    assert out[0]["text"] == "uses redis"


def test_search_memory_empty_query_skips():
    client = FakeClient()
    assert _toolset(client).search_memory(query="   ") == []
    assert client.searched == []


def test_search_memory_reredacts():
    secret = "ghp_" + "b" * 36
    out = _toolset(FakeClient(semantic=[_rec(secret, "s1")])).search_memory(query="token")
    assert "ghp_" not in out[0]["text"]


def test_profile_summary_lists_preferences():
    out = _toolset(FakeClient(prefs=[_rec("prefers pytest", "p1")])).profile_summary()
    assert out[0]["text"] == "prefers pytest"


# --- write tools -----------------------------------------------------------


def test_pin_memory_upserts_pinned_content():
    client = FakeClient()
    result = _toolset(client).pin_memory(content="always rebase", tags=["git"], scope="project")
    assert isinstance(result, PinResult)
    assert result.memory_id == "new-id"
    up = client.upserts[0]
    assert up["pinned"] is True
    assert up["type"] == "semantic"
    assert up["content"] == "always rebase"
    assert up["project_id"] == "acme/repo"
    assert "embedding" not in up  # server embeds
    assert up["metadata"]["tags"] == ["git"]


def test_pin_memory_actor_scope_has_null_project():
    client = FakeClient()
    _toolset(client).pin_memory(content="x", scope="actor")
    assert client.upserts[0]["project_id"] is None


def test_pin_memory_rejects_bad_scope():
    with pytest.raises(ValueError, match="scope"):
        _toolset().pin_memory(content="x", scope="org")


def test_pin_memory_rejects_empty():
    with pytest.raises(ValueError, match="non-empty"):
        _toolset().pin_memory(content="  ")


def test_update_memory_sends_content():
    client = FakeClient()
    _toolset(client).update_memory(memory_id="m1", content="new text")
    up = client.updates[0]
    assert up["content"] == "new text"
    assert "embedding" not in up


def test_update_memory_tags_only():
    client = FakeClient()
    _toolset(client).update_memory(memory_id="m1", tags=["x"])
    assert client.updates[0]["content"] is None
    assert client.updates[0]["metadata"] == {"tags": ["x"]}


def test_update_memory_requires_field():
    with pytest.raises(ValueError, match="at least one"):
        _toolset().update_memory(memory_id="m1")


def test_delete_memory():
    client = FakeClient()
    _toolset(client).delete_memory(memory_id="m1")
    assert client.deletes == ["m1"]
