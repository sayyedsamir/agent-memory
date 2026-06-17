"""Reasoning / distillation tests (mocked subprocess + gateway)."""

from __future__ import annotations

from types import SimpleNamespace

from agent_memory.config import Config, ReasoningConfig
from agent_memory.reasoning import (
    Candidate,
    build_provider_attempts,
    distill,
    parse_candidates,
)


def _config(**reasoning_over) -> Config:
    return Config(database_url="postgresql://x/db", reasoning=ReasoningConfig(**reasoning_over))


# --- parse_candidates ------------------------------------------------------


def test_parse_plain_array():
    text = '[{"type": "semantic", "content": "uses JWT", "project_scoped": true}]'
    cands = parse_candidates(text)
    assert cands == [Candidate(type="semantic", content="uses JWT", project_scoped=True, tags=[])]


def test_parse_tolerates_fences_and_prose():
    text = 'Here you go:\n```json\n[{"type":"preference","content":"prefers pytest"}]\n```\nDone.'
    cands = parse_candidates(text)
    assert len(cands) == 1
    assert cands[0].type == "preference"
    assert cands[0].project_scoped is False


def test_parse_drops_invalid_elements():
    text = '[{"type":"bogus","content":"x"}, {"type":"semantic","content":""}, {"type":"summary","content":"did things"}]'
    cands = parse_candidates(text)
    assert [c.type for c in cands] == ["summary"]


def test_parse_empty_array():
    assert parse_candidates("[]") == []


def test_parse_no_array():
    assert parse_candidates("sorry, nothing here") == []


def test_parse_respects_cap():
    items = ",".join('{"type":"semantic","content":"c%d"}' % i for i in range(10))
    cands = parse_candidates(f"[{items}]", cap=3)
    assert len(cands) == 3


# --- provider chain --------------------------------------------------------


def test_attempts_put_harness_provider_first():
    cfg = ReasoningConfig(provider_chain=("claude", "cursor-agent", "gateway"))
    attempts = build_provider_attempts("cursor", cfg)
    assert attempts[0][0] == "cursor-agent"
    # the rest follow, deduped
    assert [p for p, _ in attempts] == ["cursor-agent", "claude", "gateway"]


def test_attempts_skip_providers_without_model():
    cfg = ReasoningConfig(provider_chain=("claude", "gateway"), models={"claude": "haiku"})
    attempts = build_provider_attempts("claude_code", cfg)
    assert attempts == [("claude", "haiku")]


# --- distill: provider routing + fallback ----------------------------------


def _fake_proc(stdout="[]", returncode=0, stderr=""):
    return SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)


def test_distill_uses_claude_cli_for_claude_code():
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return _fake_proc('[{"type":"semantic","content":"uses redis"}]')

    cands = distill(
        transcript="USER: we use redis", existing=[], harness="claude_code",
        config=_config(), runner=runner,
    )
    assert [c.content for c in cands] == ["uses redis"]
    assert calls[0][0] == "claude"
    assert "--append-system-prompt" in calls[0]


def test_distill_falls_through_to_next_provider_on_cli_failure():
    def runner(cmd, **kwargs):
        if cmd[0] == "cursor-agent":
            return _fake_proc(returncode=1, stderr="not logged in")
        return _fake_proc('[{"type":"summary","content":"did x"}]')

    cands = distill(
        transcript="USER: hi", existing=[], harness="cursor",
        config=_config(), runner=runner,
    )
    # cursor-agent failed -> claude (next in chain) succeeded
    assert [c.type for c in cands] == ["summary"]


def test_distill_uses_gateway_fallback():
    seen = {}

    def gateway_chat(model, system, user):
        seen["model"] = model
        return '[{"type":"preference","content":"prefers tabs"}]'

    def runner(cmd, **kwargs):
        return _fake_proc(returncode=1)  # all CLIs fail

    cfg = _config(provider_chain=("claude", "gateway"))
    cands = distill(
        transcript="USER: tabs please", existing=[], harness="claude_code",
        config=cfg, runner=runner, gateway_chat=gateway_chat,
    )
    assert [c.content for c in cands] == ["prefers tabs"]
    assert seen["model"] == cfg.reasoning.model_for("gateway")


def test_distill_empty_transcript_returns_empty():
    assert distill(transcript="  ", existing=[], harness="claude_code", config=_config()) == []


def test_distill_all_providers_fail_returns_empty():
    def runner(cmd, **kwargs):
        return _fake_proc(returncode=1)

    def gateway_chat(model, system, user):
        raise RuntimeError("gateway down")

    cands = distill(
        transcript="USER: hi", existing=[], harness=None,
        config=_config(provider_chain=("gateway",)), runner=runner, gateway_chat=gateway_chat,
    )
    assert cands == []
