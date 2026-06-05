"""Hook handler tests, parametrized across all five lifecycle events.

Each hook reduces to the same skeleton (`hooks._common.run_hook`), so behavioural
tests live here once. Per-event payload assertions live in the parametrized
`expected_payload_*` checks below.
"""

from __future__ import annotations

import importlib
import io
import json
from pathlib import Path
from typing import Callable
from unittest.mock import MagicMock, patch

import pytest

from agent_memory.hooks._common import detect_harness, format_hook_output
from tests.conftest import load_hook_fixture


HOOKS = [
    ("session_start", "session_start", "session-start"),
    ("user_prompt_submit", "user_prompt", "user-prompt-submit"),
    ("pre_tool_use", "pre_tool", "pre-tool-use"),
    ("post_tool_use", "post_tool", "post-tool-use"),
    ("stop", "stop", "stop"),
]


# Events that the slice-08 extraction filter keeps for CreateEvent.
EXTRACTION_KEPT_HOOKS = [h for h in HOOKS if h[0] != "stop"]
# Events the filter drops from the extraction stream.
EXTRACTION_DROPPED_HOOKS = [h for h in HOOKS if h[0] == "stop"]


def _read_spool_streams() -> dict[str, list]:
    """Return all pending spool entries grouped by stream."""
    from agent_memory.spool import SpoolStore, default_spool_path
    store = SpoolStore(default_spool_path())
    try:
        entries = store.list_pending(limit=100)
    finally:
        store.close()
    out: dict[str, list] = {"audit": [], "extraction": []}
    for e in entries:
        out[e.stream].append(e)
    return out


def _run_hook(module_name: str) -> int:
    fixture = load_hook_fixture("claude_code", module_name)
    stdin = io.StringIO(json.dumps(fixture))
    module = importlib.import_module(f"agent_memory.hooks.{module_name}")
    return module.run(stdin=stdin)


@pytest.mark.parametrize("module_name,event_type,_cli_name", HOOKS)
def test_each_hook_spools_audit_entry(
    module_name: str, event_type: str, _cli_name: str, write_config: Path,
) -> None:
    """Slice 09: hook returns after appending to the spool. Audit always."""
    rc = _run_hook(module_name)
    assert rc == 0

    streams = _read_spool_streams()
    assert len(streams["audit"]) == 1, f"expected one audit row, got {streams}"

    audit_entry = streams["audit"][0]
    assert audit_entry.event.event_type == event_type
    assert audit_entry.event.actor_id == "alice@example.com"
    assert audit_entry.event.project_id == "acme/repo"


@pytest.mark.parametrize("module_name,event_type,_cli_name", EXTRACTION_KEPT_HOOKS)
def test_meaningful_events_spool_extraction_entry(
    module_name: str, event_type: str, _cli_name: str, write_config: Path,
) -> None:
    rc = _run_hook(module_name)
    assert rc == 0

    streams = _read_spool_streams()
    assert len(streams["extraction"]) == 1, f"expected extraction row, got {streams}"
    assert streams["extraction"][0].event.event_type == event_type


@pytest.mark.parametrize("module_name,event_type,_cli_name", EXTRACTION_DROPPED_HOOKS)
def test_filtered_events_skip_extraction_entry(
    module_name: str, event_type: str, _cli_name: str, write_config: Path,
) -> None:
    rc = _run_hook(module_name)
    assert rc == 0

    streams = _read_spool_streams()
    assert streams["extraction"] == []
    assert len(streams["audit"]) == 1


def test_hook_does_not_call_agentcore_directly(
    fake_boto_client: MagicMock, write_config: Path,
) -> None:
    """Slice 09: hook write path is spool-only. AgentCore round-trips happen
    in the drainer, not the hook."""
    with patch("agent_memory.backend.agentcore.boto3.client", return_value=fake_boto_client):
        _run_hook("user_prompt_submit")

    fake_boto_client.batch_create_memory_records.assert_not_called()
    fake_boto_client.create_event.assert_not_called()


