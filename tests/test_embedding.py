"""EmbeddingClient tests against a fake OpenAI-compatible client."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_memory.config import EmbeddingConfig
from agent_memory.embedding import EmbeddingClient, EmbeddingError


class FakeEmbeddings:
    def __init__(self, dims: int, *, shuffle: bool = False, fail: bool = False):
        self.dims = dims
        self.shuffle = shuffle
        self.fail = fail
        self.calls: list[dict] = []

    def create(self, *, model, input):
        self.calls.append({"model": model, "input": list(input)})
        if self.fail:
            raise RuntimeError("gateway 500")
        data = [
            SimpleNamespace(index=i, embedding=[float(i)] * self.dims)
            for i in range(len(input))
        ]
        if self.shuffle:
            data = list(reversed(data))  # client must re-sort by index
        return SimpleNamespace(data=data)


class FakeClient:
    def __init__(self, embeddings: FakeEmbeddings):
        self.embeddings = embeddings


def _cfg(dims: int = 4) -> EmbeddingConfig:
    return EmbeddingConfig(model="oia-text-embedding-3-small", dims=dims)


def test_embed_batch_preserves_order():
    fake = FakeEmbeddings(dims=4, shuffle=True)
    client = EmbeddingClient(_cfg(4), client=FakeClient(fake))

    vectors = client.embed(["a", "b", "c"])

    assert vectors == [[0.0] * 4, [1.0] * 4, [2.0] * 4]
    assert fake.calls[0]["model"] == "oia-text-embedding-3-small"
    assert fake.calls[0]["input"] == ["a", "b", "c"]


def test_embed_empty_skips_network():
    fake = FakeEmbeddings(dims=4)
    client = EmbeddingClient(_cfg(4), client=FakeClient(fake))
    assert client.embed([]) == []
    assert fake.calls == []


def test_embed_one():
    client = EmbeddingClient(_cfg(4), client=FakeClient(FakeEmbeddings(dims=4)))
    assert client.embed_one("hello") == [0.0] * 4


def test_dim_mismatch_raises():
    # Model returns 8-dim vectors but config expects 4.
    client = EmbeddingClient(_cfg(4), client=FakeClient(FakeEmbeddings(dims=8)))
    with pytest.raises(EmbeddingError, match="dim mismatch"):
        client.embed(["x"])


def test_request_failure_wrapped():
    client = EmbeddingClient(_cfg(4), client=FakeClient(FakeEmbeddings(dims=4, fail=True)))
    with pytest.raises(EmbeddingError, match="request failed"):
        client.embed(["x"])
