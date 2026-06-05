from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest

from agent_memory.events import (
    PAYLOAD_MODELS,
    CanonicalEvent,
    PostToolPayload,
    PreToolPayload,
    SessionStartPayload,
    StopPayload,
    UserPromptPayload,
)


def test_canonical_event_round_trips_json() -> None:
    sid = uuid4()
    event = CanonicalEvent(
        actor_id="alice@example.com",
        project_id="acme/repo",
        session_id=sid,
        event_type="user_prompt",
        payload={"prompt": "hello"},
    )
    blob = event.model_dump_json()
    restored = CanonicalEvent.model_validate_json(blob)
    assert restored == event


def test_schema_version_is_fixed_at_one() -> None:
    event = CanonicalEvent(
        actor_id="alice", project_id="p", session_id=uuid4(),
        event_type="user_prompt", payload={"prompt": "hi"},
    )
    assert event.schema_version == "1"


def test_event_id_and_timestamp_default_when_omitted() -> None:
    event = CanonicalEvent(
        actor_id="alice", project_id="p", session_id=uuid4(),
        event_type="user_prompt", payload={"prompt": "hi"},
    )
    assert isinstance(event.event_id, UUID)
    assert isinstance(event.timestamp, datetime)
    assert event.timestamp.tzinfo == timezone.utc


def test_unknown_event_type_is_rejected() -> None:
    with pytest.raises(ValueError):
        CanonicalEvent(
            actor_id="alice", project_id="p", session_id=uuid4(),
            event_type="not_a_type", payload={},
        )


def test_extra_fields_on_canonical_event_are_rejected() -> None:
    with pytest.raises(ValueError):
        CanonicalEvent(
            actor_id="alice", project_id="p", session_id=uuid4(),
            event_type="user_prompt", payload={}, extra_top_level="nope",
        )


# --- per-event-type payload models ----------------------------------------

def test_payload_models_registry_covers_every_event_type() -> None:
    assert set(PAYLOAD_MODELS) == {
        "session_start", "user_prompt", "pre_tool", "post_tool", "stop",
    }


def test_user_prompt_payload_validates_minimum() -> None:
    p = UserPromptPayload.model_validate({"prompt": "hi"})
    assert p.prompt == "hi"
    assert p.cwd is None


def test_pre_tool_payload_requires_tool_name() -> None:
    with pytest.raises(ValueError):
        PreToolPayload.model_validate({"tool_input": {}})


def test_post_tool_payload_accepts_tool_response_as_dict_or_string() -> None:
    p1 = PostToolPayload.model_validate(
        {"tool_name": "Bash", "tool_response": {"stdout": "ok"}}
    )
    p2 = PostToolPayload.model_validate(
        {"tool_name": "Bash", "tool_response": "raw output"}
    )
    assert p1.tool_response == {"stdout": "ok"}
    assert p2.tool_response == "raw output"


def test_payload_models_ignore_extra_fields() -> None:
    p = SessionStartPayload.model_validate(
        {"source": "startup", "cwd": "/x", "ignored": "value"}
    )
    assert p.source == "startup"
    assert not hasattr(p, "ignored")


def test_stop_payload_optional_fields() -> None:
    p = StopPayload.model_validate({})
    assert p.stop_hook_active is None
    assert p.cwd is None