# --- normalisation: Cursor workspace_roots → canonical cwd ---------------


def test_cursor_session_start_maps_workspace_roots_to_cwd(write_config: Path) -> None:
    """Cursor sends `workspace_roots: [path]` instead of `cwd`. The
    `_normalize_payload` step in `hooks/_common.py` must surface the first
    workspace root as the canonical `cwd` for the SessionStartPayload."""
    fixture = load_hook_fixture("cursor", "session_start")
    stdin = io.StringIO(json.dumps(fixture))
    from agent_memory.hooks.session_start import run

    rc = run(stdin=stdin)
    assert rc == 0

    streams = _read_spool_streams()
    event = json.loads(streams["audit"][0].event.model_dump_json())
    assert event["payload"]["cwd"] == "/Users/alice/projects/acme"
    assert event["payload"]["harness_session_id"] == "cursor-sess-abc123"


def test_cursor_diagnostics_fields_are_dropped_from_payload(write_config: Path) -> None:
    """`model`, `cursor_version`, `user_email` etc. don't belong in our
    canonical payload — they're per-IDE noise. _normalize_payload should
    strip them so audit records stay lean."""
    fixture = load_hook_fixture("cursor", "user_prompt_submit")
    stdin = io.StringIO(json.dumps(fixture))
    from agent_memory.hooks.user_prompt_submit import run

    rc = run(stdin=stdin)
    assert rc == 0

    streams = _read_spool_streams()
    event = json.loads(streams["audit"][0].event.model_dump_json())
    payload = event["payload"]
    for noisy in (
        "model", "cursor_version", "user_email", "conversation_id",
        "is_background_agent", "composer_mode", "generation_id", "transcript_path",
    ):
        assert noisy not in payload, f"{noisy!r} leaked into canonical payload"


def test_detect_harness_from_cursor_and_claude_fixtures() -> None:
    cursor = load_hook_fixture("cursor", "session_start")
    claude = load_hook_fixture("claude_code", "session_start")
    codex = load_hook_fixture("codex", "session_start")

    assert detect_harness(cursor) == "cursor"
    assert detect_harness(claude) == "claude_code"
    assert detect_harness(codex) == "codex"


def test_format_hook_output_cursor_session_start_json() -> None:
    block = '<remembered source="profile">\n- pref\n</remembered>'
    stderr = io.StringIO()
    out = format_hook_output("cursor", "session_start", block, stderr=stderr)
    assert json.loads(out or "") == {"additional_context": block}


def test_format_hook_output_claude_code_passthrough() -> None:
    block = '<remembered source="profile">\n- pref\n</remembered>'
    stderr = io.StringIO()
    out = format_hook_output("claude_code", "session_start", block, stderr=stderr)
    assert out == block


# --- cross-harness stdin parsing (slice 12) ------------------------------


CROSS_HARNESS_HOOKS = [
    (harness, module, event)
    for harness in ("claude_code", "cursor", "codex")
    for module, event, _ in HOOKS
]


@pytest.mark.parametrize("harness,module_name,event_type", CROSS_HARNESS_HOOKS)
def test_each_harness_stdin_produces_spooled_event(
    harness: str, module_name: str, event_type: str, write_config: Path,
) -> None:
    """Slice 12 acceptance: hook handlers accept Claude Code, Cursor, AND
    Codex stdin payloads from committed fixtures. Each harness's payload
    shape gets normalised and lands in the audit spool."""
    fixture = load_hook_fixture(harness, module_name)
    stdin = io.StringIO(json.dumps(fixture))
    module = importlib.import_module(f"agent_memory.hooks.{module_name}")

    rc = module.run(stdin=stdin)
    assert rc == 0

    streams = _read_spool_streams()
    assert len(streams["audit"]) == 1, f"{harness}/{module_name}: {streams}"
    entry = streams["audit"][0]
    assert entry.event.event_type == event_type
    # session_id from the harness fixture should round-trip into the
    # canonical event's metadata.
    assert entry.event.payload.get("harness_session_id", "").startswith(
        {"claude_code": "claude-code-",
         "cursor": "cursor-",
         "codex": "codex-"}[harness]
    )


