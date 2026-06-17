"""Postgres + pgvector backend client — replaces AgentCoreClient.

Owns all SQL. Structured methods (not namespace strings) because memory reads
need an explicit ``type`` (preference/semantic/summary) that the old AgentCore
strategy-id namespaces carried implicitly and Postgres does not.

Embedding is the caller's job: every method takes vectors as parameters, so this
class stays a pure DB adapter (the EmbeddingClient lives in `embedding.py` and is
wired by the drainer / MCP layer). Returns the backend-neutral `MemoryRecord`.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any, Optional, Sequence

from agent_memory.backend.namespace import EventFilter
from agent_memory.backend.types import MemoryRecord, json_safe


log = logging.getLogger(__name__)


MemoryType = str  # "preference" | "semantic" | "summary"


def _to_vector(embedding: Sequence[float] | None) -> Any:
    """Wrap a float sequence as a pgvector ``Vector`` for psycopg adaptation.

    ``register_vector`` only teaches psycopg to adapt ``Vector`` / numpy arrays
    to the SQL ``vector`` type; a plain ``list`` is sent as ``double precision[]``
    and the ``<=>`` operator rejects it. Returns ``None`` untouched so callers
    can pass an absent embedding straight through.
    """
    if embedding is None:
        return None
    from pgvector import Vector

    return Vector(list(embedding))


def content_hash(content: str) -> str:
    """Normalised content hash for dedup: lowercase, collapse whitespace.

    Catches verbatim and trivially-reworded repeats ("I prefer pytest" vs
    "I  prefer   Pytest"). Near-duplicate (semantic) dedup is a drainer-side
    fast-follow, not this hash.
    """
    normalized = " ".join(content.lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _memory_record_from_row(
    row: tuple, *, with_score: bool = False
) -> MemoryRecord:
    """Map a SELECT row to a MemoryRecord.

    Column order is fixed by the queries below:
      (id, content, metadata, type, project_id, created_at[, score])
    """
    rid, content, metadata, mtype, project_id, created_at, *rest = row
    score = rest[0] if (with_score and rest) else None
    actor_seg = project_id or "global"
    return MemoryRecord(
        record_id=str(rid),
        text=content or "",
        namespaces=[f"/memories/{mtype}/{actor_seg}/"],
        metadata=json_safe(dict(metadata or {})),
        score=float(score) if score is not None else None,
        created_at=created_at,
    )


class PostgresClient:
    def __init__(
        self,
        *,
        conn: Any | None = None,
        database_url: str | None = None,
        register_vector: bool = True,
    ) -> None:
        if conn is None and database_url is None:
            raise ValueError("PostgresClient requires `conn` or `database_url`")
        self._owns_conn = conn is None
        self._database_url = database_url
        self._conn = conn
        self._register = register_vector
        if conn is not None and register_vector:
            self._try_register_vector(conn)

    @classmethod
    def from_config(cls, config: Any) -> "PostgresClient":
        if not config.database_url:
            raise ValueError("config.database_url is not set")
        return cls(database_url=config.database_url)

    # --- connection management --------------------------------------------

    @property
    def conn(self) -> Any:
        if self._conn is None:
            import psycopg

            # autocommit so a failed statement can't leave the long-lived
            # connection in an aborted-transaction state that bricks every
            # later request (InFailedSqlTransaction). Each method here is a
            # single statement (writes still call commit(), a no-op under
            # autocommit); insert_events relies on idempotent ON CONFLICT.
            self._conn = psycopg.connect(self._database_url, autocommit=True)
            if self._register:
                self._try_register_vector(self._conn)
        return self._conn

    def _try_register_vector(self, conn: Any) -> None:
        try:
            from pgvector.psycopg import register_vector

            register_vector(conn)
        except Exception as exc:  # fakes in unit tests, or extension missing
            log.debug("agent-memory: pgvector register skipped: %s", exc)

    def close(self) -> None:
        if self._owns_conn and self._conn is not None:
            self._conn.close()
            self._conn = None

    # --- write: audit events ----------------------------------------------

    def insert_events(self, rows: Sequence[dict]) -> int:
        """Idempotently insert audit-event rows. Returns the number processed.

        Each row dict carries: event_id (UUID), schema_version, actor_id,
        project_id, session_id (UUID), event_type, event_ts (datetime),
        payload (dict), metadata (dict), content_sha256 (str|None).
        ON CONFLICT (event_id) DO NOTHING — replay-safe.
        """
        items = list(rows)
        if not items:
            return 0
        from psycopg.types.json import Jsonb

        sql = """
            INSERT INTO events
                (event_id, schema_version, actor_id, project_id, session_id,
                 event_type, event_ts, payload, metadata, content_sha256)
            VALUES (%(event_id)s, %(schema_version)s, %(actor_id)s, %(project_id)s,
                    %(session_id)s, %(event_type)s, %(event_ts)s,
                    %(payload)s, %(metadata)s, %(content_sha256)s)
            ON CONFLICT (event_id) DO NOTHING
        """
        params = [
            {
                "event_id": r["event_id"],
                "schema_version": r.get("schema_version", "1"),
                "actor_id": r["actor_id"],
                "project_id": r["project_id"],
                "session_id": r["session_id"],
                "event_type": r["event_type"],
                "event_ts": r["event_ts"],
                "payload": Jsonb(r.get("payload") or {}),
                "metadata": Jsonb(r.get("metadata") or {}),
                "content_sha256": r.get("content_sha256"),
            }
            for r in items
        ]
        with self.conn.cursor() as cur:
            cur.executemany(sql, params)
        self.conn.commit()
        return len(items)

    # --- write: memories ---------------------------------------------------

    def upsert_memory(
        self,
        *,
        actor_id: str,
        type: MemoryType,
        content: str,
        embedding: Sequence[float] | None = None,
        project_id: Optional[str] = None,
        metadata: dict[str, Any] | None = None,
        strength: float = 1.0,
        pinned: bool = False,
        source: dict[str, Any] | None = None,
    ) -> str:
        """Insert a distilled memory, or bump an existing identical one.

        Dedup is the partial unique index on (actor, project, type, hash). On
        conflict we bump `strength` and refresh the embedding if a new one was
        supplied. Returns the row id (existing or new).
        """
        from psycopg.types.json import Jsonb

        ch = content_hash(content)
        sql = """
            INSERT INTO memories
                (actor_id, project_id, type, content, embedding, metadata,
                 strength, pinned, content_hash, source, valid_from)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (actor_id, COALESCE(project_id, ''), type, content_hash)
                WHERE valid_to IS NULL
            DO UPDATE SET
                strength = memories.strength + 0.1,
                updated_at = now(),
                pinned = memories.pinned OR EXCLUDED.pinned,
                embedding = COALESCE(EXCLUDED.embedding, memories.embedding)
            RETURNING id
        """
        params = (
            actor_id,
            project_id,
            type,
            content,
            _to_vector(embedding),
            Jsonb(metadata or {}),
            strength,
            pinned,
            ch,
            Jsonb(source or {}),
        )
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
        self.conn.commit()
        return str(row[0])

    def update_memory(
        self,
        *,
        memory_id: str,
        content: Optional[str] = None,
        embedding: Sequence[float] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Modify a memory. Recomputes content_hash when content changes; the
        caller must pass a fresh `embedding` if content changed (a stale
        embedding silently breaks retrieval)."""
        from psycopg.types.json import Jsonb

        sets = ["updated_at = now()"]
        params: list[Any] = []
        if content is not None:
            sets.append("content = %s")
            params.append(content)
            sets.append("content_hash = %s")
            params.append(content_hash(content))
        if embedding is not None:
            sets.append("embedding = %s")
            params.append(_to_vector(embedding))
        if metadata is not None:
            sets.append("metadata = %s")
            params.append(Jsonb(metadata))
        params.append(memory_id)
        sql = f"UPDATE memories SET {', '.join(sets)} WHERE id = %s"
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
        self.conn.commit()

    def delete_memory(self, *, memory_id: str) -> None:
        """Hard delete (privacy: a forgotten secret must not stay queryable)."""
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM memories WHERE id = %s", (memory_id,))
        self.conn.commit()

    # --- read: memories ----------------------------------------------------

    def list_memories(
        self,
        *,
        actor_id: str,
        type: MemoryType,
        project_id: Optional[str] = None,
        limit: int = 20,
    ) -> list[MemoryRecord]:
        """Exact list for profile() / profile_summary — no vector search.

        Pinned first, then strongest, then most recent. When `project_id` is
        given, returns project-scoped + actor-global (NULL project) rows.
        """
        params: list[Any] = [actor_id, type]
        project_clause = ""
        if project_id is not None:
            project_clause = "AND (project_id = %s OR project_id IS NULL)"
            params.append(project_id)
        params.append(max(1, limit))
        sql = f"""
            SELECT id, content, metadata, type, project_id, created_at
            FROM memories
            WHERE actor_id = %s AND type = %s AND valid_to IS NULL
            {project_clause}
            ORDER BY pinned DESC, strength DESC, updated_at DESC
            LIMIT %s
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [_memory_record_from_row(r) for r in rows]

    def search_memories(
        self,
        *,
        actor_id: str,
        query_embedding: Sequence[float],
        type: MemoryType = "semantic",
        project_id: Optional[str] = None,
        top_k: int = 3,
    ) -> list[MemoryRecord]:
        """pgvector cosine search. score = 1 - cosine_distance, higher better.

        When `project_id` is given, includes actor-global (NULL project) rows so
        cross-project preferences still surface.
        """
        emb = _to_vector(query_embedding)
        params: list[Any] = [emb, actor_id, type]
        project_clause = ""
        if project_id is not None:
            project_clause = "AND (project_id = %s OR project_id IS NULL)"
            params.append(project_id)
        params.append(emb)
        params.append(max(1, top_k))
        sql = f"""
            SELECT id, content, metadata, type, project_id, created_at,
                   1 - (embedding <=> %s) AS score
            FROM memories
            WHERE actor_id = %s AND type = %s AND valid_to IS NULL
              AND embedding IS NOT NULL
              {project_clause}
            ORDER BY embedding <=> %s
            LIMIT %s
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [_memory_record_from_row(r, with_score=True) for r in rows]

    # --- read: audit events ------------------------------------------------

    def query_events(
        self,
        filt: EventFilter,
        *,
        since: Optional[datetime] = None,
        limit: int = 100,
    ) -> list[dict]:
        """Query the events table for admin/dashboard. Newest first."""
        clauses = ["1=1"]
        params: list[Any] = []
        if filt.actor_id is not None:
            clauses.append("actor_id = %s")
            params.append(filt.actor_id)
        if filt.project_id is not None:
            clauses.append("project_id = %s")
            params.append(filt.project_id)
        if filt.session_id is not None:
            clauses.append("session_id = %s::uuid")
            params.append(filt.session_id)
        if since is not None:
            clauses.append("event_ts >= %s")
            params.append(since)
        params.append(max(1, limit))
        sql = f"""
            SELECT event_id, actor_id, project_id, session_id, event_type,
                   event_ts, payload, metadata
            FROM events
            WHERE {' AND '.join(clauses)}
            ORDER BY event_ts DESC
            LIMIT %s
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
