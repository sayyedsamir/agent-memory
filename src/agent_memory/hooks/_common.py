"""Shared hook infrastructure.

Each hook handler reduces to the same skeleton:
  1. Read JSON from stdin (Claude Code's hook payload).
  2. Validate it against the per-event-type Pydantic model.
  3. Construct a CanonicalEvent, write to AgentCore.

`run_hook` factors that skeleton; per-event entry points just bind their
event_type and payload model.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import IO, Callable
from uuid import UUID, uuid4

from agent_memory.config import Config, load_config
from agent_memory.events import (
    PAYLOAD_MODELS,
    CanonicalEvent,
    EventType,
)


log = logging.getLogger(__name__)

# Cursor hook_event_name values (camelCase). Used to detect the harness from
# stdin before normalisation strips harness-only diagnostic fields.
_CURSOR_HOOK_EVENTS = frozenset({
    "sessionStart",
    "sessionEnd",
    "beforeSubmitPrompt",
    "preToolUse",
    "postToolUse",
    "postToolUseFailure",
    "stop",
})

# Claude Code hook_event_name values (PascalCase).
_CLAUDE_CODE_HOOK_EVENTS = frozenset({
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Stop",
})

# The callback builds the MemoryServiceClient it needs and closes it — keeping
# backend wiring out of the shared hook skeleton.
InjectionCallback = Callable[[Config, CanonicalEvent], "str | None"]


PostSpoolCallback = Callable[[Config, CanonicalEvent, "str | None"], None]


def run_hook(
    event_type: EventType,
    *,
    stdin: IO[str] | None = None,
    stderr: IO[str] | None = None,
    stdout: IO[str] | None = None,
    session_id: UUID | None = None,
    injection_callback: InjectionCallback | None = None,
    post_spool_callback: PostSpoolCallback | None = None,
) -> int:
    stdin = stdin or sys.stdin
    stderr = stderr or sys.stderr
    stdout = stdout or sys.stdout

    try:
        raw = stdin.read()
        hook_payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        print(f"agent-memory: invalid JSON on stdin: {exc}", file=stderr)
        return 2

    harness = detect_harness(hook_payload)

    model_cls = PAYLOAD_MODELS[event_type]
    try:
        validated = model_cls.model_validate(_normalize_payload(hook_payload))
    except ValueError as exc:
        print(f"agent-memory {event_type}: invalid hook payload: {exc}", file=stderr)
        return 2

    try:
        config = load_config()
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory: {exc}", file=stderr)
        return 2

    actor_id, project_id, sid = _identity_provider(config, session_id)
    event = CanonicalEvent(
        actor_id=actor_id,
        project_id=project_id,
        session_id=sid,
        event_type=event_type,
        payload=validated.model_dump(),
    )
    event = _event_pre_write_filter(event)

    _spool_event_to_streams(event)

    if post_spool_callback is not None:
        # Defensive: a post-spool side effect (e.g. spawning distillation) must
        # never break the hook — the event is already durably spooled.
        try:
            post_spool_callback(config, event, harness)
        except Exception:
            log.exception("agent-memory %s: post-spool callback failed", event_type)

    if injection_callback is not None:
        block = injection_callback(config, event)
        formatted = format_hook_output(
            harness, event_type, block, stderr=stderr
        )
        if formatted:
            stdout.write(formatted)
            if not formatted.endswith("\n"):
                stdout.write("\n")
            stdout.flush()

    return 0


# Integration seams. Slice 03 swaps `_identity_provider` for STS/git derivation;
# slice 04 swaps `_event_pre_write_filter` for the redaction pipeline. Defaults
# preserve slice 02 behaviour (config.actor_id, config.project_id, fresh UUID
# per fire, no redaction).

def _default_identity_provider(
    config: Config, session_id: UUID | None
) -> tuple[str, str, UUID]:
    return config.actor_id, config.project_id, session_id or uuid4()


def _default_event_pre_write_filter(event: CanonicalEvent) -> CanonicalEvent:
    return event


_identity_provider = _default_identity_provider
_event_pre_write_filter = _default_event_pre_write_filter


def set_identity_provider(
    fn: Callable[[Config, UUID | None], tuple[str, str, UUID]]
) -> None:
    """Slice 03 calls this from agent_memory.identity at import time."""
    global _identity_provider
    _identity_provider = fn


def set_event_pre_write_filter(fn: Callable[[CanonicalEvent], CanonicalEvent]) -> None:
    """Slice 04 calls this from agent_memory.redaction at import time."""
    global _event_pre_write_filter
    _event_pre_write_filter = fn


def reset_seams_to_defaults() -> None:
    """Restore seam defaults. Used by tests to undo production wiring between
    runs and avoid leaking module-level state across tests."""
    global _identity_provider, _event_pre_write_filter
    _identity_provider = _default_identity_provider
    _event_pre_write_filter = _default_event_pre_write_filter


def _spool_event_to_streams(event: CanonicalEvent) -> None:
    """Append the event to the local spool (slice 09 / ADR-0004).

    Audit always; extraction only for events the filter considers meaningful.
    The hook returns as soon as SQLite WAL has the row durable. The
    `agent-memory drainer` process ships pending entries to AgentCore.
    """
    from agent_memory.extraction import is_meaningful_for_extraction
    from agent_memory.spool import SpoolStore, default_spool_path

    store = SpoolStore(default_spool_path())
    try:
        store.append(event=event, stream="audit")
        if is_meaningful_for_extraction(event):
            store.append(event=event, stream="extraction")
    finally:
        store.close()


def detect_harness(hook_payload: dict) -> str | None:
    """Return a harness id from raw hook stdin, or None when unknown.

    Detection runs on the un-normalised payload so Cursor-only keys like
    ``cursor_version`` are still available.
    """
    if not hook_payload:
        return None
    if (
        hook_payload.get("cursor_version") is not None
        or hook_payload.get("hook_event_name") in _CURSOR_HOOK_EVENTS
    ):
        return "cursor"
    if isinstance(hook_payload.get("hook"), str):
        return "codex"
    if hook_payload.get("hook_event_name") in _CLAUDE_CODE_HOOK_EVENTS:
        return "claude_code"
    return None


def format_hook_output(
    harness: str | None,
    event_type: EventType,
    content: str | None,
    *,
    stderr: IO[str],
) -> str | None:
    """Shape hook stdout for the calling harness.

    Claude Code and Codex expect the raw ``<remembered>`` block on stdout.
    Cursor expects JSON and rejects plain text with a parse error.
    """
    if not content:
        return None

    if harness == "cursor":
        if event_type == "session_start":
            return json.dumps({"additional_context": content})
        if event_type == "user_prompt":
            # Cursor's beforeSubmitPrompt schema has no context-injection
            # field; spool the event but do not emit the block as plain text.
            print(
                "agent-memory: Cursor beforeSubmitPrompt cannot inject "
                "topical memory; event spooled only.",
                file=stderr,
            )
            return json.dumps({"continue": True})

    return content


def _normalize_payload(harness_payload: dict) -> dict:
    """Map per-harness hook stdin keys to canonical payload keys.

    Different harnesses send slightly different shapes:

      Claude Code → ``session_id``, ``cwd``, ``hook_event_name``, ``transcript_path``
      Cursor      → ``session_id``, ``workspace_roots`` (list), ``hook_event_name``,
                    ``transcript_path``, plus ``conversation_id``, ``model``,
                    ``cursor_version``, ``user_email``, etc.
      Codex       → ``session_id``, ``cwd``, ``hook``

    We canonicalise these onto:
      - ``harness_session_id`` (from ``session_id``)
      - ``cwd``                 (preferring an explicit ``cwd``; falling back to
                                 ``workspace_roots[0]`` for Cursor)
      - per-event payload fields (``prompt``, ``tool_name``, ``tool_input``, ...)

    Harness-only diagnostic fields (``model``, ``cursor_version``,
    ``user_email``, ``conversation_id``, ``transcript_path``,
    ``hook_event_name``, ``permission_mode``) are dropped — Pydantic
    ``extra='ignore'`` would discard them anyway, but doing it explicitly
    keeps audit records leaner.
    """
    if not harness_payload:
        return {}
    out = dict(harness_payload)

    if "session_id" in out:
        out["harness_session_id"] = out.pop("session_id")

    # Cursor sends `workspace_roots: [path, ...]` instead of `cwd`. Use the
    # first root as the canonical cwd; downstream tenancy code only needs
    # one path to derive project_id from.
    if "cwd" not in out:
        roots = out.get("workspace_roots")
        if isinstance(roots, list) and roots and isinstance(roots[0], str):
            out["cwd"] = roots[0]

    for key in (
        "hook_event_name",
        "transcript_path",
        "permission_mode",
        "workspace_roots",
        "conversation_id",
        "generation_id",
        "model",
        "cursor_version",
        "user_email",
        "is_background_agent",
        "composer_mode",
        "hook",
    ):
        out.pop(key, None)

    return out
