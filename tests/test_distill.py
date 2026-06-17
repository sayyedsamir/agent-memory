"""Distillation orchestration: spool extraction turns -> memory_write rows."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from agent_memory.config import Config, ReasoningConfig
from agent_memory.distill import run_distill
from agent_memory.events import CanonicalEvent
from agent_memory.spool.store import SpoolStore


def _cfg() -> Config:
    # database_url=None -> distill skips the existing-memory PG lookup.
    return Config(database_url=None, reasoning=ReasoningConfig(provider_chain=("gateway",)))


@pytest.fixture
def store(tmp_path: Path) -> SpoolStore:
    s = SpoolStore(tmp_path / "spool.db")
    yield s
    s.close()


def _user_prompt(session_id, prompt) -> CanonicalEvent:
    return CanonicalEvent(
        actor_id="alice@example.com", project_id="acme/repo",
        session_id=session_id, event_type="user_prompt", payload={"prompt": prompt},
    )


def test_distill_enqueues_candidates_and_acks_extraction(store):
    sid = uuid4()
    store.append(event=_user_prompt(sid, "we use redis for caching"), stream="extraction")
    store.append(event=_user_prompt(sid, "and pytest for tests"), stream="extraction")

    seen = {}

    def gateway_chat(model, system, user):
        seen["user"] = user
        return (
            '[{"type":"semantic","content":"uses redis for caching","project_scoped":true},'
            '{"type":"preference","content":"prefers pytest","project_scoped":false}]'
        )

    rc = run_distill(
        session_id=str(sid), harness=None, config=_cfg(), store=store,
        gateway_chat=gateway_chat,
    )
    assert rc == 0

    # extraction turns consumed
    assert store.list_by_session(stream="extraction", session_id=str(sid)) == []
    # both turns are in the transcript handed to the model
    assert "redis" in seen["user"] and "pytest" in seen["user"]

    pending = store.list_pending()
    mw = [e for e in pending if e.stream == "memory_write"]
    assert len(mw) == 2
    payloads = {e.payload["content"]: e.payload for e in mw}
    assert payloads["uses redis for caching"]["project_id"] == "acme/repo"  # project_scoped
    assert payloads["uses redis for caching"]["actor_id"] == "alice@example.com"
    assert payloads["prefers pytest"]["project_id"] is None  # actor-global


def test_distill_no_turns_is_noop(store):
    sid = uuid4()
    rc = run_distill(session_id=str(sid), harness=None, config=_cfg(), store=store,
                     gateway_chat=lambda *a: "[]")
    assert rc == 0
    assert store.list_pending() == []


def test_distill_only_reads_its_session(store):
    sid_a, sid_b = uuid4(), uuid4()
    store.append(event=_user_prompt(sid_a, "session A fact"), stream="extraction")
    store.append(event=_user_prompt(sid_b, "session B fact"), stream="extraction")

    captured = {}

    def gateway_chat(model, system, user):
        captured["user"] = user
        return '[{"type":"summary","content":"summary of A"}]'

    run_distill(session_id=str(sid_a), harness=None, config=_cfg(), store=store,
                gateway_chat=gateway_chat)

    assert "session A fact" in captured["user"]
    assert "session B fact" not in captured["user"]
    # session B's extraction row is untouched
    assert len(store.list_by_session(stream="extraction", session_id=str(sid_b))) == 1


def test_distill_empty_candidates_still_acks(store):
    sid = uuid4()
    store.append(event=_user_prompt(sid, "nothing notable"), stream="extraction")

    run_distill(session_id=str(sid), harness=None, config=_cfg(), store=store,
                gateway_chat=lambda *a: "[]")

    assert store.list_by_session(stream="extraction", session_id=str(sid)) == []
    assert [e for e in store.list_pending() if e.stream == "memory_write"] == []
