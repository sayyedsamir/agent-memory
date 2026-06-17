"""The five MCP tools, factored as plain methods on a Toolset class.

Keeping the tool implementations off the MCP transport surface means tests can
exercise them without an MCP client/server pair.

`AgentMemoryToolset` caches config, identity, the Postgres client, and the
embedding client for the server lifetime.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass
from typing import Any

from agent_memory.backend.types import MemoryRecord
from agent_memory.config import Config
from agent_memory.identity import resolve_identity
from agent_memory.redaction import DEFAULT_SCRUBBERS
from agent_memory.redaction.scrubbers import apply_scrubbers


log = logging.getLogger(__name__)


DEFAULT_SEARCH_TOP_K = 5


@dataclass(frozen=True)
class PinResult:
    memory_id: str
    namespace: str


class AgentMemoryToolset:
    """Server-side state shared across the five tool handlers."""

    def __init__(
        self,
        *,
        config: Config,
        client: Any | None = None,
        actor_id: str | None = None,
        project_id: str | None = None,
    ) -> None:
        if actor_id is None or project_id is None:
            resolved_actor, resolved_project, _ = resolve_identity(config)
            actor_id = actor_id or resolved_actor
            project_id = project_id or resolved_project
        self._config = config
        if client is None:
            from agent_memory.backend.service_client import MemoryServiceClient

            client = MemoryServiceClient.from_config(config)
        self._client = client
        self._actor_id = actor_id
        self._project_id = project_id

    # --- read tools ------------------------------------------------------

    def search_memory(
        self,
        *,
        query: str,
        top_k: int = DEFAULT_SEARCH_TOP_K,
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Semantic-search the actor's (+project) memories."""
        if not query or not query.strip():
            return []
        records = self._client.search_memories(
            actor_id=self._actor_id,
            query=query,
            type="semantic",
            project_id=self._project_id,
            top_k=top_k,
        )
        # Defense-in-depth: a secret that escaped pre-write redaction must not
        # be re-leaked at search time.
        return [_record_to_result(_apply_inline_redaction(r)) for r in records]

    def profile_summary(self) -> list[dict[str, Any]]:
        """The actor's preference memories as a structured list (no XML)."""
        records = self._client.list_memories(
            actor_id=self._actor_id, type="preference", limit=20
        )
        return [_record_to_result(_apply_inline_redaction(r)) for r in records]

    # --- write tools -----------------------------------------------------

    def pin_memory(
        self,
        *,
        content: str,
        tags: list[str] | None = None,
        scope: str = "actor",
    ) -> PinResult:
        """Pin a curated long-term memory. Stored as a `semantic`, `pinned`
        memory so it surfaces via `search_memory`; `scope` controls whether it's
        project-scoped or actor-global."""
        if not content or not content.strip():
            raise ValueError("pin_memory: content must be non-empty")
        if scope not in ("actor", "project"):
            raise ValueError(
                f"pin_memory: scope must be 'actor' or 'project', got {scope!r}"
            )

        scrubbed, _ = apply_scrubbers(content, DEFAULT_SCRUBBERS)
        project_id = self._project_id if scope == "project" else None
        metadata: dict[str, Any] = {"scope": scope, "actor_id": self._actor_id}
        if project_id:
            metadata["project_id"] = project_id
        if tags:
            metadata["tags"] = list(tags)

        memory_id = self._client.upsert_memory(
            actor_id=self._actor_id,
            type="semantic",
            content=scrubbed,
            project_id=project_id,
            metadata=metadata,
            pinned=True,
        )
        namespace = f"/memories/semantic/{project_id or 'global'}/"
        return PinResult(memory_id=memory_id, namespace=namespace)

    def update_memory(
        self,
        *,
        memory_id: str,
        content: str | None = None,
        tags: list[str] | None = None,
    ) -> None:
        if not memory_id:
            raise ValueError("update_memory: memory_id is required")
        if content is None and tags is None:
            raise ValueError(
                "update_memory: at least one of content or tags must be set"
            )
        scrubbed_content = None
        if content is not None:
            scrubbed_content, _ = apply_scrubbers(content, DEFAULT_SCRUBBERS)

        metadata = {"tags": list(tags)} if tags is not None else None
        # The service re-embeds when content changes.
        self._client.update_memory(
            memory_id=memory_id,
            content=scrubbed_content,
            metadata=metadata,
        )

    def delete_memory(self, *, memory_id: str) -> None:
        if not memory_id:
            raise ValueError("delete_memory: memory_id is required")
        self._client.delete_memory(memory_id=memory_id)


def _record_to_result(record: MemoryRecord) -> dict[str, Any]:
    return {
        "memory_id": record.record_id,
        "text": record.text,
        "score": record.score,
        "namespaces": record.namespaces,
        "metadata": record.metadata,
    }


def _apply_inline_redaction(record: MemoryRecord) -> MemoryRecord:
    if not record.text:
        return record
    scrubbed, _counts = apply_scrubbers(record.text, DEFAULT_SCRUBBERS)
    if scrubbed == record.text:
        return record
    return dataclasses.replace(record, text=scrubbed)


def dispatch_tool(toolset: AgentMemoryToolset, name: str, args: dict[str, Any]) -> Any:
    """Map a tool name + arguments onto a toolset method, returning a JSON-able
    result. Shared by both transports — the stdio MCP server (`mcp_server.py`)
    and the CLI tool subcommands (`cli.py`) — so the two never drift. Lives here,
    off the MCP transport surface, and pulls in no `mcp`-package imports.
    """
    if name == "search_memory":
        return toolset.search_memory(
            query=args.get("query", ""),
            top_k=int(args.get("top_k", 5)),
            filters=args.get("filters"),
        )
    if name == "pin_memory":
        result = toolset.pin_memory(
            content=args.get("content", ""),
            tags=args.get("tags"),
            scope=args.get("scope", "actor"),
        )
        return {"memory_id": result.memory_id, "namespace": result.namespace}
    if name == "update_memory":
        toolset.update_memory(
            memory_id=args.get("memory_id", ""),
            content=args.get("content"),
            tags=args.get("tags"),
        )
        return {"updated": True}
    if name == "delete_memory":
        toolset.delete_memory(memory_id=args.get("memory_id", ""))
        return {"deleted": True}
    if name == "profile_summary":
        return toolset.profile_summary()
    raise ValueError(f"unknown tool: {name}")
