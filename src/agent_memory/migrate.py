"""Plain-SQL migration runner for the Postgres backend.

Numbered ``NNNN_name.sql`` files in the package ``migrations/`` directory are
applied in lexical (version) order. Applied versions are tracked in a
``schema_migrations`` table so re-runs apply only the unapplied files.

No ORM, no autogenerate — pgvector / HNSW DDL is hand-written anyway, and the
project has zero ORM elsewhere. Each migration runs in its own transaction.
The runner core (`run_migrations`) takes a live psycopg connection so it is
unit-testable against any Postgres without going through config or the CLI.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any


log = logging.getLogger(__name__)


MIGRATIONS_DIR = Path(__file__).parent / "migrations"


_TRACKING_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     TEXT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


@dataclass(frozen=True)
class Migration:
    version: str  # zero-padded numeric prefix, e.g. "0001"
    name: str     # remainder of the filename stem, e.g. "init"
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Return migrations sorted by version. Filenames are ``NNNN_name.sql``;
    the part before the first underscore is the version, the rest is the name."""
    out: list[Migration] = []
    seen: set[str] = set()
    for p in sorted(directory.glob("*.sql")):
        version, _, name = p.stem.partition("_")
        if version in seen:
            raise ValueError(f"duplicate migration version {version!r} ({p.name})")
        seen.add(version)
        out.append(Migration(version=version, name=name or p.stem, path=p))
    return out


def applied_versions(conn: Any) -> set[str]:
    """Versions already recorded in ``schema_migrations`` (assumes it exists)."""
    with conn.cursor() as cur:
        cur.execute("SELECT version FROM schema_migrations")
        return {row[0] for row in cur.fetchall()}


def run_migrations(conn: Any, *, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply every unapplied migration in order. Returns versions newly applied.

    Idempotent: a second call with no new files applies nothing. Each migration
    + its bookkeeping row commit together so a crash mid-run never records a
    half-applied version.
    """
    migrations = discover_migrations(directory)

    with conn.cursor() as cur:
        cur.execute(_TRACKING_DDL)
    conn.commit()

    done = applied_versions(conn)
    newly: list[str] = []
    for m in migrations:
        if m.version in done:
            continue
        log.info("agent-memory migrate: applying %s_%s", m.version, m.name)
        with conn.cursor() as cur:
            cur.execute(m.sql)  # multi-statement; no params -> simple query protocol
            cur.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)", (m.version,)
            )
        conn.commit()
        newly.append(m.version)
    return newly
