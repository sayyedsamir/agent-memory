"""Stop hook spawns a detached distill pass after spooling."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from agent_memory.hooks import stop
from tests.conftest import load_hook_fixture


def test_stop_spawns_detached_distill(write_config: Path, monkeypatch):
    calls = {}

    def fake_popen(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(stop.subprocess, "Popen", fake_popen)

    fixture = load_hook_fixture("claude_code", "stop")
    rc = stop.run(stdin=io.StringIO(json.dumps(fixture)), stderr=io.StringIO())

    assert rc == 0
    cmd = calls["cmd"]
    assert "distill" in cmd
    assert any(a.startswith("--session=") for a in cmd)
    # detached + silenced
    assert calls["kwargs"]["start_new_session"] is True
    assert calls["kwargs"]["stdout"] == stop.subprocess.DEVNULL


def test_stop_spawn_failure_does_not_break_hook(write_config: Path, monkeypatch):
    def boom(cmd, **kwargs):
        raise OSError("fork failed")

    monkeypatch.setattr(stop.subprocess, "Popen", boom)

    fixture = load_hook_fixture("claude_code", "stop")
    rc = stop.run(stdin=io.StringIO(json.dumps(fixture)), stderr=io.StringIO())

    assert rc == 0  # spawn failure is swallowed; the stop event is already spooled
