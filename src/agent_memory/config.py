"""Configuration loader (Postgres backend).

- ``database_url`` — Postgres DSN. ``DATABASE_URL`` env overrides the TOML value
  so the local-dev DSN swaps for the real dev environment with no code change.
  Optional at load time: hooks record to the local SQLite spool without a DB;
  injection fails soft and the drainer/migrate commands error clearly if it's
  missing.
- ``[embedding]`` — gateway base URL + key env + model + dims for the embedder.
- ``[reasoning]`` — provider chain + per-provider model + timeout for distillation.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


DEFAULT_CONFIG_PATH = Path.home() / ".config" / "agent-memory" / "config.toml"

# Embedding defaults — text-embedding-3-small is 1536-dim; the gateway exposes
# it as `oia-text-embedding-3-small`.
DEFAULT_EMBEDDING_MODEL = "oia-text-embedding-3-small"
DEFAULT_EMBEDDING_DIMS = 1536
DEFAULT_EMBEDDING_API_KEY_ENV = "OPENAI_API_KEY"
DEFAULT_EMBEDDING_BASE_URL_ENV = "OPENAI_BASE_URL"

# Reasoning defaults — try the live harness CLI first (its own model, MDLive
# pattern), fall back to the gateway for headless/CI runs.
DEFAULT_REASONING_CHAIN = ("claude", "cursor-agent", "gateway")
DEFAULT_REASONING_MODELS = {
    "claude": "haiku",
    "cursor-agent": "composer-2.5-fast",
    "gateway": "claude-haiku-4-5-20251001",
}
DEFAULT_REASONING_TIMEOUT = 60.0


@dataclass(frozen=True)
class EmbeddingConfig:
    """How to reach the embedding model through the LiteLLM gateway.

    The API key is never stored in config — only the *name* of the env var that
    holds it (``api_key_env``). ``base_url`` falls back to ``OPENAI_BASE_URL``
    when omitted, so a standard OpenAI-compatible env works out of the box.
    """

    model: str = DEFAULT_EMBEDDING_MODEL
    dims: int = DEFAULT_EMBEDDING_DIMS
    base_url: Optional[str] = None
    api_key_env: str = DEFAULT_EMBEDDING_API_KEY_ENV
    timeout_seconds: float = 10.0

    @property
    def resolved_base_url(self) -> Optional[str]:
        return self.base_url or os.environ.get(DEFAULT_EMBEDDING_BASE_URL_ENV)

    @property
    def api_key(self) -> Optional[str]:
        return os.environ.get(self.api_key_env)


@dataclass(frozen=True)
class ReasoningConfig:
    """Distillation provider routing.

    ``provider_chain`` is the order to attempt providers; ``reasoning.py``
    reorders it at runtime so the detected harness's own model is tried first.
    ``models`` maps a provider name to the model id passed to that provider.
    """

    provider_chain: tuple[str, ...] = DEFAULT_REASONING_CHAIN
    models: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_REASONING_MODELS)
    )
    timeout_seconds: float = DEFAULT_REASONING_TIMEOUT

    def model_for(self, provider: str) -> Optional[str]:
        return self.models.get(provider)


@dataclass(frozen=True)
class Config:
    # Client-side: where the memory service lives. Optional — hooks still record
    # to the local spool without it; injection fails soft; drainer/admin error.
    service_url: Optional[str] = None
    service_token: Optional[str] = None
    # Server-side: the memory service reads these. `migrate` uses database_url.
    database_url: Optional[str] = None
    actor_id: Optional[str] = None
    project_id: Optional[str] = None
    trusted_impersonators: list[str] = field(default_factory=list)
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    reasoning: ReasoningConfig = field(default_factory=ReasoningConfig)


def load_config(path: Path | None = None) -> Config:
    cfg_path = path or _config_path_from_env() or DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        raise FileNotFoundError(
            f"agent-memory config not found at {cfg_path}. "
            "Create it with at least: database_url."
        )
    with cfg_path.open("rb") as fh:
        data = tomllib.load(fh)

    # DATABASE_URL env wins over the TOML value (swappable dev env). Server-side.
    database_url = os.environ.get("DATABASE_URL") or data.get("database_url")
    # Client-side: where to reach the memory service. Env wins over TOML.
    service_url = os.environ.get("AGENT_MEMORY_SERVICE_URL") or data.get("service_url")
    service_token = os.environ.get("AGENT_MEMORY_SERVICE_TOKEN") or data.get("service_token")

    trusted = data.get("trusted_impersonators", [])
    if not isinstance(trusted, list) or not all(isinstance(x, str) for x in trusted):
        raise ValueError(
            f"agent-memory config at {cfg_path}: "
            "`trusted_impersonators` must be a list of strings."
        )

    return Config(
        service_url=service_url,
        service_token=service_token,
        database_url=database_url,
        actor_id=data.get("actor_id"),
        project_id=data.get("project_id"),
        trusted_impersonators=list(trusted),
        embedding=_parse_embedding(data.get("embedding", {}), cfg_path),
        reasoning=_parse_reasoning(data.get("reasoning", {}), cfg_path),
    )


def _parse_embedding(raw: object, cfg_path: Path) -> EmbeddingConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"agent-memory config at {cfg_path}: `[embedding]` must be a table.")
    defaults = EmbeddingConfig()
    return EmbeddingConfig(
        model=raw.get("model", defaults.model),
        dims=int(raw.get("dims", defaults.dims)),
        base_url=raw.get("base_url"),
        api_key_env=raw.get("api_key_env", defaults.api_key_env),
        timeout_seconds=float(raw.get("timeout_seconds", defaults.timeout_seconds)),
    )


def _parse_reasoning(raw: object, cfg_path: Path) -> ReasoningConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"agent-memory config at {cfg_path}: `[reasoning]` must be a table.")
    defaults = ReasoningConfig()
    chain_raw = raw.get("provider_chain")
    if chain_raw is None:
        chain = defaults.provider_chain
    else:
        if not isinstance(chain_raw, list) or not all(isinstance(x, str) for x in chain_raw):
            raise ValueError(
                f"agent-memory config at {cfg_path}: "
                "`reasoning.provider_chain` must be a list of strings."
            )
        chain = tuple(chain_raw)
    models = dict(DEFAULT_REASONING_MODELS)
    models_raw = raw.get("models", {})
    if not isinstance(models_raw, dict):
        raise ValueError(
            f"agent-memory config at {cfg_path}: `[reasoning.models]` must be a table."
        )
    models.update({str(k): str(v) for k, v in models_raw.items()})
    return ReasoningConfig(
        provider_chain=chain,
        models=models,
        timeout_seconds=float(raw.get("timeout_seconds", defaults.timeout_seconds)),
    )


def _config_path_from_env() -> Path | None:
    override = os.environ.get("AGENT_MEMORY_CONFIG")
    return Path(override) if override else None
