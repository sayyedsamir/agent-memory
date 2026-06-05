from __future__ import annotations

import re
from uuid import uuid4

import pytest

from agent_memory.events import CanonicalEvent
from agent_memory.redaction import DEFAULT_SCRUBBERS, Scrubber, redact_event
from agent_memory.redaction.scrubbers import apply_scrubbers


# --- helpers --------------------------------------------------------------


def _event_with_payload(payload: dict, metadata: dict | None = None) -> CanonicalEvent:
    return CanonicalEvent(
        actor_id="alice@example.com",
        project_id="acme/repo",
        session_id=uuid4(),
        event_type="pre_tool",
        payload={"tool_name": "Bash", "tool_input": payload},
        metadata=metadata or {},
    )


def _scrub_text(text: str) -> tuple[str, dict[str, int]]:
    return apply_scrubbers(text, DEFAULT_SCRUBBERS)


# --- golden-positive: each scrubber fires on its own pattern --------------


def test_aws_access_key_redacted() -> None:
    out, counts = _scrub_text("export AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE")
    assert "<REDACTED:aws_access_key>" in out
    assert "AKIAIOSFODNN7EXAMPLE" not in out
    assert counts.get("aws_access_key") == 1


def test_aws_secret_key_redacted_when_near_secret_keyword() -> None:
    raw = "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    out, counts = _scrub_text(raw)
    assert "<REDACTED:aws_secret_key>" in out
    assert "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY" not in out
    assert counts.get("aws_secret_key") == 1


def test_github_pat_classic_and_finegrained_redacted() -> None:
    raw = (
        "ghp_abcdefghijklmnopqrstuvwx0123456789AB "
        "github_pat_11ABCDEFG0abcdefghijkl_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
    )
    out, counts = _scrub_text(raw)
    assert "<REDACTED:github_pat>" in out
    assert "ghp_" not in out
    assert "github_pat_" not in out
    assert counts.get("github_pat") == 2


def test_jwt_redacted() -> None:
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.signature_here_xxx"
    out, counts = _scrub_text(f"Authorization: Bearer {jwt}")
    assert "<REDACTED:jwt>" in out
    assert "eyJ" not in out
    assert counts.get("jwt") == 1


def test_slack_token_redacted() -> None:
    out, counts = _scrub_text("token=xoxb-12345-67890-abcdefABCDEF")
    assert "<REDACTED:slack_token>" in out
    assert "xoxb-" not in out
    assert counts.get("slack_token") == 1


def test_private_key_header_redacted() -> None:
    raw = "-----BEGIN OPENSSH PRIVATE KEY-----\nbody\n-----END OPENSSH PRIVATE KEY-----"
    out, counts = _scrub_text(raw)
    assert "<REDACTED:private_key_header>" in out
    assert "BEGIN OPENSSH PRIVATE KEY" not in out
    assert counts.get("private_key_header") == 1


def test_env_assignment_preserves_key_name() -> None:
    out, counts = _scrub_text("PASSWORD=hunter2 TOKEN=abc123 API_KEY=verysecret")
    assert "PASSWORD=<REDACTED:env_assignment>" in out
    assert "TOKEN=<REDACTED:env_assignment>" in out
    assert "API_KEY=<REDACTED:env_assignment>" in out
    assert "hunter2" not in out
    assert counts.get("env_assignment") == 3


# --- golden-negative: false-positive resistance ---------------------------


def test_git_sha_not_redacted() -> None:
    raw = "commit a1b2c3d4e5f60718293a4b5c6d7e8f9012345678 reverts feature X"
    out, _ = _scrub_text(raw)
    assert out == raw


def test_uuid_v4_not_redacted() -> None:
    raw = "session 550e8400-e29b-41d4-a716-446655440000 created"
    out, _ = _scrub_text(raw)
    assert out == raw


def test_base64_in_commit_message_without_secret_context_not_redacted() -> None:
    # A 40-char base64-ish blob with no `secret` token within 80 chars stays.
    raw = "build artifact AbcdEfghIjklMnopQrstUvwxYzAbcdEfghIjklMn checksum"
    out, _ = _scrub_text(raw)
    assert out == raw


