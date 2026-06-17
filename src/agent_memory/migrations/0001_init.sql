-- 0001_init: Postgres + pgvector backend schema.
--
-- Replaces AWS AgentCore Memory. Two tables:
--   events    -- full-fidelity audit stream (was /audit/{actor}/{project}/{session}/)
--   memories  -- distilled long-term store (was AgentCore strategy-extracted records)
--
-- pgvector provides the embedding column + HNSW cosine ANN index that AgentCore's
-- managed semantic search used to give us for free.

CREATE EXTENSION IF NOT EXISTS vector;

-- ---------------------------------------------------------------------------
-- events: full-fidelity audit. One row per CanonicalEvent. 1:1 with the spool
-- "audit" stream. event_id is the CanonicalEvent UUID, so the drainer's
-- INSERT ... ON CONFLICT (event_id) DO NOTHING makes replay idempotent.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS events (
    event_id        UUID PRIMARY KEY,
    schema_version  TEXT        NOT NULL DEFAULT '1',
    actor_id        TEXT        NOT NULL,
    project_id      TEXT        NOT NULL,
    session_id      UUID        NOT NULL,
    event_type      TEXT        NOT NULL,
    event_ts        TIMESTAMPTZ NOT NULL,
    payload         JSONB       NOT NULL,
    metadata        JSONB       NOT NULL DEFAULT '{}',
    content_sha256  TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS events_actor_project_session
    ON events (actor_id, project_id, session_id, event_ts);
CREATE INDEX IF NOT EXISTS events_session
    ON events (session_id);

-- ---------------------------------------------------------------------------
-- memories: distilled long-term records produced by the Stop-time distill pass.
--   type ∈ preference | semantic | summary
--   project_id NULL  -> actor-scoped (e.g. preferences/profile)
--   embedding NULL    -> not yet embedded (drainer embeds on persist)
--   valid_to NULL     -> currently valid; non-NULL -> superseded by re-distillation
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS memories (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    actor_id      TEXT        NOT NULL,
    project_id    TEXT,
    type          TEXT        NOT NULL,
    content       TEXT        NOT NULL,
    embedding     vector(1536),
    metadata      JSONB       NOT NULL DEFAULT '{}',
    strength      REAL        NOT NULL DEFAULT 1.0,
    pinned        BOOLEAN     NOT NULL DEFAULT FALSE,
    content_hash  TEXT        NOT NULL,
    source        JSONB       NOT NULL DEFAULT '{}',
    valid_from    TIMESTAMPTZ,
    valid_to      TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Dedup / idempotent-upsert target: one current row per (actor, project, type, content).
-- COALESCE(project_id,'') so actor-scoped (NULL project) rows dedup correctly.
CREATE UNIQUE INDEX IF NOT EXISTS memories_dedup
    ON memories (actor_id, COALESCE(project_id, ''), type, content_hash)
    WHERE valid_to IS NULL;

-- HNSW cosine ANN for retrieve_memory_records / search_memory.
-- score = 1 - (embedding <=> query). Partial index keeps superseded rows out.
CREATE INDEX IF NOT EXISTS memories_embedding_hnsw
    ON memories USING hnsw (embedding vector_cosine_ops)
    WHERE valid_to IS NULL;

-- Exact list/filter path for profile() and profile_summary (no vector search).
CREATE INDEX IF NOT EXISTS memories_actor_project_type
    ON memories (actor_id, project_id, type)
    WHERE valid_to IS NULL;

-- NOTE: a GIN tsvector index for hybrid keyword search is intentionally deferred
-- until pure-semantic recall proves insufficient (it adds a write-time cost on
-- every upsert for a feature nothing calls yet).
