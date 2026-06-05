from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from agent_memory.backend.agentcore import AgentCoreClient, MemoryRecord
from agent_memory.backend.strategies import StrategyMap
from agent_memory.config import Config
from agent_memory.dashboard.app import DashboardContext, create_app
from agent_memory.dashboard.audit import (
    group_sessions,
    parse_audit_record,
    sort_events,
)
from agent_memory.dashboard.memory_display import format_memory_display, format_remembered_block
from agent_memory.dashboard.service import ApiError, DashboardService
from agent_memory.events import CanonicalEvent


@pytest.fixture
def dashboard_app(write_config, fake_boto_client, monkeypatch: pytest.MonkeyPatch):
    """App with DashboardContext.load stubbed — no real AWS at startup."""
    from agent_memory.config import load_config

    cfg = load_config()

    def _load(_cfg: Config, *, project_root: Path) -> DashboardContext:
        return DashboardContext(
            config=cfg,
            project_root=project_root,
            strategies=StrategyMap(preferences="pref-1", semantic="sem-1"),
            default_actor="alice@example.com",
            default_project="acme/repo",
            client=AgentCoreClient(cfg, boto_client=fake_boto_client),
        )

    monkeypatch.setattr(DashboardContext, "load", _load)
    return create_app(cfg)


def _audit_event(**overrides) -> CanonicalEvent:
    base = {
        "actor_id": "alice@example.com",
        "project_id": "acme/repo",
        "session_id": uuid4(),
        "event_type": "user_prompt",
        "payload": {"prompt": "hello world"},
        "metadata": {"harness": "cursor"},
    }
    base.update(overrides)
    return CanonicalEvent(**base)


def test_parse_audit_record_from_canonical_json() -> None:
    event = _audit_event()
    record = MemoryRecord(
        record_id="rec-1",
        text=event.model_dump_json(),
        namespaces=[f"/audit/alice@example.com/acme/repo/{event.session_id}/"],
        metadata={"event_type": {"stringValue": "user_prompt"}},
        score=None,
        created_at=datetime.now(timezone.utc),
    )
    view = parse_audit_record(record)
    assert view.event_type == "user_prompt"
    assert view.session_id == str(event.session_id)
    assert "hello" in view.summary


def test_group_sessions_sorts_by_event_count() -> None:
    sid_rich = str(uuid4())
    sid_noise = str(uuid4())
    rich_events = sort_events([
        parse_audit_record(
            MemoryRecord(
                record_id="1",
                text=_audit_event(session_id=sid_rich, event_type="session_start").model_dump_json(),
                namespaces=[],
                metadata={},
                score=None,
                created_at=None,
            )
        ),
        parse_audit_record(
            MemoryRecord(
                record_id="2",
                text=_audit_event(
                    session_id=sid_rich,
                    event_type="stop",
                    timestamp=datetime(2026, 1, 2, tzinfo=timezone.utc),
                ).model_dump_json(),
                namespaces=[],
                metadata={},
                score=None,
                created_at=None,
            )
        ),
    ])
    noise = parse_audit_record(
        MemoryRecord(
            record_id="3",
            text=_audit_event(session_id=sid_noise, event_type="pre_tool", payload={"tool_name": "grep"}).model_dump_json(),
            namespaces=[],
            metadata={},
            score=None,
            created_at=None,
        )
    )
    sessions = group_sessions(rich_events + [noise])
    assert len(sessions) == 2
    assert sessions[0].session_id == sid_rich
    assert sessions[0].event_count == 2
    assert "session_start" in sessions[0].event_types
    assert sessions[1].is_noise is True

    hidden = group_sessions(rich_events + [noise], hide_noise=True)
    assert len(hidden) == 1
    assert hidden[0].session_id == sid_rich


def test_format_memory_display_parses_profile_json() -> None:
    raw = json.dumps(
        {
            "preference": "Prefers bun over npm",
            "context": "Explicit install preference",
            "categories": ["tooling", "package management"],
        }
    )
    display = format_memory_display(raw)
    assert display["display_text"] == "Prefers bun over npm"
    assert display["categories"] == ["tooling", "package management"]

    block = format_remembered_block([display])
    assert "Prefers bun over npm" in block
    assert "[tooling, package management]" in block


def test_audit_session_loads_by_namespace(
    sample_config, agentcore_client,
) -> None:
    sid = uuid4()
    event = _audit_event(session_id=sid)
    agentcore_client._client.list_memory_records.return_value = {
        "memoryRecordSummaries": [
            {
                "memoryRecordId": "audit-1",
                "content": {"text": event.model_dump_json()},
                "namespaces": [f"/audit/alice/acme/repo/{sid}/"],
                "metadata": {"event_type": {"stringValue": "user_prompt"}},
                "createdAt": datetime.now(timezone.utc),
            }
        ]
    }
    svc = DashboardService(
        config=sample_config,
        client=agentcore_client,
        actor_id="alice@example.com",
        project_id="acme/repo",
    )
    result = svc.audit_session(str(sid))
    assert len(result["events"]) == 1
    call = agentcore_client._client.list_memory_records.call_args
    assert call.kwargs["namespacePath"] == f"/audit/alice@example.com/acme/repo/{sid}/"


