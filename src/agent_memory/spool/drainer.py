"""Background drainer: spool → Postgres.

One process per machine. Wakes every `poll_interval`, drains a batch, sleeps,
repeats. Pure pull architecture — SQLite WAL is the queue.

Two spool streams are drained here, both via the memory service over HTTP:
  - **audit**        → POST the rows to the service `events` table.
  - **memory_write** → POST each distilled candidate's text; the service embeds
                       it and upserts into `memories`.

The **extraction** stream is NOT drained here: the Stop-time `distill` pass
consumes it (reads the session's turns, calls the harness model, enqueues
`memory_write` rows) and acks it. Extraction rows the drainer happens to see in
a pending batch are simply skipped.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from agent_memory.extraction import event_row_from_canonical
from agent_memory.spool.store import SpoolEntry, SpoolStore


log = logging.getLogger(__name__)


DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_BATCH_SIZE = 50
DEFAULT_BACKOFF_BASE = 1.0          # 2^attempt seconds, starting at attempt=0 → 1s
DEFAULT_MAX_BACKOFF = 5 * 60.0      # 5 minutes
DEFAULT_DEAD_LETTER_AFTER = 24 * 3600.0  # 24 hours
DEFAULT_VACUUM_INTERVAL = 60.0      # vacuum acked rows every minute
DEFAULT_VACUUM_AGE = 24 * 3600.0    # keep acked rows for 24 h before deleting


class Drainer:
    def __init__(
        self,
        store: SpoolStore,
        client: Any,  # MemoryServiceClient
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_backoff: float = DEFAULT_MAX_BACKOFF,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        dead_letter_after: float = DEFAULT_DEAD_LETTER_AFTER,
    ) -> None:
        self._store = store
        self._client = client
        self._batch_size = batch_size
        self._max_backoff = max_backoff
        self._backoff_base = backoff_base
        self._dead_letter_after = dead_letter_after
        self._last_vacuum_at = 0.0

    # --- main loops --------------------------------------------------------

    def run_forever(self, *, poll_interval: float = DEFAULT_POLL_INTERVAL,
                    sleep_fn=time.sleep) -> None:
        """Drain until interrupted. Public for `agent-memory drainer`."""
        log.info("agent-memory drainer started; polling every %.1fs", poll_interval)
        while True:
            try:
                self.run_once()
            except Exception:  # never let the daemon crash on a single cycle
                log.exception("drainer cycle raised; continuing")
            sleep_fn(poll_interval)

    def drain_until_empty(self, *, max_cycles: int = 1000) -> int:
        """Run cycles until no entries ship or `max_cycles` is hit.
        Used by `agent-memory drain` (ops command)."""
        total = 0
        for _ in range(max_cycles):
            shipped = self.run_once()
            if shipped == 0:
                return total
            total += shipped
        return total

    def run_once(self, now: datetime | None = None) -> int:
        """One drain cycle. Returns count of entries successfully shipped.

        Steps:
          1. Sweep stale entries to dead-letter.
          2. Periodically vacuum acked rows.
          3. Read up to batch_size pending entries.
          4. Ship audit (batch insert) and memory_write (embed + upsert).
        """
        now_dt = now or datetime.now(timezone.utc)
        self._store.dead_letter_after(self._dead_letter_after, now=now_dt)
        self._maybe_vacuum(now_dt)

        pending = self._store.list_pending(limit=self._batch_size, now=now_dt)
        if not pending:
            return 0

        audit_entries = [e for e in pending if e.stream == "audit"]
        memory_entries = [e for e in pending if e.stream == "memory_write"]
        # extraction entries are intentionally left for the distill pass.

        shipped = 0
        if audit_entries:
            shipped += self._ship_audit(audit_entries, now=now_dt)
        if memory_entries:
            shipped += self._ship_memory_write(memory_entries, now=now_dt)
        return shipped

    # --- ship paths --------------------------------------------------------

    def _ship_audit(self, entries: list[SpoolEntry], *, now: datetime) -> int:
        rows = [event_row_from_canonical(e.event) for e in entries]
        try:
            self._client.insert_events(rows)
        except Exception as exc:
            log.warning(
                "agent-memory drainer: audit insert (%d rows) failed: %s",
                len(entries), exc,
            )
            self._store.record_failure(
                entries,
                error=repr(exc),
                backoff_seconds=self._backoff_for(entries[0].attempt_count),
                now=now,
            )
            return 0
        # insert is idempotent (ON CONFLICT DO NOTHING) — ack the whole batch.
        self._store.ack(entries, now=now)
        return len(entries)

    def _ship_memory_write(self, entries: list[SpoolEntry], *, now: datetime) -> int:
        """POST each candidate's text to the service, which embeds + upserts.

        Acked only on success, so a failed POST just retries with backoff.
        """
        shipped = 0
        for entry in entries:
            cand = entry.payload
            try:
                self._client.upsert_memory(
                    actor_id=cand["actor_id"],
                    type=cand["type"],
                    content=cand["content"],
                    project_id=cand.get("project_id"),
                    metadata=cand.get("metadata"),
                    source=cand.get("source"),
                    pinned=bool(cand.get("pinned", False)),
                )
            except Exception as exc:
                log.warning(
                    "agent-memory drainer: memory upsert %s failed: %s",
                    entry.event_id, exc,
                )
                self._store.record_failure(
                    [entry],
                    error=repr(exc),
                    backoff_seconds=self._backoff_for(entry.attempt_count),
                    now=now,
                )
                continue
            self._store.ack([entry], now=now)
            shipped += 1
        return shipped

    # --- helpers -----------------------------------------------------------

    def _backoff_for(self, attempt_count: int) -> float:
        """Exponential backoff: 1, 2, 4, 8, 16, … capped at max_backoff."""
        return min(self._backoff_base * (2 ** attempt_count), self._max_backoff)

    def _maybe_vacuum(self, now_dt: datetime) -> None:
        if now_dt.timestamp() - self._last_vacuum_at < DEFAULT_VACUUM_INTERVAL:
            return
        try:
            removed = self._store.vacuum_acked(DEFAULT_VACUUM_AGE, now=now_dt)
            if removed:
                log.info("agent-memory drainer: vacuumed %d acked rows", removed)
        except Exception as exc:
            log.warning("agent-memory drainer: vacuum failed: %s", exc)
        self._last_vacuum_at = now_dt.timestamp()
