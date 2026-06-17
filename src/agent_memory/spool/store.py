"""SQLite-WAL spool store.

Composite PK `(event_id, stream)` — each canonical event yields at most one
audit row and at most one extraction row. INSERT OR IGNORE on `append` makes
the operation idempotent at the spool layer (a second hook fire writing the
same event_id is silently dropped).

Pending entries are those with `ack_at IS NULL AND dead_letter_at IS NULL AND
next_attempt_at <= now`. The drainer reads them in `created_at` order, ships
to AgentCore, and either acks or schedules a retry by advancing
`next_attempt_at`.

The 100 MB cap is enforced by `evict_to`: when called and the DB is over
budget, oldest non-acked rows are deleted in chunks until the size fits.
Eviction is destructive — there's nowhere else for the data to go — so the
caller is responsible for emitting a `spool_overflow` audit marker that
records the loss event itself.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal

from agent_memory.events import CanonicalEvent


log = logging.getLogger(__name__)


# audit / extraction rows carry a serialized CanonicalEvent; memory_write rows
# carry a distilled-candidate dict (see drainer._ship_memory_write).
Stream = Literal["audit", "extraction", "memory_write"]


def default_spool_path() -> Path:
    """`~/.local/state/agent-memory/spool.db` (XDG-ish on macOS too)."""
    return Path.home() / ".local" / "state" / "agent-memory" / "spool.db"


@dataclass(frozen=True)
class SpoolEntry:
    event_id: str
    stream: Stream
    event_json: str
    created_at: datetime
    next_attempt_at: datetime
    attempt_count: int

    @property
    def event(self) -> CanonicalEvent:
        """Parse the blob as a CanonicalEvent (audit/extraction streams)."""
        return CanonicalEvent.model_validate_json(self.event_json)

    @property
    def payload(self) -> dict[str, Any]:
        """Parse the blob as a raw dict (memory_write stream)."""
        return json.loads(self.event_json)


@dataclass(frozen=True)
class SpoolStats:
    pending: int
    acked: int
    dead_lettered: int
    size_bytes: int


@dataclass(frozen=True)
class DeadLetterEntry:
    event_id: str
    stream: Stream
    event_json: str
    created_at: datetime
    dead_letter_at: datetime
    attempt_count: int
    last_error: str | None

    @property
    def event(self) -> CanonicalEvent:
        return CanonicalEvent.model_validate_json(self.event_json)

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self.event_json)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id          TEXT NOT NULL,
    stream            TEXT NOT NULL,
    event_json        TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    next_attempt_at   TEXT NOT NULL,
    ack_at            TEXT,
    attempt_count     INTEGER NOT NULL DEFAULT 0,
    dead_letter_at    TEXT,
    last_error        TEXT,
    PRIMARY KEY (event_id, stream)
);
CREATE INDEX IF NOT EXISTS events_pending
    ON events(next_attempt_at)
    WHERE ack_at IS NULL AND dead_letter_at IS NULL;
CREATE INDEX IF NOT EXISTS events_acked
    ON events(ack_at)
    WHERE ack_at IS NOT NULL;
"""


class SpoolStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(path), isolation_level=None, check_same_thread=False
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)

    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        self._conn.close()

    # --- write paths -------------------------------------------------------

    def append(self, *, event: CanonicalEvent, stream: Stream,
               now: datetime | None = None) -> bool:
        """Append a CanonicalEvent (audit/extraction). Returns True if a new row
        was inserted, False if `(event_id, stream)` already existed."""
        return self._append_row(
            str(event.event_id), stream, event.model_dump_json(), now=now
        )

    def append_payload(self, *, payload_id: str, stream: Stream,
                       payload: dict[str, Any], now: datetime | None = None) -> bool:
        """Append an arbitrary JSON payload (memory_write stream).

        `payload_id` is the spool dedup key for `(payload_id, stream)` — use a
        stable id (e.g. content-hash) so re-enqueuing the same candidate is a
        no-op."""
        return self._append_row(
            payload_id, stream, json.dumps(payload, default=str), now=now
        )

    def _append_row(self, event_id: str, stream: Stream, event_json: str,
                    *, now: datetime | None = None) -> bool:
        ts = (now or datetime.now(timezone.utc)).isoformat()
        cur = self._conn.execute(
            """
            INSERT OR IGNORE INTO events
                (event_id, stream, event_json, created_at, next_attempt_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_id, stream, event_json, ts, ts),
        )
        return cur.rowcount > 0

    def ack(self, entries: Iterable[SpoolEntry], now: datetime | None = None) -> None:
        """Mark entries successfully shipped."""
        ts = (now or datetime.now(timezone.utc)).isoformat()
        rows = [(ts, e.event_id, e.stream) for e in entries]
        if not rows:
            return
        self._conn.executemany(
            "UPDATE events SET ack_at = ? WHERE event_id = ? AND stream = ?",
            rows,
        )

    def record_failure(
        self,
        entries: Iterable[SpoolEntry],
        *,
        error: str,
        backoff_seconds: float,
        now: datetime | None = None,
    ) -> None:
        """Increment `attempt_count`, advance `next_attempt_at`, store error."""
        now_dt = now or datetime.now(timezone.utc)
        next_at = now_dt.timestamp() + max(backoff_seconds, 0.0)
        next_iso = datetime.fromtimestamp(next_at, tz=timezone.utc).isoformat()
        rows = [(next_iso, error[:1000], e.event_id, e.stream) for e in entries]
        if not rows:
            return
        self._conn.executemany(
            """
            UPDATE events
            SET attempt_count = attempt_count + 1,
                next_attempt_at = ?,
                last_error = ?
            WHERE event_id = ? AND stream = ?
            """,
            rows,
        )

    def dead_letter_after(self, threshold_seconds: float,
                          now: datetime | None = None) -> int:
        """Mark entries whose `created_at` is older than the threshold and
        still unacked. Returns count newly dead-lettered."""
        now_dt = now or datetime.now(timezone.utc)
        cutoff = now_dt.timestamp() - threshold_seconds
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
        cur = self._conn.execute(
            """
            UPDATE events
            SET dead_letter_at = ?
            WHERE ack_at IS NULL
              AND dead_letter_at IS NULL
              AND created_at < ?
            """,
            (now_dt.isoformat(), cutoff_iso),
        )
        return cur.rowcount or 0

    # --- read paths --------------------------------------------------------

    def list_pending(self, *, limit: int = 50,
                     now: datetime | None = None) -> list[SpoolEntry]:
        """Return up to `limit` entries due for shipping, oldest first."""
        ts = (now or datetime.now(timezone.utc)).isoformat()
        cur = self._conn.execute(
            """
            SELECT event_id, stream, event_json, created_at,
                   next_attempt_at, attempt_count
            FROM events
            WHERE ack_at IS NULL
              AND dead_letter_at IS NULL
              AND next_attempt_at <= ?
            ORDER BY created_at ASC
            LIMIT ?
            """,
            (ts, limit),
        )
        out = []
        for event_id, stream, event_json, created_at, next_at, attempts in cur:
            out.append(
                SpoolEntry(
                    event_id=event_id,
                    stream=stream,
                    event_json=event_json,
                    created_at=datetime.fromisoformat(created_at),
                    next_attempt_at=datetime.fromisoformat(next_at),
                    attempt_count=attempts,
                )
            )
        return out

    def list_by_session(self, *, stream: Stream, session_id: str) -> list[SpoolEntry]:
        """Return unacked, non-dead-lettered entries for one session+stream,
        oldest first, ignoring `next_attempt_at`.

        Used by the Stop-time `distill` pass to read a session's extraction
        turns. Filters on the `session_id` field inside the serialized
        CanonicalEvent via SQLite's json_extract.
        """
        cur = self._conn.execute(
            """
            SELECT event_id, stream, event_json, created_at,
                   next_attempt_at, attempt_count
            FROM events
            WHERE stream = ?
              AND ack_at IS NULL
              AND dead_letter_at IS NULL
              AND json_extract(event_json, '$.session_id') = ?
            ORDER BY created_at ASC
            """,
            (stream, str(session_id)),
        )
        return [
            SpoolEntry(
                event_id=event_id,
                stream=stream_,
                event_json=event_json,
                created_at=datetime.fromisoformat(created_at),
                next_attempt_at=datetime.fromisoformat(next_at),
                attempt_count=attempts,
            )
            for event_id, stream_, event_json, created_at, next_at, attempts in cur
        ]

    def list_dead_lettered(self, *, limit: int = 100) -> list[DeadLetterEntry]:
        """Return dead-lettered spool entries, most recent first."""
        cur = self._conn.execute(
            """
            SELECT event_id, stream, event_json, created_at,
                   dead_letter_at, attempt_count, last_error
            FROM events
            WHERE dead_letter_at IS NOT NULL
            ORDER BY dead_letter_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        out: list[DeadLetterEntry] = []
        for (
            event_id,
            stream,
            event_json,
            created_at,
            dead_letter_at,
            attempts,
            last_error,
        ) in cur:
            out.append(
                DeadLetterEntry(
                    event_id=event_id,
                    stream=stream,  # type: ignore[arg-type]
                    event_json=event_json,
                    created_at=datetime.fromisoformat(created_at),
                    dead_letter_at=datetime.fromisoformat(dead_letter_at),
                    attempt_count=attempts,
                    last_error=last_error,
                )
            )
        return out

    def stats(self) -> SpoolStats:
        cur = self._conn.execute(
            """
            SELECT
                SUM(CASE WHEN ack_at IS NULL AND dead_letter_at IS NULL THEN 1 ELSE 0 END),
                SUM(CASE WHEN ack_at IS NOT NULL THEN 1 ELSE 0 END),
                SUM(CASE WHEN dead_letter_at IS NOT NULL THEN 1 ELSE 0 END)
            FROM events
            """
        )
        row = cur.fetchone() or (0, 0, 0)
        try:
            size = self._path.stat().st_size
        except FileNotFoundError:
            size = 0
        return SpoolStats(
            pending=row[0] or 0,
            acked=row[1] or 0,
            dead_lettered=row[2] or 0,
            size_bytes=size,
        )

    # --- maintenance -------------------------------------------------------

    def vacuum_acked(self, older_than_seconds: float = 24 * 3600,
                     now: datetime | None = None) -> int:
        """Delete acked entries older than the threshold. Run periodically by
        the drainer to keep the DB lean — successfully-shipped events are
        already durable in AgentCore."""
        now_dt = now or datetime.now(timezone.utc)
        cutoff = (now_dt.timestamp() - older_than_seconds)
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
        cur = self._conn.execute(
            "DELETE FROM events WHERE ack_at IS NOT NULL AND ack_at < ?",
            (cutoff_iso,),
        )
        return cur.rowcount or 0

    def evict_to(self, byte_cap: int) -> int:
        """If the DB exceeds `byte_cap`, evict oldest non-acked rows in
        chunks until the size fits. Returns count evicted. Caller emits the
        `spool_overflow` marker — this method does not (no AgentCore client).

        Forces a WAL checkpoint up front so size accounting reflects on-disk
        bytes (uncheckpointed writes otherwise live in the `-wal` sidecar)."""
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        evicted = 0
        while True:
            try:
                size = self._path.stat().st_size
            except FileNotFoundError:
                return evicted
            if size <= byte_cap:
                return evicted
            cur = self._conn.execute(
                """
                DELETE FROM events
                WHERE (event_id, stream) IN (
                    SELECT event_id, stream FROM events
                    WHERE ack_at IS NULL AND dead_letter_at IS NULL
                    ORDER BY created_at ASC
                    LIMIT 100
                )
                """
            )
            chunk = cur.rowcount or 0
            if chunk == 0:
                # Nothing pending left to evict. VACUUM to reclaim space from
                # acked/dead-lettered rows; if still over budget, give up.
                self._conn.execute("VACUUM")
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                return evicted
            evicted += chunk
            # Compact after every chunk so the size check sees the new total.
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
