"""boto3 wrapper for AWS Bedrock AgentCore Memory data plane.

Slice 02: CreateEvent path supports all five event types.
Slice 05: ListMemoryRecords for profile injection.
Slice 06: RetrieveMemoryRecords for topical injection.
Slice 08: BatchCreateMemoryRecords for the audit stream. The CreateEvent path
no longer owns synthesis — that lives in `agent_memory.extraction`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import boto3

from agent_memory.config import Config
from agent_memory.events import CanonicalEvent


# AgentCore ListMemoryRecords caps maxResults at 100; RetrieveMemoryRecords
# caps topK similarly. Clamp at the client boundary so callers can't exceed it.
MAX_LIST_RESULTS = 100
MAX_RETRIEVE_TOP_K = 100


def json_safe(value: Any) -> Any:
    """Recursively convert boto3 response values to JSON-serializable types.

    AgentCore metadata uses typed unions (`stringValue`, `dateTimeValue`, …)
    where `dateTimeValue` is a live `datetime` — fine for Python callers,
    fatal for Starlette's JSONResponse without a custom encoder.
    """
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


@dataclass(frozen=True)
class MemoryRecord:
    record_id: str
    text: str
    namespaces: list[str]
    metadata: dict[str, Any]
    score: float | None
    created_at: Any | None = None  # datetime when boto3 returns it

    @classmethod
    def from_api(cls, summary: dict[str, Any]) -> "MemoryRecord":
        content = summary.get("content") or {}
        return cls(
            record_id=summary.get("memoryRecordId", "") or "",
            text=content.get("text") or "",
            namespaces=list(summary.get("namespaces") or []),
            metadata=json_safe(dict(summary.get("metadata") or {})),
            score=summary.get("score"),
            created_at=summary.get("createdAt"),
        )


class AgentCoreClient:
    def __init__(self, config: Config, *, boto_client: Any | None = None) -> None:
        self._config = config
        self._client = boto_client or boto3.client(
            "bedrock-agentcore", region_name=config.aws_region
        )

    # --- write paths ------------------------------------------------------

    def create_event(
        self,
        event: CanonicalEvent,
        payload: list[dict[str, Any]],
        *,
        client_token: str | None = None,
    ) -> dict[str, Any]:
        """Write the event to the extraction stream. `payload` is the
        already-synthesised conversational-turn list from
        `agent_memory.extraction.synthesize_extraction_payload`.

        `client_token` is passed through as AgentCore's idempotency key —
        the drainer uses the canonical event_id so retries after a partial
        failure don't double-write.
        """
        kwargs: dict[str, Any] = dict(
            memoryId=self._config.memory_id,
            actorId=event.actor_id,
            sessionId=str(event.session_id),
            eventTimestamp=event.timestamp,
            payload=payload,
        )
        if client_token:
            kwargs["clientToken"] = client_token
        return self._client.create_event(**kwargs)

    def batch_create_memory_records(
        self,
        records: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Write audit records directly to their namespace. Bypasses strategies."""
        return self._client.batch_create_memory_records(
            memoryId=self._config.memory_id,
            records=records,
        )

    # --- read paths -------------------------------------------------------

    def list_memory_records(
        self,
        *,
        namespace: str | None = None,
        namespace_path: str | None = None,
        max_results: int = 20,
    ) -> list[MemoryRecord]:
        """List memory records.

        Pass exactly one of:
          - `namespace=` — exact match. Verified during slice-14 e2e to require
            matching a configured strategy's namespace template (not arbitrary
            storage paths). Use this for strategy-shaped queries (profile,
            topical).
          - `namespace_path=` — prefix match. Use this for arbitrary literal
            paths like `/audit/{actor}/{project}/{session}/`.
        """
        if (namespace is None) == (namespace_path is None):
            raise ValueError(
                "list_memory_records requires exactly one of "
                "`namespace=` (exact) or `namespace_path=` (prefix)"
            )
        capped = min(max(1, max_results), MAX_LIST_RESULTS)
        kwargs: dict[str, Any] = {
            "memoryId": self._config.memory_id,
            "maxResults": capped,
        }
        if namespace is not None:
            kwargs["namespace"] = namespace
        else:
            kwargs["namespacePath"] = namespace_path
        response = self._client.list_memory_records(**kwargs)
        return [
            MemoryRecord.from_api(s)
            for s in response.get("memoryRecordSummaries") or []
        ]

    def retrieve_memory_records(
        self,
        *,
        namespace: str,
        query: str,
        top_k: int = 3,
    ) -> list[MemoryRecord]:
        """Semantic-search the namespace for the top `top_k` matches to `query`."""
        capped = min(max(1, top_k), MAX_RETRIEVE_TOP_K)
        response = self._client.retrieve_memory_records(
            memoryId=self._config.memory_id,
            namespace=namespace,
            searchCriteria={
                "searchQuery": query,
                "topK": capped,
            },
        )
        return [
            MemoryRecord.from_api(s)
            for s in response.get("memoryRecordSummaries") or []
        ]

    # --- MCP tool write paths (slice 10) ---------------------------------

    def pin_memory(
        self,
        *,
        namespace: str,
        content: str,
        metadata: dict[str, Any] | None = None,
        request_identifier: str | None = None,
        timestamp: Any | None = None,
    ) -> str:
        """Direct-write a long-term record. Returns the new memoryRecordId."""
        from datetime import datetime, timezone
        from uuid import uuid4

        from agent_memory.extraction import _to_attribute_values

        rid = request_identifier or str(uuid4())
        ts = timestamp or datetime.now(timezone.utc)
        record = {
            "requestIdentifier": rid,
            "namespaces": [namespace],
            "content": {"text": content},
            "metadata": _to_attribute_values(metadata or {}),
            "timestamp": ts,
        }
        response = self._client.batch_create_memory_records(
            memoryId=self._config.memory_id,
            records=[record],
        )
        failed = response.get("failedRecords") or []
        if failed:
            raise RuntimeError(f"pin_memory failed: {failed[0].get('errorMessage') or failed[0]}")
        success = (response.get("successfulRecords") or [None])[0]
        if not success:
            raise RuntimeError("pin_memory: no successful record returned")
        return success.get("memoryRecordId") or ""

    def update_memory(
        self,
        *,
        memory_id: str,
        content: str | None = None,
        metadata: dict[str, Any] | None = None,
        timestamp: Any | None = None,
    ) -> None:
        """Modify an existing memory record's content and/or metadata."""
        from datetime import datetime, timezone

        from agent_memory.extraction import _to_attribute_values

        ts = timestamp or datetime.now(timezone.utc)
        record: dict[str, Any] = {"memoryRecordId": memory_id, "timestamp": ts}
        if content is not None:
            record["content"] = {"text": content}
        if metadata is not None:
            record["metadata"] = _to_attribute_values(metadata)

        response = self._client.batch_update_memory_records(
            memoryId=self._config.memory_id,
            records=[record],
        )
        failed = response.get("failedRecords") or []
        if failed:
            raise RuntimeError(
                f"update_memory failed: {failed[0].get('errorMessage') or failed[0]}"
            )

    def delete_memory(self, *, memory_id: str) -> None:
        """Delete a memory record."""
        self._client.delete_memory_record(
            memoryId=self._config.memory_id,
            memoryRecordId=memory_id,
        )
