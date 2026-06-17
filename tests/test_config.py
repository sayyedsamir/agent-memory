"""Config loader tests for the Postgres backend fields."""

from __future__ import annotations

import pytest

from agent_memory.config import (
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_REASONING_CHAIN,
    Config,
    load_config,
)


def _write(tmp_path, body: str):
    p = tmp_path / "config.toml"
    p.write_text(body)
    return p


def test_loads_database_url_from_toml(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    cfg = load_config(_write(tmp_path, 'database_url = "postgresql://x/db"\n'))
    assert cfg.database_url == "postgresql://x/db"


def test_database_url_env_overrides_toml(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://env/win")
    cfg = load_config(_write(tmp_path, 'database_url = "postgresql://toml/lose"\n'))
    assert cfg.database_url == "postgresql://env/win"


def test_service_url_from_toml_and_env_override(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_MEMORY_SERVICE_URL", raising=False)
    cfg = load_config(_write(tmp_path, 'service_url = "http://toml:7000"\n'))
    assert cfg.service_url == "http://toml:7000"

    monkeypatch.setenv("AGENT_MEMORY_SERVICE_URL", "http://env:7000")
    cfg2 = load_config(_write(tmp_path, 'service_url = "http://toml:7000"\n'))
    assert cfg2.service_url == "http://env:7000"


def test_no_database_url_loads_as_recording_only(tmp_path, monkeypatch):
    # database_url is optional: hooks still record to the spool without a DB.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    cfg = load_config(_write(tmp_path, 'actor_id = "alice"\n'))
    assert cfg.database_url is None
    assert cfg.actor_id == "alice"


def test_embedding_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    cfg = load_config(_write(tmp_path, 'database_url = "postgresql://x/db"\n'))
    assert cfg.embedding.model == DEFAULT_EMBEDDING_MODEL
    assert cfg.embedding.dims == 1536

    cfg2 = load_config(
        _write(
            tmp_path,
            'database_url = "postgresql://x/db"\n'
            "[embedding]\n"
            'model = "custom-embed"\n'
            "dims = 256\n"
            'base_url = "https://gw.example/v1"\n'
            'api_key_env = "MY_KEY"\n',
        )
    )
    assert cfg2.embedding.model == "custom-embed"
    assert cfg2.embedding.dims == 256
    assert cfg2.embedding.resolved_base_url == "https://gw.example/v1"
    monkeypatch.setenv("MY_KEY", "sk-abc")
    assert cfg2.embedding.api_key == "sk-abc"


def test_reasoning_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    cfg = load_config(_write(tmp_path, 'database_url = "postgresql://x/db"\n'))
    assert cfg.reasoning.provider_chain == DEFAULT_REASONING_CHAIN
    assert cfg.reasoning.model_for("claude") == "haiku"

    cfg2 = load_config(
        _write(
            tmp_path,
            'database_url = "postgresql://x/db"\n'
            "[reasoning]\n"
            'provider_chain = ["gateway"]\n'
            "timeout_seconds = 30\n"
            "[reasoning.models]\n"
            'gateway = "claude-opus-4-8"\n',
        )
    )
    assert cfg2.reasoning.provider_chain == ("gateway",)
    assert cfg2.reasoning.model_for("gateway") == "claude-opus-4-8"
    assert cfg2.reasoning.timeout_seconds == 30.0


def test_reasoning_bad_provider_chain_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="provider_chain"):
        load_config(
            _write(
                tmp_path,
                'database_url = "postgresql://x/db"\n'
                "[reasoning]\n"
                "provider_chain = [1, 2]\n",
            )
        )


def test_construct_config_directly_postgres():
    cfg = Config(database_url="postgresql://x/db", actor_id="alice")
    assert cfg.database_url == "postgresql://x/db"
    assert cfg.reasoning.model_for("cursor-agent") == "composer-2.5-fast"
