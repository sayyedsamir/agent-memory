from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from agent_memory.backend.agentcore import AgentCoreClient
from agent_memory.config import Config


FIXTURES_DIR = Path(__file__).parent / "fixtures"
HOOK_PAYLOADS_DIR = FIXTURES_DIR / "hook_payloads"


@pytest.fixture(autouse=True)
def _reset_hook_seams_between_tests():
    """Each test starts with the slice-02 default seams.

    Tests that exercise `cli._dispatch_hook` cause production wiring to install
    `agent_memory.identity.resolve_identity` and `agent_memory.redaction.redact_event`
    into module globals on `agent_memory.hooks._common`. Without this fixture the
    state would leak into later tests and trigger real STS/git/filesystem calls.
    """
    yield
    from agent_memory.hooks import _common
    _common.reset_seams_to_defaults()


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """Redirect `Path.home()` per-test so session state files (slice 03's
    UUIDv7 cache and slice 06's profile-memory-ids list) land under a tmp dir
    instead of the real `~/.local/state/agent-memory/`.

    Tests that already monkeypatch `Path.home()` themselves (test_tenancy.py)
    will simply override this in their own scope — the second monkeypatch wins
    for the test and unwinds normally."""
    fake_home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    yield fake_home


@pytest.fixture
def sample_config() -> Config:
    return Config(
        memory_arn="arn:aws:bedrock-agentcore:us-west-2:123456789012:memory/abc123",
        actor_id="alice@example.com",
        project_id="acme/repo",
        aws_region="us-west-2",
    )


@pytest.fixture
def fake_boto_client() -> MagicMock:
    client = MagicMock()
    client.create_event.return_value = {"eventId": "evt-stub-001"}
    client.batch_create_memory_records.return_value = {
        "successfulRecords": [{"requestIdentifier": "stub", "memoryRecordId": "rec-stub"}],
        "failedRecords": [],
    }
    return client


@pytest.fixture
def agentcore_client(sample_config: Config, fake_boto_client: MagicMock) -> AgentCoreClient:
    return AgentCoreClient(sample_config, boto_client=fake_boto_client)


@pytest.fixture
def write_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'memory_arn = "arn:aws:bedrock-agentcore:us-west-2:123456789012:memory/abc123"\n'
        'actor_id = "alice@example.com"\n'
        'project_id = "acme/repo"\n'
        'aws_region = "us-west-2"\n'
    )
    monkeypatch.setenv("AGENT_MEMORY_CONFIG", str(cfg))
    return cfg


def load_hook_fixture(harness: str, event: str) -> dict[str, Any]:
    path = HOOK_PAYLOADS_DIR / harness / f"{event}.json"
    return json.loads(path.read_text())


@pytest.fixture
def stub_strategies(monkeypatch: pytest.MonkeyPatch):
    """Stub `discover_strategies` in both hook modules.

    Returns a setter `set_strategies(preferences=..., semantic=..., summary=...)`
    that replaces the in-process StrategyMap. Tests that don't call the setter
    get an empty map (all roles None) — equivalent to "no strategies discovered
    and none pinned in config", which is the slice-02-baseline state.
    """
    from agent_memory.backend.strategies import StrategyMap

    box: dict[str, StrategyMap] = {"map": StrategyMap()}

    def _discover(_config, **_kwargs):
        return box["map"]

    monkeypatch.setattr(
        "agent_memory.hooks.session_start.discover_strategies", _discover
    )
    monkeypatch.setattr(
        "agent_memory.hooks.user_prompt_submit.discover_strategies", _discover
    )

    def set_strategies(**kwargs) -> None:
        box["map"] = StrategyMap(**kwargs)

    return set_strategies
