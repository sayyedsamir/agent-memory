"""Configuration loader.

Slice 01: hardcoded values from a single TOML file.
Slice 03: `actor_id` / `project_id` optional; identity resolver derives. Adds
`trusted_impersonators` allowlist gating `AGENT_MEMORY_ACTOR_ID_OVERRIDE`.
Slice 05: `[strategies]` section pins AgentCore strategy IDs by role
(preferences/semantic/summary). Slice 07 will replace this with discovery.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


DEFAULT_CONFIG_PATH = Path.home() / ".config" / "agent-memory" / "config.toml"


@dataclass(frozen=True)
class StrategiesConfig:
    preferences: Optional[str] = None  # USER_PREFERENCE strategy ID
    semantic: Optional[str] = None     # SEMANTIC strategy ID (slice 06)
    summary: Optional[str] = None      # SUMMARY strategy ID


@dataclass(frozen=True)
class Config:
    memory_arn: str
    aws_region: str
    actor_id: Optional[str] = None
    project_id: Optional[str] = None
    trusted_impersonators: list[str] = field(default_factory=list)
    strategies: StrategiesConfig = field(default_factory=StrategiesConfig)

    @property
    def memory_id(self) -> str:
        # AgentCore SDK accepts either the ARN or the bare memory ID.
        return self.memory_arn.rsplit("/", 1)[-1]


def load_config(path: Path | None = None) -> Config:
    cfg_path = path or _config_path_from_env() or DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        raise FileNotFoundError(
            f"agent-memory config not found at {cfg_path}. "
            "Create it with at least: memory_arn, aws_region."
        )
    with cfg_path.open("rb") as fh:
        data = tomllib.load(fh)

    missing = [k for k in ("memory_arn", "aws_region") if k not in data]
    if missing:
        raise ValueError(
            f"agent-memory config at {cfg_path} is missing required keys: {', '.join(missing)}"
        )

    trusted = data.get("trusted_impersonators", [])
    if not isinstance(trusted, list) or not all(isinstance(x, str) for x in trusted):
        raise ValueError(
            f"agent-memory config at {cfg_path}: "
            "`trusted_impersonators` must be a list of strings."
        )

    strategies_raw = data.get("strategies", {})
    if not isinstance(strategies_raw, dict):
        raise ValueError(
            f"agent-memory config at {cfg_path}: `[strategies]` must be a table."
        )
    strategies = StrategiesConfig(
        preferences=strategies_raw.get("preferences"),
        semantic=strategies_raw.get("semantic"),
        summary=strategies_raw.get("summary"),
    )

    return Config(
        memory_arn=data["memory_arn"],
        aws_region=data["aws_region"],
        actor_id=data.get("actor_id"),
        project_id=data.get("project_id"),
        trusted_impersonators=list(trusted),
        strategies=strategies,
    )


def _config_path_from_env() -> Path | None:
    override = os.environ.get("AGENT_MEMORY_CONFIG")
    return Path(override) if override else None
