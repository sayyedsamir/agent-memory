"""Admin command implementations (status / audit) over the memory service."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agent_memory.admin import (
    StatusReport,
    collect_status,
    parse_duration,
    query_audit,
    render_audit_human,
    render_audit_json,
    render_status_human,
)
from agent_memory.backend.namespace import EventFilter
from agent_memory.config import Config
from agent_memory.spool.store import SpoolStats


def _config() -> Config:
    return Config(service_url="http://127.0.0.1:7000")


# --- status ----------------------------------------------------------------


class FakeReachableClient:
    def ping(self):
        return True

    def close(self):
        pass


class FakeBrokenClient:
    def ping(self):
        raise RuntimeError("connection refused")

    def close(self):
        pass


def test_collect_status_reachable():
    report = collect_status(_config(), spool=None, client=FakeReachableClient())
    assert report.service_reachable is True
    assert report.service_error is None


def test_collect_status_unreachable():
    report = collect_status(_config(), spool=None, client=FakeBrokenClient())
    assert report.service_reachable is False
    assert "connection refused" in report.service_error


def test_status_to_dict_and_human():
    report = StatusReport(
        spool=SpoolStats(pending=2, acked=5, dead_lettered=1, size_bytes=99),
        service_reachable=True, service_error=None,
    )
    d = report.to_dict()
    assert d["spool"]["pending"] == 2
    assert d["service"]["reachable"] is True
    human = render_status_human(report)
    assert "memory service:" in human and "reachable:      True" in human


# --- audit ------------------------------------------------------------------


class FakeAuditClient:
    def __init__(self, rows):
        self._rows = rows
        self.calls: list[dict] = []

    def query_events(self, filt: EventFilter, *, since=None, limit=100):
        self.calls.append({"filt": filt, "since": since, "limit": limit})
        return self._rows


def _row(eid="e1", etype="user_prompt"):
    return {
        "event_id": eid, "actor_id": "alice", "project_id": "proj",
        "session_id": "11111111-1111-1111-1111-111111111111", "event_type": etype,
        "event_ts": datetime(2026, 6, 1, tzinfo=timezone.utc),
        "payload": {"prompt": "hi"}, "metadata": {},
    }


def test_query_audit_passes_filter_and_since():
    client = FakeAuditClient([_row()])
    now = datetime(2026, 6, 2, tzinfo=timezone.utc)
    rows = query_audit(client, actor="alice", project="proj",
                       since=timedelta(days=1), limit=50, now=now)
    assert len(rows) == 1
    call = client.calls[0]
    assert call["filt"] == EventFilter(actor_id="alice", project_id="proj")
    assert call["since"] == datetime(2026, 6, 1, tzinfo=timezone.utc)
    assert call["limit"] == 50


def test_query_audit_no_since():
    client = FakeAuditClient([])
    query_audit(client, actor="alice", project=None)
    assert client.calls[0]["since"] is None


def test_render_audit_human_and_json():
    rows = [_row("e1", "user_prompt")]
    human = render_audit_human(rows)
    assert "user_prompt" in human and "e1" in human
    assert render_audit_human([]) == "(no records)"

    js = render_audit_json(rows)
    assert js[0]["event_id"] == "e1"
    assert js[0]["payload"] == {"prompt": "hi"}


# --- duration ---------------------------------------------------------------


@pytest.mark.parametrize("s,delta", [
    ("30s", timedelta(seconds=30)),
    ("15m", timedelta(minutes=15)),
    ("24h", timedelta(hours=24)),
    ("7d", timedelta(days=7)),
])
def test_parse_duration(s, delta):
    assert parse_duration(s) == delta


def test_parse_duration_invalid():
    with pytest.raises(ValueError):
        parse_duration("soon")