def test_normal_english_not_redacted() -> None:
    raw = "User said the password should rotate every 90 days."
    out, _ = _scrub_text(raw)
    # "password" appears in prose, but env-assignment requires `=` after the key.
    assert out == raw


def test_file_path_with_hex_components_not_redacted() -> None:
    raw = "/var/cache/build/artifacts/a1b2c3d4e5f60718.tar.gz"
    out, _ = _scrub_text(raw)
    assert out == raw


# --- idempotency ----------------------------------------------------------


def test_redact_event_is_idempotent() -> None:
    event = _event_with_payload({"command": "GITHUB_TOKEN=ghp_aaaaaaaaaaaaaaaaaaaa1234567890ABCD git push"})
    once = redact_event(event)
    twice = redact_event(once)
    # Payload identical after re-pass.
    assert once.payload == twice.payload
    # Re-pass adds zero new redactions.
    once_redactions = once.metadata.get("redactions", [])
    twice_redactions = twice.metadata.get("redactions", [])
    assert len(once_redactions) == len(twice_redactions)


def test_typed_marker_is_not_self_redacted() -> None:
    raw = "<REDACTED:aws_access_key> appears multiple times <REDACTED:github_pat>"
    out, counts = _scrub_text(raw)
    assert out == raw
    assert counts == {}


# --- tree walk ------------------------------------------------------------


def test_tree_walk_reaches_strings_at_every_depth() -> None:
    event = _event_with_payload(
        {
            "command": "AKIAAAAAAAAAAAAAAAAA at top",
            "nested": {
                "deeper": [
                    {"key": "ghp_aaaaaaaaaaaaaaaaaaaa1234567890ABCD"},
                    {"another": "PASSWORD=hunter2"},
                ],
                "more": {
                    "yetmore": "eyJhbGciOiJIUzI1NiJ9.eyJ4IjoxfQ.sig_yyy",
                },
            },
        },
    )
    out = redact_event(event)
    flat = repr(out.payload)
    assert "<REDACTED:aws_access_key>" in flat
    assert "<REDACTED:github_pat>" in flat
    assert "<REDACTED:env_assignment>" in flat
    assert "<REDACTED:jwt>" in flat
    paths = {r["path"] for r in out.metadata["redactions"]}
    # Every leaf gets a discrete entry — at least four paths recorded.
    assert len(paths) >= 4


def test_metadata_strings_are_walked_too() -> None:
    event = _event_with_payload(
        {"command": "ls"},
        metadata={"comment": "key was AKIAAAAAAAAAAAAAAAAA"},
    )
    out = redact_event(event)
    assert "<REDACTED:aws_access_key>" in out.metadata["comment"]


def test_no_redactions_when_clean() -> None:
    event = _event_with_payload({"command": "ls -la /tmp"})
    out = redact_event(event)
    assert "redactions" not in out.metadata


# --- fail-closed ----------------------------------------------------------


class _ExplodingPattern:
    def subn(self, _repl, _text):
        raise RuntimeError("boom")


def test_failed_scrubber_drops_payload_and_records_failure() -> None:
    bad = Scrubber(
        name="exploder",
        pattern=_ExplodingPattern(),  # type: ignore[arg-type]
        replacement="<REDACTED:exploder>",
    )
    event = _event_with_payload({"command": "ls"})
    out = redact_event(event, scrubbers=[bad])

    assert out.payload == {}
    assert out.metadata["redaction_failure"] is True
    assert "boom" in out.metadata["redaction_failure_reason"]


def test_failed_scrubber_preserves_original_metadata_keys() -> None:
    bad = Scrubber(
        name="exploder",
        pattern=_ExplodingPattern(),  # type: ignore[arg-type]
        replacement="<REDACTED:exploder>",
    )
    event = _event_with_payload(
        {"command": "ls"},
        metadata={"original_key": "preserved", "redactions": ["should-be-stripped"]},
    )
    out = redact_event(event, scrubbers=[bad])

    assert out.metadata["original_key"] == "preserved"
    assert out.metadata["redaction_failure"] is True
    # Misleading partial redactions list is stripped.
    assert "redactions" not in out.metadata