@pytest.mark.parametrize("module_name,event_type,_cli_name", HOOKS)
def test_invalid_json_returns_2(
    module_name: str, event_type: str, _cli_name: str, write_config: Path
) -> None:
    module = importlib.import_module(f"agent_memory.hooks.{module_name}")
    stderr = io.StringIO()
    rc = module.run(stdin=io.StringIO("not-json {{{"), stderr=stderr)
    assert rc == 2
    assert "invalid JSON" in stderr.getvalue()


@pytest.mark.parametrize("module_name,event_type,_cli_name", HOOKS)
def test_missing_config_returns_2(
    module_name: str,
    event_type: str,
    _cli_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_MEMORY_CONFIG", "/nonexistent/path/config.toml")
    module = importlib.import_module(f"agent_memory.hooks.{module_name}")
    fixture = load_hook_fixture("claude_code", module_name)
    stderr = io.StringIO()
    rc = module.run(stdin=io.StringIO(json.dumps(fixture)), stderr=stderr)
    assert rc == 2
    assert "config not found" in stderr.getvalue()


# --- per-event payload assertions -----------------------------------------


def _run_hook_capture_event(
    module_name: str, fake_boto_client: MagicMock, write_config: Path
) -> dict:
    """Run the hook and return its canonical event by reading the spool."""
    rc = _run_hook(module_name)
    assert rc == 0
    streams = _read_spool_streams()
    assert streams["audit"], "expected an audit spool entry"
    # Round-trip via JSON so existing tests can assert on dict-shaped fields.
    return json.loads(streams["audit"][0].event.model_dump_json())


def test_user_prompt_submit_propagates_prompt(
    fake_boto_client: MagicMock, write_config: Path
) -> None:
    event = _run_hook_capture_event("user_prompt_submit", fake_boto_client, write_config)
    assert event["event_type"] == "user_prompt"
    assert event["payload"]["prompt"] == "How do I configure auth in this service?"
    assert event["payload"]["harness_session_id"] == "claude-code-sess-abc123"
    assert event["payload"]["cwd"] == "/Users/alice/projects/acme"


def test_session_start_propagates_source(
    fake_boto_client: MagicMock, write_config: Path
) -> None:
    event = _run_hook_capture_event("session_start", fake_boto_client, write_config)
    assert event["event_type"] == "session_start"
    assert event["payload"]["source"] == "startup"
    assert event["payload"]["harness_session_id"] == "claude-code-sess-abc123"


def test_pre_tool_use_propagates_tool_name_and_input(
    fake_boto_client: MagicMock, write_config: Path
) -> None:
    event = _run_hook_capture_event("pre_tool_use", fake_boto_client, write_config)
    assert event["event_type"] == "pre_tool"
    assert event["payload"]["tool_name"] == "Bash"
    assert "TODO" in event["payload"]["tool_input"]["command"]


def test_post_tool_use_propagates_tool_response(
    fake_boto_client: MagicMock, write_config: Path
) -> None:
    event = _run_hook_capture_event("post_tool_use", fake_boto_client, write_config)
    assert event["event_type"] == "post_tool"
    assert event["payload"]["tool_name"] == "Bash"
    assert "auth.py" in event["payload"]["tool_response"]["stdout"]


def test_stop_event(fake_boto_client: MagicMock, write_config: Path) -> None:
    event = _run_hook_capture_event("stop", fake_boto_client, write_config)
    assert event["event_type"] == "stop"
    assert event["payload"]["stop_hook_active"] is True


# Slice 08's `synthesize_extraction_payload` (turn role per event type) is
# now unit-tested in `tests/test_extraction.py` directly. Hook tests no longer
# round-trip through the boto layer for synthesis assertions — the synthesis
# happens at drain time, not hook time.