def test_dashboard_overview_endpoint(
    dashboard_app, fake_boto_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    sts = type("S", (), {})()
    sts.get_caller_identity = lambda: {"Arn": "arn:aws:iam::123:user/alice"}

    def fake_boto(svc, **_kw):
        if svc == "sts":
            return sts
        return fake_boto_client

    monkeypatch.setattr("agent_memory.admin.boto3.client", fake_boto)
    client = TestClient(dashboard_app)
    resp = client.get("/api/overview")
    assert resp.status_code == 200
    body = resp.json()
    assert body["scope"]["actor_id"] == "alice@example.com"
    assert "spool" in body
    assert "dead_letter" in body
    assert "injection_preview" in body


def test_dashboard_memories_invalid_kind(dashboard_app) -> None:
    client = TestClient(dashboard_app)
    resp = client.get("/api/memories?kind=invalid")
    assert resp.status_code == 400


def test_dashboard_pin_update_delete(
    sample_config, agentcore_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_memory.backend.strategies import StrategyMap

    svc = DashboardService(
        config=sample_config,
        client=agentcore_client,
        strategies=StrategyMap(preferences="pref-1", semantic="sem-1"),
        actor_id="alice@example.com",
        project_id="acme/repo",
    )
    pinned = svc.pin_memory(content="prefers bun", tags=["tooling"])
    assert pinned["memory_id"]

    agentcore_client._client.batch_update_memory_records.return_value = {
        "failedRecords": [],
    }
    updated = svc.update_memory(
        memory_id="rec-stub", content="prefers pnpm"
    )
    assert updated["updated"] is True

    deleted = svc.delete_memory(memory_id="rec-stub")
    assert deleted["deleted"] is True
    agentcore_client._client.delete_memory_record.assert_called_once()


def test_dashboard_audit_sessions(
    sample_config, agentcore_client,
) -> None:
    fake_boto_client = agentcore_client._client
    sid = uuid4()
    event = _audit_event(session_id=sid)
    fake_boto_client.list_memory_records.return_value = {
        "memoryRecordSummaries": [
            {
                "memoryRecordId": "audit-1",
                "content": {"text": event.model_dump_json()},
                "namespaces": [f"/audit/alice/acme/repo/{sid}/"],
                "metadata": {"event_type": {"stringValue": "user_prompt"}},
                "createdAt": datetime.now(timezone.utc),
            }
        ]
    }
    svc = DashboardService(
        config=sample_config,
        client=agentcore_client,
        actor_id="alice@example.com",
        project_id="acme/repo",
    )
    result = svc.audit_sessions(since="24h")
    assert len(result["sessions"]) == 1
    assert result["sessions"][0]["session_id"] == str(sid)


def test_dashboard_scope_query_param(
    dashboard_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, str] = {}

    def fake_query(client, *, actor, project, since, limit, now=None):
        captured["actor"] = actor
        captured["project"] = project
        return []

    monkeypatch.setattr("agent_memory.dashboard.service.query_audit", fake_query)
    client = TestClient(dashboard_app)
    resp = client.get(
        "/api/audit/sessions?actor=ops@example.com&project=other/repo"
    )
    assert resp.status_code == 200
    assert captured["actor"] == "ops@example.com"
    assert captured["project"] == "other/repo"


def test_api_error_access_denied() -> None:
    err = ApiError("access_denied", "nope", status=403)
    assert err.status == 403
    assert "nope" in str(err)


def test_list_memory_records_clamps_max_results(
    sample_config, fake_boto_client,
) -> None:
    client = AgentCoreClient(sample_config, boto_client=fake_boto_client)
    client.list_memory_records(namespace_path="/audit/x/", max_results=200)
    call = fake_boto_client.list_memory_records.call_args
    assert call.kwargs["maxResults"] == 100


def test_memory_record_metadata_is_json_safe() -> None:
    from datetime import timezone

    from agent_memory.backend.agentcore import MemoryRecord

    record = MemoryRecord.from_api(
        {
            "memoryRecordId": "rec-1",
            "content": {"text": "hello"},
            "namespaces": ["/strategies/x/actors/y/"],
            "metadata": {
                "x-amz-agentcore-memory-createdAt": {
                    "dateTimeValue": datetime(2026, 5, 14, 16, 59, 3, tzinfo=timezone.utc),
                },
            },
            "createdAt": datetime(2026, 5, 14, 16, 58, 31, tzinfo=timezone.utc),
        }
    )
    import json

    json.dumps(record.metadata)
    assert "2026-05-14" in record.metadata["x-amz-agentcore-memory-createdAt"]["dateTimeValue"]
