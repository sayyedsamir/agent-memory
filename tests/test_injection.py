"""Injection tests against a fake memory-service client."""

from __future__ import annotations

from agent_memory.backend.types import MemoryRecord
from agent_memory.injection import profile, topical


def _rec(text, rid="r1", score=None):
    return MemoryRecord(record_id=rid, text=text, namespaces=[], metadata={}, score=score)


class FakeClient:
    def __init__(self, *, prefs=None, semantic=None, raise_list=False, raise_search=False):
        self._prefs = prefs or []
        self._semantic = semantic or []
        self.raise_list = raise_list
        self.raise_search = raise_search
        self.search_calls: list[dict] = []

    def list_memories(self, *, actor_id, type, project_id=None, limit=20):
        if self.raise_list:
            raise RuntimeError("service down")
        return self._prefs if type == "preference" else []

    def search_memories(self, *, actor_id, query, type="semantic", project_id=None, top_k=3):
        self.search_calls.append({"query": query, "project_id": project_id, "top_k": top_k})
        if self.raise_search:
            raise RuntimeError("service down")
        return self._semantic


# --- profile ---------------------------------------------------------------


def test_profile_empty():
    result = profile(actor_id="alice", client=FakeClient(prefs=[]))
    assert result.block is None
    assert result.status == "empty"


def test_profile_ok():
    client = FakeClient(prefs=[_rec("prefers pytest", "p1"), _rec("uses tabs", "p2")])
    result = profile(actor_id="alice", client=client)
    assert result.status == "ok:2"
    assert '<remembered source="profile">' in result.block
    assert "- prefers pytest" in result.block
    assert result.ids == ["p1", "p2"]


def test_profile_retrieval_failure_is_soft():
    result = profile(actor_id="alice", client=FakeClient(raise_list=True))
    assert result.block is None
    assert result.status == "retrieval_failed:RuntimeError"


def test_profile_budget_truncates():
    client = FakeClient(prefs=[_rec("x" * 100, "p1"), _rec("y" * 100, "p2")])
    result = profile(actor_id="alice", client=client, char_budget=120)
    assert result.status == "ok:1"  # second record overflows the budget


# --- topical ---------------------------------------------------------------


def test_topical_empty_prompt():
    assert topical(actor_id="a", project_id="p", prompt="  ", client=FakeClient()) is None


def test_topical_search_failure_is_soft():
    out = topical(actor_id="a", project_id="p", prompt="hi", client=FakeClient(raise_search=True))
    assert out is None


def test_topical_ok_passes_query_and_project():
    client = FakeClient(semantic=[_rec("uses redis", "s1", score=0.9)])
    out = topical(actor_id="a", project_id="proj", prompt="cache?", client=client)
    assert '<remembered source="topical">' in out
    assert "- uses redis" in out
    assert client.search_calls[0]["query"] == "cache?"
    assert client.search_calls[0]["project_id"] == "proj"


def test_topical_dedups_excluded_ids():
    client = FakeClient(semantic=[_rec("already shown", "dup")])
    out = topical(actor_id="a", project_id="p", prompt="hi", client=client, excluded_ids={"dup"})
    assert out is None


def test_topical_reredacts_secrets():
    secret = "token is ghp_" + "a" * 36
    client = FakeClient(semantic=[_rec(secret, "s1")])
    out = topical(actor_id="a", project_id="p", prompt="hi", client=client)
    assert "ghp_" not in out
    assert "REDACTED" in out
