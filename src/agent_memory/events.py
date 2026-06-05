"""Canonical event schema.

`CanonicalEvent` is the internal contract between hooks, redaction, spool,
and backend. Slice 02 ships per-event-type payload models that hook handlers
use to validate harness stdin before constructing a CanonicalEvent. The event's
`payload` field stays a dict so spool serialization and forward-evolution stay
simple — discriminated union typing lands when slice 09 needs to read events
back off disk.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field


EventType = Literal[
    "session_start",
    "user_prompt",
    "pre_tool",
    "post_tool",
    "stop",
]


class CanonicalEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    event_id: UUID = Field(default_factory=uuid4)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    actor_id: str
    project_id: str
    session_id: UUID
    event_type: EventType
    payload: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


# Per-event-type payload models. Hooks validate harness stdin against these
# before constructing CanonicalEvent. They are deliberately permissive at the
# string/dict boundary — the harness owns these shapes, we don't.

class _PayloadBase(BaseModel):
    model_config = ConfigDict(extra="ignore")
    cwd: str | None = None
    harness_session_id: str | None = None


class SessionStartPayload(_PayloadBase):
    source: str | None = None  # Claude Code: "startup" | "resume" | "clear" | "compact"


class UserPromptPayload(_PayloadBase):
    prompt: str = ""


class PreToolPayload(_PayloadBase):
    tool_name: str
    tool_input: dict[str, Any] = Field(default_factory=dict)


class PostToolPayload(_PayloadBase):
    tool_name: str
    tool_input: dict[str, Any] = Field(default_factory=dict)
    tool_response: Any = None


class StopPayload(_PayloadBase):
    stop_hook_active: bool | None = None


PAYLOAD_MODELS: dict[EventType, type[_PayloadBase]] = {
    "session_start": SessionStartPayload,
    "user_prompt": UserPromptPayload,
    "pre_tool": PreToolPayload,
    "post_tool": PostToolPayload,
    "stop": StopPayload,
}
