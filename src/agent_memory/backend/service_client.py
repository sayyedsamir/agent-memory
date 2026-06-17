"""HTTP client for the memory service — the adapter's only backend handle.

Replaces direct `PostgresClient` + `EmbeddingClient` use on the client side.
Method names match `PostgresClient` so call sites barely change, but there are
no vectors here: `upsert_memory`/`update_memory` take `content` text and
`search_memories` takes a `query` string — the *server* embeds.

Accepts an injected `httpx.Client` so tests can drive it through
`httpx.ASGITransport(app=...)` over the in-process server app (no network).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional, Sequence

from agent_memory.backend.namespace import EventFilter
from agent_memory.backend.types import MemoryRecord


log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 10.0


def _record_from_json(d: dict) -> MemoryRecord:
    return MemoryRecord(
        record_id=str(d.get("memory_id") or ""),
        text=d.get("text") or "",
        namespaces=list(d.get("namespaces") or []),
        metadata=dict(d.get("metadata") or {}),
        score=d.get("score"),
        created_at=d.get("created_at"),
    )


def _serialize_event_row(row: dict) -> dict:
    out = dict(row)
    for key in ("event_id", "session_id"):
        if key in out and out[key] is not None:
            out[key] = str(out[key])
    ts = out.get("event_ts")
    if isinstance(ts, datetime):
        out["event_ts"] = ts.isoformat()
    return out


class MemoryServiceClient:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        client: Any | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        if client is None and not base_url:
            raise ValueError("MemoryServiceClient requires `base_url` or `client`")
        self._owns_client = client is None
        if client is None:
            import httpx

            headers = {"Authorization": f"Bearer {token}"} if token else {}
            client = httpx.Client(base_url=base_url, headers=headers, timeout=timeout)
        self._http = client

    @classmethod
    def from_config(cls, config: Any) -> "MemoryServiceClient":
        if not config.service_url:
            raise ValueError("config.service_url is not set")
        return cls(base_url=config.service_url, token=config.service_token)

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    # --- health ------------------------------------------------------------

    def ping(self) -> bool:
        try:
            resp = self._http.get("/health")
            return resp.status_code == 200 and bool(resp.json().get("ok"))
        except Exception as exc:
            log.debug("agent-memory: service ping failed: %s", exc)
            return False

    # --- events ------------------------------------------------------------

    def insert_events(self, rows: Sequence[dict]) -> int:
        rows = list(rows)
        if not rows:
            return 0
        resp = self._http.post(
            "/events", json={"rows": [_serialize_event_row(r) for r in rows]}
        )
        resp.raise_for_status()
        return int(resp.json().get("inserted", 0))

    def query_events(
        self, filt: EventFilter, *, since: Optional[datetime] = None, limit: int = 100
    ) -> list[dict]:
        params: dict[str, Any] = {"limit": limit}
        if filt.actor_id is not None:
            params["actor"] = filt.actor_id
        if filt.project_id is not None:
            params["project"] = filt.project_id
        if filt.session_id is not None:
            params["session"] = filt.session_id
        if since is not None:
            params["since"] = since.isoformat()
        resp = self._http.get("/events", params=params)
        resp.raise_for_status()
        return resp.json().get("events", [])

    # --- memories ----------------------------------------------------------

    def upsert_memory(
        self,
        *,
        actor_id: str,
        type: str,
        content: str,
        project_id: Optional[str] = None,
        metadata: dict[str, Any] | None = None,
        strength: float = 1.0,
        pinned: bool = False,
        source: dict[str, Any] | None = None,
    ) -> str:
        resp = self._http.post(
            "/memories",
            json={
                "actor_id": actor_id,
                "type": type,
                "content": content,
                "project_id": project_id,
                "metadata": metadata or {},
                "strength": strength,
                "pinned": pinned,
                "source": source or {},
            },
        )
        resp.raise_for_status()
        return str(resp.json().get("id") or "")

    def update_memory(
        self,
        *,
        memory_id: str,
        content: Optional[str] = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        body: dict[str, Any] = {}
        if content is not None:
            body["content"] = content
        if metadata is not None:
            body["metadata"] = metadata
        resp = self._http.patch(f"/memories/{memory_id}", json=body)
        resp.raise_for_status()

    def delete_memory(self, *, memory_id: str) -> None:
        resp = self._http.request("DELETE", f"/memories/{memory_id}")
        resp.raise_for_status()

    def list_memories(
        self,
        *,
        actor_id: str,
        type: str,
        project_id: Optional[str] = None,
        limit: int = 20,
    ) -> list[MemoryRecord]:
        params: dict[str, Any] = {"actor": actor_id, "type": type, "limit": limit}
        if project_id is not None:
            params["project"] = project_id
        resp = self._http.get("/memories", params=params)
        resp.raise_for_status()
        return [_record_from_json(d) for d in resp.json().get("records", [])]

    def search_memories(
        self,
        *,
        actor_id: str,
        query: str,
        type: str = "semantic",
        project_id: Optional[str] = None,
        top_k: int = 3,
    ) -> list[MemoryRecord]:
        resp = self._http.post(
            "/memories/search",
            json={
                "actor_id": actor_id,
                "query": query,
                "type": type,
                "project_id": project_id,
                "top_k": top_k,
            },
        )
        resp.raise_for_status()
        return [_record_from_json(d) for d in resp.json().get("records", [])]
