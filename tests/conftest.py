from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest


TEST_DB_ENV = "AGENT_MEMORY_TEST_DATABASE_URL"


FIXTURES_DIR = Path(__file__).parent / "fixtures"
HOOK_PAYLOADS_DIR = FIXTURES_DIR / "hook_payloads"


@pytest.fixture(autouse=True)
def _reset_hook_seams_between_tests():
    """Each test starts with the slice-02 default seams.

    Tests that exercise `cli._dispatch_hook` cause production wiring to install
    `agent_memory.identity.resolve_identity` and `agent_memory.redaction.redact_event`
    into module globals on `agent_memory.hooks._common`. Without this fixture the
    state would leak into later tests and trigger real STS/git/filesystem calls.
    """
    yield
    from agent_memory.hooks import _common
    _common.reset_seams_to_defaults()


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """Redirect `Path.home()` per-test so session state files (slice 03's
    UUIDv7 cache and slice 06's profile-memory-ids list) land under a tmp dir
    instead of the real `~/.local/state/agent-memory/`.

    Tests that already monkeypatch `Path.home()` themselves (test_tenancy.py)
    will simply override this in their own scope — the second monkeypatch wins
    for the test and unwinds normally."""
    fake_home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    yield fake_home


@pytest.fixture
def write_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A recording-only config: explicit identity, no database_url.

    Without a database_url, injection fails soft (no DB) — so hook tests stay
    fully offline (no Postgres connect, no embedding gateway call) while the
    spool write path still works.
    """
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'actor_id = "alice@example.com"\n'
        'project_id = "acme/repo"\n'
    )
    monkeypatch.setenv("AGENT_MEMORY_CONFIG", str(cfg))
    return cfg


@pytest.fixture(scope="session")
def _pg_migrated_url() -> str:
    """Session-scoped: ensure the test DB has migrations applied exactly once.

    Skips the whole `pg`-marked test if `AGENT_MEMORY_TEST_DATABASE_URL` is
    unset (the default in CI without Docker). To run these locally:
        docker compose up -d
        export AGENT_MEMORY_TEST_DATABASE_URL=postgresql://agent_memory:agent_memory@localhost:5432/agent_memory
    """
    url = os.environ.get(TEST_DB_ENV)
    if not url:
        pytest.skip(f"{TEST_DB_ENV} not set; skipping Postgres integration test")
    import psycopg

    from agent_memory.migrate import run_migrations

    with psycopg.connect(url) as conn:
        run_migrations(conn)
    return url


@pytest.fixture
def pg_conn(_pg_migrated_url: str):
    """Function-scoped psycopg connection to the migrated test DB.

    Truncates `events` and `memories` before each test so cases don't leak into
    one another. `schema_migrations` is left intact.
    """
    import psycopg

    conn = psycopg.connect(_pg_migrated_url)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE events, memories")
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def load_hook_fixture(harness: str, event: str) -> dict[str, Any]:
    path = HOOK_PAYLOADS_DIR / harness / f"{event}.json"
    return json.loads(path.read_text())
