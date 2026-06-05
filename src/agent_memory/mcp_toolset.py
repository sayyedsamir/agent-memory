"""The five MCP tools, factored as plain methods on a Toolset class.

Keeping the tool implementations off the MCP transport surface means tests
can exercise them without setting up an MCP client/server pair, and the
slice 13 admin CLI can reuse the same code paths if needed.

`AgentMemoryToolset` is constructed once per server lifetime — it caches the
config, identity, and discovered strategy map at startup.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from agent_memory.backend.agentcore import AgentCoreClient, MemoryRecord
from agent_memory.backend.strategies import StrategyMap, discover_strategies
from agent_memory.config import Config
from agent_memory.identity import resolve_identity
from agent_memory.injection import profile, topical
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
        client: AgentCoreClient,
        strategies: StrategyMap | None = None,
        actor_id: str | None = None,
        project_id: str | None = None,
    ) -> None:
        if actor_id is None or project_id is None:
            resolved_actor, resolved_project, _ = resolve_identity(config)
            actor_id = actor_id or resolved_actor
            project_id = project_id or resolved_project
        self._config = config
        self._client = client
        self._strategies = strategies or discover_strategies(config)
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
        """Semantic-search the actor + project's SEMANTIC namespace."""
        if not query or not query.strip():
            return []
        if not self._strategies.semantic:
            log.warning(
                "agent-memory search_memory: no semantic strategy configured; "
                "returning empty result."
            )
            return []
        # AgentCore strategy namespaces only expand actorId/strategyId/sessionId;
        # project lives in audit metadata, not at the strategy level (see
        # injection._semantic_namespace docstring).
        namespace = (
            f"/strategies/{self._strategies.semantic}/actors/{self._actor_id}/"
        )
        records = self._client.retrieve_memory_records(
            namespace=namespace, query=query, top_k=top_k,
        )
        # Defense-in-depth: any secret that escaped pre-write redaction must
        # not be re-leaked at search time.
        return [_record_to_result(_apply_inline_redaction(r)) for r in records]

    def profile_summary(self) -> list[dict[str, Any]]:
        """Same content as the SessionStart `<remembered source="profile">`
        block, but as a structured list (no XML tags) for MCP callers."""
        if not self._strategies.preferences:
            return []
        result = profile(
            actor_id=self._actor_id,
            strategies=self._strategies,
            client=self._client,
        )
        if not result.block:
            return []
        # `profile()` already truncates and formats, but for MCP callers it's
        # cleaner to expose individual records. Re-fetch the underlying
        # records so the caller can iterate.
        records = self._fetch_profile_records()
        result_ids = set(result.ids)
        return [
            _record_to_result(_apply_inline_redaction(r))
            for r in records
            if r.record_id in result_ids
        ]

    def _fetch_profile_records(self) -> list[MemoryRecord]:
        ns = (
            f"/strategies/{self._strategies.preferences}/actors/"
            f"{self._actor_id}/"
        )
        try:
            return self._client.list_memory_records(namespace=ns, max_results=20)
        except Exception as exc:  # fail-soft
            log.warning(
                "agent-memory profile_summary: retrieval failed (%s); "
                "returning empty result.", exc,
            )
            return []

    # --- write tools -----------------------------------------------------

    def pin_memory(
        self,
        *,
        content: str,
        tags: list[str] | None = None,
        scope: str = "actor",
    ) -> PinResult:
        """Direct-write a long-term record into the pinned-memory namespace.

        Pre-write redaction applies to `content`. The pin namespace doesn't
        feed any AgentCore strategy, so pinned memories are stored verbatim
        and surface only via `search_memory` / explicit lookups.
        """
        if not content or not content.strip():
            raise ValueError("pin_memory: content must be non-empty")
        if scope not in ("actor", "project"):
            raise ValueError(
                f"pin_memory: scope must be 'actor' or 'project', got {scope!r}"
            )

        scrubbed, _ = apply_scrubbers(content, DEFAULT_SCRUBBERS)
        namespace = self._pin_namespace(scope)
        metadata: dict[str, Any] = {
            "scope": scope,
            "actor_id": self._actor_id,
            "project_id": self._project_id,
        }
        if tags:
            metadata["tags"] = list(tags)

        memory_id = self._client.pin_memory(
            namespace=namespace,
            content=scrubbed,
            metadata=metadata,
        )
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
        self._client.update_memory(
            memory_id=memory_id,
            content=scrubbed_content,
            metadata=metadata,
        )

    def delete_memory(self, *, memory_id: str) -> None:
        if not memory_id:
            raise ValueError("delete_memory: memory_id is required")
        self._client.delete_memory(memory_id=memory_id)

    # --- helpers ---------------------------------------------------------

    def _pin_namespace(self, scope: str) -> str:
        if scope == "project":
            return f"/pins/actor/{self._actor_id}/project/{self._project_id}/"
        return f"/pins/actor/{self._actor_id}/"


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
    import dataclasses

    return dataclasses.replace(record, text=scrubbed)
