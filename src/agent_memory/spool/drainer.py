"""Background drainer that ships spooled events to AgentCore.

One process per machine. Wakes every `poll_interval` seconds, drains a batch,
sleeps, repeats. Pure pull architecture — no signaling between hooks and the
drainer; SQLite WAL is the queue.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from agent_memory.backend.agentcore import AgentCoreClient
from agent_memory.extraction import (
    synthesize_extraction_payload,
    to_audit_record,
)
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
        client: AgentCoreClient,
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
        """Run cycles until no pending entries remain or `max_cycles` is hit.
        Used by `agent-memory drain` (ops command)."""
        total = 0
        for _ in range(max_cycles):
            shipped = self.run_once()
            if shipped == 0:
                # No pending entries due now; either empty or all retrying
                # later. Either way we're done for this drain call.
                return total
            total += shipped
        return total

    def run_once(self, now: datetime | None = None) -> int:
        """One drain cycle. Returns count of entries successfully shipped.

        Steps:
          1. Sweep stale entries to dead-letter.
          2. Periodically vacuum acked rows.
          3. Read up to batch_size pending entries.
          4. Group by stream, ship each group, ack on success.
        """
        now_dt = now or datetime.now(timezone.utc)
        self._store.dead_letter_after(self._dead_letter_after, now=now_dt)
        self._maybe_vacuum(now_dt)

        pending = self._store.list_pending(limit=self._batch_size, now=now_dt)
        if not pending:
            return 0

        audit_entries = [e for e in pending if e.stream == "audit"]
        ext_entries = [e for e in pending if e.stream == "extraction"]

        shipped = 0
        if audit_entries:
            shipped += self._ship_audit(audit_entries, now=now_dt)
        for entry in ext_entries:
            shipped += self._ship_extraction(entry, now=now_dt)
        return shipped

    # --- ship paths --------------------------------------------------------

    def _ship_audit(self, entries: list[SpoolEntry], *, now: datetime) -> int:
        records = [to_audit_record(e.event) for e in entries]
        try:
            response = self._client.batch_create_memory_records(records)
        except Exception as exc:
            log.warning(
                "agent-memory drainer: audit batch (%d records) failed: %s",
                len(entries), exc,
            )
            self._store.record_failure(
                entries,
                error=repr(exc),
                backoff_seconds=self._backoff_for(entries[0].attempt_count),
                now=now,
            )
            return 0

        # AgentCore returns 200 OK even when individual records fail validation.
        # The response carries a `failedRecords` array — silent acks here would
        # let bad records age into dead-letter without anyone noticing.
        failed = response.get("failedRecords") or []
        if failed:
            failed_ids = {f.get("requestIdentifier") for f in failed}
            failed_entries = [e for e in entries if e.event_id in failed_ids]
            ok_entries = [e for e in entries if e.event_id not in failed_ids]
            for f in failed:
                log.warning(
                    "agent-memory drainer: audit record %s rejected: %s",
                    f.get("requestIdentifier"),
                    f.get("errorMessage") or f.get("errorCode") or f,
                )
            if ok_entries:
                self._store.ack(ok_entries, now=now)
            if failed_entries:
                error_msg = "; ".join(
                    f"{f.get('requestIdentifier')}: {f.get('errorMessage') or f.get('errorCode')}"
                    for f in failed
                )
                self._store.record_failure(
                    failed_entries,
                    error=error_msg[:1000],
                    backoff_seconds=self._backoff_for(failed_entries[0].attempt_count),
                    now=now,
                )
            return len(ok_entries)

        self._store.ack(entries, now=now)
        return len(entries)

    def _ship_extraction(self, entry: SpoolEntry, *, now: datetime) -> int:
        payload = synthesize_extraction_payload(entry.event)
        try:
            self._client.create_event(
                entry.event,
                payload,
                client_token=str(entry.event.event_id),
            )
        except Exception as exc:
            log.warning(
                "agent-memory drainer: extraction event %s failed: %s",
                entry.event_id, exc,
            )
            self._store.record_failure(
                [entry],
                error=repr(exc),
                backoff_seconds=self._backoff_for(entry.attempt_count),
                now=now,
            )
            return 0
        self._store.ack([entry], now=now)
        return 1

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
