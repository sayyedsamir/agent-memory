"""Embedding client — talks to the LiteLLM OpenAI-compatible gateway.

AgentCore embedded extraction payloads for us; on Postgres we embed ourselves.
This wraps the OpenAI SDK pointed at the gateway (`base_url`) and exposes a
batched `embed()` plus an `embed_one()` convenience. Used at write time (the
drainer embeds distilled memories) and read time (topical injection embeds the
prompt).

Failure policy is the caller's: the drainer lets exceptions propagate so the
spool's backoff/dead-letter machinery handles them; the read path catches and
fails soft (no injection rather than a broken prompt).
"""

from __future__ import annotations

import logging
from typing import Any, Sequence

from agent_memory.config import EmbeddingConfig


log = logging.getLogger(__name__)


# The gateway authenticates by proxy/route; when no key is configured we still
# must hand the OpenAI SDK a non-empty string or it refuses to construct.
_PLACEHOLDER_KEY = "sk-no-key-configured"


class EmbeddingError(RuntimeError):
    """Raised when embedding fails or returns an unexpected shape."""


class EmbeddingClient:
    def __init__(self, config: EmbeddingConfig, *, client: Any | None = None) -> None:
        self._config = config
        self._client = client  # injectable for tests; lazily built otherwise

    def _ensure_client(self) -> Any:
        if self._client is None:
            from openai import OpenAI

            kwargs: dict[str, Any] = {
                "api_key": self._config.api_key or _PLACEHOLDER_KEY,
                "timeout": self._config.timeout_seconds,
                "max_retries": 2,
            }
            base_url = self._config.resolved_base_url
            if base_url:
                kwargs["base_url"] = base_url
            self._client = OpenAI(**kwargs)
        return self._client

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed a batch of texts in one gateway call. Order is preserved.

        Empty input returns ``[]`` without a network call. Each returned vector
        is validated to match the configured dimensionality so a misconfigured
        model id surfaces loudly instead of silently corrupting the index.
        """
        items = list(texts)
        if not items:
            return []

        client = self._ensure_client()
        try:
            response = client.embeddings.create(model=self._config.model, input=items)
        except Exception as exc:  # surface as a typed error for callers
            raise EmbeddingError(f"embedding request failed: {exc}") from exc

        # The OpenAI response returns data with an `index` field; sort to be
        # robust to any out-of-order delivery.
        data = sorted(response.data, key=lambda d: d.index)
        if len(data) != len(items):
            raise EmbeddingError(
                f"embedding count mismatch: sent {len(items)}, got {len(data)}"
            )

        vectors = [list(d.embedding) for d in data]
        for v in vectors:
            if len(v) != self._config.dims:
                raise EmbeddingError(
                    f"embedding dim mismatch: model {self._config.model!r} returned "
                    f"{len(v)} dims, expected {self._config.dims}"
                )
        return vectors

    def embed_one(self, text: str) -> list[float]:
        return self.embed([text])[0]
