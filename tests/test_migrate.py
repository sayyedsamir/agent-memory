"""Migration runner tests.

Unit tests (no DB) cover discovery/ordering and that the shipped 0001 migration
carries the load-bearing DDL. The `pg`-marked test runs the real migrations
against Postgres and asserts idempotency + that the schema objects exist; it
auto-skips when AGENT_MEMORY_TEST_DATABASE_URL is unset.
"""

from __future__ import annotations

import pytest

from agent_memory.migrate import (
    MIGRATIONS_DIR,
    discover_migrations,
    run_migrations,
)


# --- unit: discovery / ordering -------------------------------------------


def test_discover_orders_by_version(tmp_path):
    (tmp_path / "0002_second.sql").write_text("SELECT 2;")
    (tmp_path / "0001_init.sql").write_text("SELECT 1;")
    (tmp_path / "0010_tenth.sql").write_text("SELECT 10;")

    migrations = discover_migrations(tmp_path)

    assert [m.version for m in migrations] == ["0001", "0002", "0010"]
    assert migrations[0].name == "init"
    assert migrations[0].sql == "SELECT 1;"


def test_discover_rejects_duplicate_versions(tmp_path):
    (tmp_path / "0001_a.sql").write_text("SELECT 1;")
    (tmp_path / "0001_b.sql").write_text("SELECT 2;")

    with pytest.raises(ValueError, match="duplicate migration version"):
        discover_migrations(tmp_path)


def test_shipped_init_migration_has_core_ddl():
    migrations = discover_migrations()
    assert migrations, "no migrations shipped in the package"
    assert migrations[0].version == "0001"

    sql = migrations[0].sql
    assert "CREATE EXTENSION IF NOT EXISTS vector" in sql
    assert "CREATE TABLE IF NOT EXISTS events" in sql
    assert "CREATE TABLE IF NOT EXISTS memories" in sql
    assert "vector(1536)" in sql
    assert "USING hnsw" in sql
    assert "memories_dedup" in sql


def test_migrations_dir_is_packaged():
    # Guards against the wheel force-include regressing.
    assert (MIGRATIONS_DIR / "0001_init.sql").exists()


# --- integration: real Postgres -------------------------------------------


@pytest.mark.pg
def test_run_migrations_creates_schema_and_is_idempotent(_pg_migrated_url):
    import psycopg

    with psycopg.connect(_pg_migrated_url) as conn:
        # _pg_migrated_url already applied migrations once; a re-run is a no-op.
        assert run_migrations(conn) == []

        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_name IN ('events', 'memories')"
            )
            assert len(cur.fetchall()) == 2

            cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            assert cur.fetchone() is not None

            cur.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'memories_embedding_hnsw'")
            assert cur.fetchone() is not None

            cur.execute("SELECT version FROM schema_migrations ORDER BY version")
            assert [r[0] for r in cur.fetchall()] == ["0001"]
