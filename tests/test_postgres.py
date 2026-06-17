"""PostgresClient tests.

Two layers:
- Fake-cursor unit tests verify SQL shape, parameter ordering, and row→record
  mapping without a database (so they run everywhere, including Docker-less CI).
- `pg`-marked round-trip tests exercise real SQL + pgvector against a live DB;
  they auto-skip when AGENT_MEMORY_TEST_DATABASE_URL is unset.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from agent_memory.backend.namespace import EventFilter
from agent_memory.backend.postgres import PostgresClient, content_hash


# ---------------------------------------------------------------------------
# Fake connection / cursor
# ---------------------------------------------------------------------------


class FakeCursor:
    def __init__(self, conn: "FakeConn"):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._conn.executed.append((sql, params))

    def executemany(self, sql, params=None):
        self._conn.executed.append((sql, list(params) if params else params))

    def fetchone(self):
        return self._conn.fetchone_result

    def fetchall(self):
        return list(self._conn.fetchall_result)

    @property
    def description(self):
        return self._conn.description


class FakeConn:
    def __init__(self):
        self.executed: list[tuple] = []
        self.committed = 0
        self.fetchone_result = None
        self.fetchall_result: list[tuple] = []
        self.description = None

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.committed += 1

    # convenience
    @property
    def last_sql(self) -> str:
        return self.executed[-1][0]

    @property
    def last_params(self):
        return self.executed[-1][1]


def _client(conn: FakeConn) -> PostgresClient:
    return PostgresClient(conn=conn, register_vector=False)


# ---------------------------------------------------------------------------
# content_hash
# ---------------------------------------------------------------------------


def test_content_hash_normalizes():
    assert content_hash("I prefer pytest") == content_hash("i   prefer\nPYTEST")
    assert content_hash("a") != content_hash("b")


# ---------------------------------------------------------------------------
# insert_events
# ---------------------------------------------------------------------------


def test_insert_events_empty_is_noop():
    conn = FakeConn()
    assert _client(conn).insert_events([]) == 0
    assert conn.executed == []


def test_insert_events_wraps_json_and_conflicts():
    conn = FakeConn()
    row = {
        "event_id": uuid4(),
        "actor_id": "alice",
        "project_id": "proj",
        "session_id": uuid4(),
        "event_type": "user_prompt",
        "event_ts": datetime.now(timezone.utc),
        "payload": {"prompt": "hi"},
        "metadata": {"harness": "claude_code"},
    }
    n = _client(conn).insert_events([row])
    assert n == 1
    sql, params = conn.executed[0]
    assert "ON CONFLICT (event_id) DO NOTHING" in sql
    assert isinstance(params[0]["payload"], Jsonb)
    assert isinstance(params[0]["metadata"], Jsonb)
    assert params[0]["schema_version"] == "1"
    assert conn.committed == 1


# ---------------------------------------------------------------------------
# upsert_memory
# ---------------------------------------------------------------------------


def test_upsert_memory_returns_id_and_passes_embedding():
    conn = FakeConn()
    conn.fetchone_result = ("11111111-1111-1111-1111-111111111111",)
    rid = _client(conn).upsert_memory(
        actor_id="alice",
        type="semantic",
        content="uses JWT auth",
        embedding=[0.1, 0.2, 0.3],
        project_id="proj",
        source={"session_id": "s1"},
    )
    assert rid == "11111111-1111-1111-1111-111111111111"
    sql, params = conn.executed[0]
    assert "ON CONFLICT" in sql and "RETURNING id" in sql
    # embedding wrapped as a pgvector Vector (float32) for SQL adaptation
    assert params[4].to_list() == pytest.approx([0.1, 0.2, 0.3])
    # content_hash computed from content
    assert params[8] == content_hash("uses JWT auth")
    assert conn.committed == 1


def test_upsert_memory_null_embedding():
    conn = FakeConn()
    conn.fetchone_result = ("id",)
    _client(conn).upsert_memory(actor_id="a", type="preference", content="x")
    _, params = conn.executed[0]
    assert params[4] is None


# ---------------------------------------------------------------------------
# list_memories
# ---------------------------------------------------------------------------


def test_list_memories_maps_rows_and_orders():
    conn = FakeConn()
    conn.fetchall_result = [
        ("id-1", "prefers tabs", {"k": "v"}, "preference", None, datetime(2026, 1, 1)),
    ]
    records = _client(conn).list_memories(actor_id="alice", type="preference")
    assert len(records) == 1
    r = records[0]
    assert r.record_id == "id-1"
    assert r.text == "prefers tabs"
    assert r.metadata == {"k": "v"}
    assert r.score is None
    sql, params = conn.executed[0]
    assert "ORDER BY pinned DESC, strength DESC" in sql
    assert "(project_id = %s OR project_id IS NULL)" not in sql  # no project filter
    assert params == ["alice", "preference", 20]


def test_list_memories_project_clause():
    conn = FakeConn()
    conn.fetchall_result = []
    _client(conn).list_memories(actor_id="alice", type="semantic", project_id="proj", limit=5)
    sql, params = conn.executed[0]
    assert "(project_id = %s OR project_id IS NULL)" in sql
    assert params == ["alice", "semantic", "proj", 5]


# ---------------------------------------------------------------------------
# search_memories
# ---------------------------------------------------------------------------


def test_search_memories_param_order_and_score():
    conn = FakeConn()
    conn.fetchall_result = [
        ("id-9", "uses redis", {}, "semantic", "proj", datetime(2026, 1, 1), 0.87),
    ]
    emb = [0.5, 0.5]
    records = _client(conn).search_memories(
        actor_id="alice", query_embedding=emb, project_id="proj", top_k=3
    )
    assert records[0].score == pytest.approx(0.87)
    sql, params = conn.executed[0]
    assert "embedding <=> %s" in sql
    assert "ORDER BY embedding <=> %s" in sql
    # emb appears as both the score expr and the order expr (first and second-to-last),
    # wrapped as a pgvector Vector so psycopg adapts it to the SQL `vector` type
    assert params[0].to_list() == pytest.approx(emb)
    assert params[1] == "alice"
    assert params[2] == "semantic"
    assert params[3] == "proj"
    assert params[4].to_list() == pytest.approx(emb)
    assert params[5] == 3


def test_search_memories_no_project():
    conn = FakeConn()
    conn.fetchall_result = []
    _client(conn).search_memories(actor_id="a", query_embedding=[1.0], top_k=2)
    sql, params = conn.executed[0]
    assert "(project_id = %s OR project_id IS NULL)" not in sql
    assert params[0].to_list() == pytest.approx([1.0])
    assert params[1:3] == ["a", "semantic"]
    assert params[3].to_list() == pytest.approx([1.0])
    assert params[4] == 2


# ---------------------------------------------------------------------------
# update / delete
# ---------------------------------------------------------------------------


def test_update_memory_recomputes_hash_on_content():
    conn = FakeConn()
    _client(conn).update_memory(memory_id="m1", content="new text", embedding=[0.1])
    sql, params = conn.executed[0]
    assert "content = %s" in sql and "content_hash = %s" in sql and "embedding = %s" in sql
    assert content_hash("new text") in params
    assert params[-1] == "m1"


def test_update_memory_metadata_only():
    conn = FakeConn()
    _client(conn).update_memory(memory_id="m1", metadata={"a": 1})
    sql, params = conn.executed[0]
    assert "content =" not in sql
    assert isinstance(params[0], Jsonb)


def test_delete_memory():
    conn = FakeConn()
    _client(conn).delete_memory(memory_id="m1")
    sql, params = conn.executed[0]
    assert sql.strip().startswith("DELETE FROM memories")
    assert params == ("m1",)
    assert conn.committed == 1


# ---------------------------------------------------------------------------
# query_events
# ---------------------------------------------------------------------------


def test_query_events_builds_filters():
    conn = FakeConn()
    conn.description = [("event_id",), ("actor_id",)]
    conn.fetchall_result = [("e1", "alice")]
    rows = _client(conn).query_events(
        EventFilter(actor_id="alice", project_id="proj"), limit=10
    )
    assert rows == [{"event_id": "e1", "actor_id": "alice"}]
    sql, params = conn.executed[0]
    assert "actor_id = %s" in sql and "project_id = %s" in sql
    assert params == ["alice", "proj", 10]


def test_query_events_session_cast():
    conn = FakeConn()
    conn.description = [("event_id",)]
    conn.fetchall_result = []
    sid = str(uuid4())
    _client(conn).query_events(EventFilter(session_id=sid))
    sql, params = conn.executed[0]
    assert "session_id = %s::uuid" in sql
    assert params == [sid, 100]


# ---------------------------------------------------------------------------
# Integration: real Postgres round-trips
# ---------------------------------------------------------------------------


@pytest.mark.pg
def test_roundtrip_memory_and_search(pg_conn):
    client = PostgresClient(conn=pg_conn)
    dims = 1536

    def vec(seed: float):
        # Cosine similarity ignores magnitude, so the seed must change the
        # vector's DIRECTION — collinear vectors like [0.1]*n and [0.9]*n both
        # score 1.0 and tie. One-hot on a seed-derived index keeps each distinct.
        v = [0.0] * dims
        v[int(round(seed * 10))] = 1.0
        return v

    client.upsert_memory(
        actor_id="alice", type="semantic", content="auth uses JWT middleware",
        embedding=vec(0.1), project_id="proj",
    )
    client.upsert_memory(
        actor_id="alice", type="semantic", content="db is postgres",
        embedding=vec(0.9), project_id="proj",
    )

    hits = client.search_memories(
        actor_id="alice", query_embedding=vec(0.1), project_id="proj", top_k=2
    )
    assert hits and hits[0].text == "auth uses JWT middleware"
    assert hits[0].score is not None

    # dedup: same content bumps strength, doesn't duplicate
    client.upsert_memory(
        actor_id="alice", type="semantic", content="auth uses JWT middleware",
        embedding=vec(0.1), project_id="proj",
    )
    listed = client.list_memories(actor_id="alice", type="semantic", project_id="proj", limit=50)
    assert sum(1 for r in listed if r.text == "auth uses JWT middleware") == 1


@pytest.mark.pg
def test_roundtrip_events(pg_conn):
    client = PostgresClient(conn=pg_conn)
    eid = uuid4()
    sid = uuid4()
    client.insert_events([{
        "event_id": eid, "actor_id": "alice", "project_id": "proj",
        "session_id": sid, "event_type": "user_prompt",
        "event_ts": datetime.now(timezone.utc), "payload": {"prompt": "hi"},
        "metadata": {"harness": "claude_code"},
    }])
    # idempotent replay
    client.insert_events([{
        "event_id": eid, "actor_id": "alice", "project_id": "proj",
        "session_id": sid, "event_type": "user_prompt",
        "event_ts": datetime.now(timezone.utc), "payload": {"prompt": "hi"},
        "metadata": {},
    }])
    rows = client.query_events(EventFilter(actor_id="alice"))
    assert len(rows) == 1
    assert rows[0]["payload"] == {"prompt": "hi"}
