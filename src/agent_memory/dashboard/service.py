"""Dashboard backend — thin wrapper over admin, toolset, and Postgres."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from agent_memory.admin import collect_status, parse_duration, query_audit
from agent_memory.backend.namespace import EventFilter
from agent_memory.backend.types import MemoryRecord, json_safe
from agent_memory.config import Config
from agent_memory.dashboard.audit import (
    AuditEventView,
    audit_event_to_dict,
    group_sessions,
    parse_audit_record,
    session_summary_to_dict,
    sort_events,
)
from agent_memory.dashboard.memory_display import (
    format_memory_display,
    format_remembered_block,
)
from agent_memory.identity import resolve_actor_id
from agent_memory.injection import profile
from agent_memory.installers import KNOWN_INSTALLERS
from agent_memory.installers.base import load_json_or_empty
from agent_memory.mcp_toolset import AgentMemoryToolset
from agent_memory.spool import SpoolStore, default_spool_path
from agent_memory.spool.store import DeadLetterEntry
from agent_memory.tenancy import resolve_project_id


log = logging.getLogger(__name__)

_MEMORY_KINDS = ("profile", "semantic", "summary")
_DEFAULT_LIST_LIMIT = 100

_HARNESS_MARKER_FILES: dict[str, list[str]] = {
    "claude-code": [".claude/settings.json", ".mcp.json"],
    "cursor": [".cursor/hooks.json", ".cursor/mcp.json"],
    "codex": [".codex/hooks.json"],
}


@dataclass(frozen=True)
class Scope:
    actor_id: str
    project_id: str


class ApiError(Exception):
    code: str
    message: str
    status: int = 400

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class DashboardService:
    """Per-scope dashboard operations. Reuses the MCP toolset for mutations."""

    def __init__(
        self,
        *,
        config: Config,
        client: Any | None = None,
        actor_id: str | None = None,
        project_id: str | None = None,
        project_root: Path | None = None,
    ) -> None:
        self._config = config
        if client is None:
            from agent_memory.backend.service_client import MemoryServiceClient

            client = MemoryServiceClient.from_config(config)
        self._client = client
        self._actor_id = actor_id or resolve_actor_id(config)
        self._project_id = project_id or resolve_project_id(config)
        self._project_root = project_root or Path.cwd()

    @property
    def scope(self) -> Scope:
        return Scope(actor_id=self._actor_id, project_id=self._project_id)

    def with_scope(
        self,
        *,
        actor_id: str | None = None,
        project_id: str | None = None,
    ) -> "DashboardService":
        return DashboardService(
            config=self._config,
            client=self._client,
            actor_id=actor_id or self._actor_id,
            project_id=project_id or self._project_id,
            project_root=self._project_root,
        )

    def _toolset(self) -> AgentMemoryToolset:
        return AgentMemoryToolset(
            config=self._config,
            client=self._client,
            actor_id=self._actor_id,
            project_id=self._project_id,
        )

    # --- overview --------------------------------------------------------

    def overview(self) -> dict[str, Any]:
        spool_path = default_spool_path()
        spool = SpoolStore(spool_path) if spool_path.exists() else None
        try:
            report = collect_status(self._config, spool=spool, client=self._client)
        finally:
            if spool is not None:
                spool.close()

        pending = report.spool.pending
        return {
            "scope": {"actor_id": self._actor_id, "project_id": self._project_id},
            "spool": report.to_dict()["spool"],
            "service": report.to_dict()["service"],
            "drainer_hint": (
                "Run `agent-memory drain` to flush pending spool entries."
                if pending > 0
                else None
            ),
            "dead_letter": self.dead_letter_entries()["entries"],
            "injection_preview": self._safe_injection_preview(),
        }

    def _safe_injection_preview(self) -> dict[str, Any]:
        try:
            return self.injection_preview()
        except Exception as exc:
            return {
                "status": f"error:{type(exc).__name__}",
                "block": None,
                "ids": [],
                "detail": {"message": str(exc)},
            }

    # --- config ----------------------------------------------------------

    def configuration(self) -> dict[str, Any]:
        return {
            "service_url_set": bool(self._config.service_url),
            "reasoning": {
                "provider_chain": list(self._config.reasoning.provider_chain),
            },
            "scope": {"actor_id": self._actor_id, "project_id": self._project_id},
            "harnesses": self._harness_status(),
            "project_root": str(self._project_root),
        }

    def _harness_status(self) -> list[dict[str, Any]]:
        root = self._project_root
        out: list[dict[str, Any]] = []
        for installer in KNOWN_INSTALLERS:
            paths = _HARNESS_MARKER_FILES.get(installer.name, [])
            installed = any(
                _json_contains_agent_memory(load_json_or_empty(root / rel))
                for rel in paths
            )
            out.append(
                {
                    "name": installer.name,
                    "detected_on_path": installer.detect(),
                    "installed_in_project": installed,
                }
            )
        return out

    # --- memories --------------------------------------------------------

    def list_memories(
        self,
        *,
        kind: str,
        query: str | None = None,
        top_k: int = 20,
    ) -> dict[str, Any]:
        if kind not in _MEMORY_KINDS:
            raise ApiError("invalid_kind", f"kind must be one of {_MEMORY_KINDS}")

        top_k = min(max(1, top_k), _DEFAULT_LIST_LIMIT)
        toolset = self._toolset()
        error: ApiError | None = None
        records: list[dict[str, Any]] = []

        try:
            if kind == "profile":
                records = [_enrich_memory_dict(r) for r in toolset.profile_summary()]
            elif kind == "semantic":
                if query and query.strip():
                    records = [
                        _enrich_memory_dict(r)
                        for r in toolset.search_memory(query=query, top_k=top_k)
                    ]
                else:
                    records = self._list_typed("semantic", limit=top_k)
            elif kind == "summary":
                records = self._list_typed("summary", limit=top_k)
        except Exception as exc:
            error = _access_error(exc)

        result: dict[str, Any] = {"kind": kind, "records": records}
        if error:
            result["error"] = {"code": error.code, "message": error.message}
        return result

    def _list_typed(self, mtype: str, *, limit: int) -> list[dict[str, Any]]:
        records = self._client.list_memories(
            actor_id=self._actor_id, type=mtype, project_id=self._project_id, limit=limit
        )
        return [_memory_record_dict(r) for r in records]

    def pin_memory(
        self,
        *,
        content: str,
        tags: list[str] | None = None,
        scope: str = "actor",
    ) -> dict[str, Any]:
        result = self._toolset().pin_memory(content=content, tags=tags, scope=scope)
        return {"memory_id": result.memory_id, "namespace": result.namespace}

    def update_memory(
        self,
        *,
        memory_id: str,
        content: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        self._toolset().update_memory(memory_id=memory_id, content=content, tags=tags)
        return {"updated": True, "memory_id": memory_id}

    def delete_memory(self, *, memory_id: str) -> dict[str, Any]:
        self._toolset().delete_memory(memory_id=memory_id)
        return {"deleted": True, "memory_id": memory_id}

    def injection_preview(self) -> dict[str, Any]:
        result = profile(actor_id=self._actor_id, client=self._client)
        enriched = [_enrich_memory_dict(r) for r in self._toolset().profile_summary()]
        formatted = format_remembered_block(enriched) if enriched else None
        return {
            "status": result.status,
            "block": result.block,
            "formatted_block": formatted or result.block,
            "ids": result.ids,
            "detail": result.detail,
            "records": enriched,
        }

    # --- audit -----------------------------------------------------------

    def audit_sessions(
        self,
        *,
        since: str | None = None,
        limit: int = _DEFAULT_LIST_LIMIT,
        hide_noise: bool = True,
        min_events: int = 1,
    ) -> dict[str, Any]:
        events, error = self._fetch_audit_events(since=since, limit=limit)
        sessions = group_sessions(events, hide_noise=hide_noise, min_events=min_events)
        return {
            "sessions": [session_summary_to_dict(s) for s in sessions],
            "total_events": len(events),
            "error": _error_dict(error),
        }

    def audit_session(
        self,
        session_id: str,
        *,
        limit: int = _DEFAULT_LIST_LIMIT,
    ) -> dict[str, Any]:
        limit = min(max(1, limit), _DEFAULT_LIST_LIMIT)
        try:
            rows = self._client.query_events(
                EventFilter(
                    actor_id=self._actor_id,
                    project_id=self._project_id,
                    session_id=session_id,
                ),
                limit=limit,
            )
        except Exception as exc:
            return {
                "session_id": session_id,
                "events": [],
                "error": _error_dict(_access_error(exc)),
            }
        events = sort_events([parse_audit_record(r) for r in rows])
        return {
            "session_id": session_id,
            "events": [audit_event_to_dict(e) for e in events],
            "error": None,
        }

    def export_session(
        self,
        session_id: str,
        *,
        limit: int = _DEFAULT_LIST_LIMIT,
    ) -> list[dict[str, Any]]:
        return self.audit_session(session_id, limit=limit)["events"]

    def _fetch_audit_events(
        self,
        *,
        since: str | None,
        limit: int,
    ) -> tuple[list[AuditEventView], ApiError | None]:
        since_delta: timedelta | None = None
        if since:
            try:
                since_delta = parse_duration(since)
            except ValueError as exc:
                raise ApiError("invalid_since", str(exc)) from exc

        try:
            rows = query_audit(
                self._client,
                actor=self._actor_id,
                project=self._project_id,
                since=since_delta,
                limit=limit,
            )
        except Exception as exc:
            return [], _access_error(exc)

        return [parse_audit_record(r) for r in rows], None

    # --- spool dead-letter -----------------------------------------------

    def dead_letter_entries(self, *, limit: int = 100) -> dict[str, Any]:
        spool_path = default_spool_path()
        if not spool_path.exists():
            return {"entries": []}
        spool = SpoolStore(spool_path)
        try:
            entries = spool.list_dead_lettered(limit=limit)
        finally:
            spool.close()
        return {"entries": [_dead_letter_dict(e) for e in entries]}


def _memory_record_dict(record: MemoryRecord) -> dict[str, Any]:
    return _enrich_memory_dict(
        {
            "memory_id": record.record_id,
            "text": record.text,
            "score": record.score,
            "namespaces": record.namespaces,
            "metadata": record.metadata,
            "created_at": record.created_at,
        }
    )


def _enrich_memory_dict(record: dict[str, Any]) -> dict[str, Any]:
    display = format_memory_display(record.get("text"))
    return json_safe(
        {
            **record,
            "display_text": display["display_text"],
            "preference": display["preference"],
            "context": display["context"],
            "categories": display["categories"],
        }
    )


def _dead_letter_dict(entry: DeadLetterEntry) -> dict[str, Any]:
    # Works across streams: audit/extraction payloads are CanonicalEvent dicts;
    # memory_write payloads are distilled candidates. Read fields generically.
    p = entry.payload
    return {
        "event_id": entry.event_id,
        "stream": entry.stream,
        "created_at": entry.created_at.isoformat(),
        "dead_letter_at": entry.dead_letter_at.isoformat(),
        "attempt_count": entry.attempt_count,
        "last_error": entry.last_error,
        "event_type": p.get("event_type") or p.get("type"),
        "session_id": str(p.get("session_id") or ""),
        "actor_id": p.get("actor_id"),
        "project_id": p.get("project_id"),
    }


def _json_contains_agent_memory(data: dict) -> bool:
    return "agent-memory" in json.dumps(data)


def _access_error(exc: Exception) -> ApiError:
    message = str(exc) or type(exc).__name__
    return ApiError("upstream_error", message, status=502)


def _error_dict(error: ApiError | None) -> dict[str, str] | None:
    if error is None:
        return None
    return {"code": error.code, "message": error.message}
