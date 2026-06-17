"""Memory service core — composes embedding + Postgres behind one interface.

This is the *server-internal* layer. It owns the only `EmbeddingClient` and
`PostgresClient` in the system: the HTTP app (``server/app.py``) calls these
methods, embedding happens here, and clients never see vectors or hold the
gateway key.

Method names mirror `PostgresClient` so the HTTP layer is a thin pass-through;
the difference is that write/search take *text* and this layer embeds it.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional, Sequence

from agent_memory.backend.namespace import EventFilter
from agent_memory.backend.types import MemoryRecord


log = logging.getLogger(__name__)


class MemoryService:
    def __init__(self, *, client: Any, embedder: Any) -> None:
        self._client = client      # PostgresClient
        self._embedder = embedder  # EmbeddingClient

    @classmethod
    def from_config(cls, config: Any) -> "MemoryService":
        from agent_memory.backend.postgres import PostgresClient
        from agent_memory.embedding import EmbeddingClient

        return cls(
            client=PostgresClient.from_config(config),
            embedder=EmbeddingClient(config.embedding),
        )

    # --- events ------------------------------------------------------------

    def insert_events(self, rows: Sequence[dict]) -> int:
        return self._client.insert_events(rows)

    def query_events(
        self, filt: EventFilter, *, since: Optional[datetime] = None, limit: int = 100
    ) -> list[dict]:
        return self._client.query_events(filt, since=since, limit=limit)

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
        embedding = self._embedder.embed_one(content)
        return self._client.upsert_memory(
            actor_id=actor_id,
            type=type,
            content=content,
            embedding=embedding,
            project_id=project_id,
            metadata=metadata,
            strength=strength,
            pinned=pinned,
            source=source,
        )

    def update_memory(
        self,
        *,
        memory_id: str,
        content: Optional[str] = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        # Re-embed only when content changes (a stale embedding breaks retrieval).
        embedding = self._embedder.embed_one(content) if content is not None else None
        self._client.update_memory(
            memory_id=memory_id, content=content, embedding=embedding, metadata=metadata
        )

    def delete_memory(self, *, memory_id: str) -> None:
        self._client.delete_memory(memory_id=memory_id)

    def list_memories(
        self,
        *,
        actor_id: str,
        type: str,
        project_id: Optional[str] = None,
        limit: int = 20,
    ) -> list[MemoryRecord]:
        return self._client.list_memories(
            actor_id=actor_id, type=type, project_id=project_id, limit=limit
        )

    def search_memories(
        self,
        *,
        actor_id: str,
        query: str,
        type: str = "semantic",
        project_id: Optional[str] = None,
        top_k: int = 3,
    ) -> list[MemoryRecord]:
        query_embedding = self._embedder.embed_one(query)
        return self._client.search_memories(
            actor_id=actor_id,
            query_embedding=query_embedding,
            type=type,
            project_id=project_id,
            top_k=top_k,
        )

    # --- health ------------------------------------------------------------

    def ping(self) -> bool:
        with self._client.conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return True

    def close(self) -> None:
        self._client.close()
