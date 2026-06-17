"""Starlette HTTP app for the memory service (`agent-memory server`).

Thin transport over `MemoryService`: parse JSON, (de)serialize UUID/datetime,
delegate. Embedding + Postgres live behind the service. Optional bearer-token
auth via `AGENT_MEMORY_SERVICE_TOKEN`.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from agent_memory.backend.namespace import EventFilter
from agent_memory.backend.types import MemoryRecord


log = logging.getLogger(__name__)

DEFAULT_PORT = 7000


def _json(data: Any, status: int = 200) -> Response:
    # default=str converts UUID + datetime safely.
    return Response(
        json.dumps(data, default=str), status_code=status, media_type="application/json"
    )


def _record_to_json(r: MemoryRecord) -> dict[str, Any]:
    return {
        "memory_id": r.record_id,
        "text": r.text,
        "score": r.score,
        "namespaces": r.namespaces,
        "metadata": r.metadata,
        "created_at": r.created_at,
    }


def _parse_event_row(raw: dict) -> dict:
    """Coerce JSON event fields back to the types PostgresClient expects."""
    row = dict(raw)
    if "event_id" in row:
        row["event_id"] = UUID(str(row["event_id"]))
    if "session_id" in row:
        row["session_id"] = UUID(str(row["session_id"]))
    ts = row.get("event_ts")
    if isinstance(ts, str):
        row["event_ts"] = datetime.fromisoformat(ts)
    return row


def create_server_app(service: Any, *, token: Optional[str] = None) -> Starlette:
    """Build the Starlette app around a `MemoryService` (or a fake in tests)."""

    def _auth_ok(request: Request) -> bool:
        if not token:
            return True
        header = request.headers.get("authorization", "")
        return header == f"Bearer {token}"

    def _unauthorized() -> Response:
        return _json({"error": "unauthorized"}, status=401)

    async def health(request: Request) -> Response:
        try:
            service.ping()
        except Exception as exc:  # surface unreachable DB as 503
            return _json({"ok": False, "error": str(exc)}, status=503)
        return _json({"ok": True})

    async def post_events(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        body = await request.json()
        rows = [_parse_event_row(r) for r in body.get("rows", [])]
        n = service.insert_events(rows)
        return _json({"inserted": n})

    async def get_events(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        q = request.query_params
        since = datetime.fromisoformat(q["since"]) if q.get("since") else None
        filt = EventFilter(
            actor_id=q.get("actor") or None,
            project_id=q.get("project") or None,
            session_id=q.get("session") or None,
        )
        limit = int(q.get("limit", 100))
        rows = service.query_events(filt, since=since, limit=limit)
        return _json({"events": rows})

    async def post_memories(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        b = await request.json()
        if not b.get("content"):
            return _json({"error": "content is required"}, status=400)
        memory_id = service.upsert_memory(
            actor_id=b["actor_id"],
            type=b.get("type", "semantic"),
            content=b["content"],
            project_id=b.get("project_id"),
            metadata=b.get("metadata"),
            strength=float(b.get("strength", 1.0)),
            pinned=bool(b.get("pinned", False)),
            source=b.get("source"),
        )
        return _json({"id": memory_id})

    async def get_memories(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        q = request.query_params
        records = service.list_memories(
            actor_id=q["actor"],
            type=q.get("type", "preference"),
            project_id=q.get("project") or None,
            limit=int(q.get("limit", 20)),
        )
        return _json({"records": [_record_to_json(r) for r in records]})

    async def search_memories(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        b = await request.json()
        if not b.get("query"):
            return _json({"records": []})
        records = service.search_memories(
            actor_id=b["actor_id"],
            query=b["query"],
            type=b.get("type", "semantic"),
            project_id=b.get("project_id"),
            top_k=int(b.get("top_k", 3)),
        )
        return _json({"records": [_record_to_json(r) for r in records]})

    async def patch_memory(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        memory_id = request.path_params["memory_id"]
        b = await request.json()
        service.update_memory(
            memory_id=memory_id, content=b.get("content"), metadata=b.get("metadata")
        )
        return _json({"updated": True, "memory_id": memory_id})

    async def delete_memory(request: Request) -> Response:
        if not _auth_ok(request):
            return _unauthorized()
        memory_id = request.path_params["memory_id"]
        service.delete_memory(memory_id=memory_id)
        return _json({"deleted": True, "memory_id": memory_id})

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/events", post_events, methods=["POST"]),
        Route("/events", get_events, methods=["GET"]),
        Route("/memories", post_memories, methods=["POST"]),
        Route("/memories", get_memories, methods=["GET"]),
        Route("/memories/search", search_memories, methods=["POST"]),
        Route("/memories/{memory_id}", patch_memory, methods=["PATCH"]),
        Route("/memories/{memory_id}", delete_memory, methods=["DELETE"]),
    ]
    return Starlette(routes=routes)


def run_server(*, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> int:
    """Build the service from config and serve it with uvicorn."""
    import uvicorn

    from agent_memory.config import load_config
    from agent_memory.server.service import MemoryService

    config = load_config()
    if not config.database_url:
        import sys

        print(
            "agent-memory server: database_url is required (set DATABASE_URL or "
            "config.toml).",
            file=sys.stderr,
        )
        return 2
    service = MemoryService.from_config(config)
    app = create_server_app(service, token=config.service_token)
    uvicorn.run(app, host=host, port=port)
    return 0
