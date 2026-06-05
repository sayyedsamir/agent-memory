"""Slice 08 — audit + extraction stream construction."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest

from agent_memory.events import CanonicalEvent, EventType
from agent_memory.extraction import (
    DEFAULT_INLINE_BYTE_CAP,
    EXTRACTION_TOOL_ALLOWLIST,
    audit_namespace,
    is_meaningful_for_extraction,
    synthesize_extraction_payload,
    to_audit_record,
)


# --- helpers --------------------------------------------------------------


def _event(
    event_type: EventType,
    payload: dict | None = None,
    *,
    metadata: dict | None = None,
) -> CanonicalEvent:
    return CanonicalEvent(
        actor_id="alice@example.com",
        project_id="acme/repo",
        session_id=uuid4(),
        event_type=event_type,
        payload=payload or {},
        metadata=metadata or {},
    )


# --- filter ---------------------------------------------------------------


def test_user_prompt_is_meaningful() -> None:
    assert is_meaningful_for_extraction(_event("user_prompt", {"prompt": "hi"}))


def test_session_start_is_meaningful() -> None:
    assert is_meaningful_for_extraction(_event("session_start", {"source": "startup"}))


def test_stop_is_filtered_out() -> None:
    assert not is_meaningful_for_extraction(_event("stop"))


@pytest.mark.parametrize("tool", sorted(EXTRACTION_TOOL_ALLOWLIST))
def test_pre_and_post_tool_kept_for_allowlisted_tools(tool: str) -> None:
    assert is_meaningful_for_extraction(_event("pre_tool", {"tool_name": tool, "tool_input": {}}))
    assert is_meaningful_for_extraction(
        _event("post_tool", {"tool_name": tool, "tool_input": {}, "tool_response": {}})
    )


@pytest.mark.parametrize("tool", ["Read", "Glob", "Grep", "LS", "TodoWrite"])
def test_noisy_tools_dropped_from_extraction(tool: str) -> None:
    assert not is_meaningful_for_extraction(
        _event("pre_tool", {"tool_name": tool, "tool_input": {}})
    )
    assert not is_meaningful_for_extraction(
        _event("post_tool", {"tool_name": tool, "tool_input": {}, "tool_response": {}})
    )


def test_filter_handles_missing_tool_name() -> None:
    assert not is_meaningful_for_extraction(_event("pre_tool", {}))


# --- synthesis (CreateEvent payload) --------------------------------------


def test_user_prompt_renders_user_role() -> None:
    payload = synthesize_extraction_payload(_event("user_prompt", {"prompt": "hello"}))
    assert payload == [{"conversational": {"role": "USER", "content": {"text": "hello"}}}]


def test_session_start_renders_other_role_with_marker() -> None:
    payload = synthesize_extraction_payload(
        _event("session_start", {"source": "startup", "cwd": "/x"})
    )
    [item] = payload
    assert item["conversational"]["role"] == "OTHER"
    text = item["conversational"]["content"]["text"]
    assert "[session_start]" in text
    assert "source=startup" in text
    assert "cwd=/x" in text


def test_pre_tool_renders_tool_role_with_input_serialised() -> None:
    payload = synthesize_extraction_payload(
        _event("pre_tool", {"tool_name": "Bash", "tool_input": {"command": "ls /tmp"}})
    )
    [item] = payload
    assert item["conversational"]["role"] == "TOOL"
    text = item["conversational"]["content"]["text"]
    assert "[pre_tool] Bash" in text
    assert "ls /tmp" in text


def test_post_tool_renders_tool_role_with_response() -> None:
    payload = synthesize_extraction_payload(
        _event(
            "post_tool",
            {"tool_name": "Edit", "tool_input": {}, "tool_response": "ok"},
        )
    )
    text = payload[0]["conversational"]["content"]["text"]
    assert "[post_tool] Edit" in text
    assert "ok" in text


# --- audit namespace ------------------------------------------------------


def test_audit_namespace_is_actor_project_session_with_trailing_slash() -> None:
    sid = uuid4()
    ev = CanonicalEvent(
        actor_id="alice@example.com",
        project_id="acme/repo",
        session_id=sid,
        event_type="user_prompt",
        payload={"prompt": "hi"},
    )
    assert audit_namespace(ev) == f"/audit/alice@example.com/acme/repo/{sid}/"


# --- audit record building ------------------------------------------------


def test_audit_record_shape() -> None:
    ev = _event("user_prompt", {"prompt": "hi"})
    rec = to_audit_record(ev)

    assert rec["requestIdentifier"] == str(ev.event_id)
    assert rec["namespaces"] == [audit_namespace(ev)]
    assert "text" in rec["content"]
    assert isinstance(rec["timestamp"], datetime)
    assert rec["metadata"]["event_type"] == {"stringValue": "user_prompt"}
    assert rec["metadata"]["derived_from_session_id"] == {"stringValue": str(ev.session_id)}


def test_audit_record_text_is_event_model_dump_when_under_cap() -> None:
    ev = _event("user_prompt", {"prompt": "short"})
    rec = to_audit_record(ev)
    decoded = json.loads(rec["content"]["text"])
    assert decoded["event_type"] == "user_prompt"
    assert decoded["payload"]["prompt"] == "short"
    assert "truncated" not in rec["metadata"]


def test_audit_record_truncates_oversize_content_with_sha_and_size() -> None:
    huge_prompt = "x" * (DEFAULT_INLINE_BYTE_CAP + 1000)
    ev = _event("user_prompt", {"prompt": huge_prompt})
    rec = to_audit_record(ev)

    encoded = ev.model_dump_json().encode("utf-8")
    expected_sha = hashlib.sha256(encoded).hexdigest()

    assert len(rec["content"]["text"].encode("utf-8")) <= DEFAULT_INLINE_BYTE_CAP
    assert rec["metadata"]["truncated"] == {"stringValue": "true"}
    assert rec["metadata"]["content_sha256"] == {"stringValue": expected_sha}
    assert rec["metadata"]["original_size_bytes"] == {"numberValue": len(encoded)}


def test_audit_record_propagates_harness_metadata_when_present() -> None:
    ev = _event("user_prompt", {"prompt": "hi"}, metadata={"harness": "claude-code"})
    rec = to_audit_record(ev)
    assert rec["metadata"]["harness"] == {"stringValue": "claude-code"}


def test_audit_record_omits_harness_when_unset() -> None:
    ev = _event("user_prompt", {"prompt": "hi"})
    rec = to_audit_record(ev)
    assert "harness" not in rec["metadata"]


def test_audit_record_request_identifier_is_event_id() -> None:
    ev = _event("user_prompt", {"prompt": "hi"})
    rec_id = to_audit_record(ev)["requestIdentifier"]
    assert UUID(rec_id) == ev.event_id


# --- _to_attribute_values typed-union --------------------------------------


def test_attribute_value_dispatches_by_python_type() -> None:
    """Indirect: build a record and inspect metadata typed-values."""
    ev = _event(
        "user_prompt",
        {"prompt": "x" * (DEFAULT_INLINE_BYTE_CAP + 100)},  # forces metadata fields
    )
    rec = to_audit_record(ev)
    md = rec["metadata"]
    # Strings → stringValue
    assert md["event_type"] == {"stringValue": "user_prompt"}
    # Booleans → stringValue("true"/"false") (AgentCore has no boolean union member)
    assert md["truncated"] == {"stringValue": "true"}
    # Numbers → numberValue
    assert isinstance(md["original_size_bytes"]["numberValue"], int)
