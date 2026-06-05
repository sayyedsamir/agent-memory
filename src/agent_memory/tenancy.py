"""Project + session derivation.

Project precedence (per ADR-0002 / slice-03 spec):
  1. AGENT_MEMORY_PROJECT_ID env
  2. config.project_id
  3. .agent-memory/config.toml (walking up from cwd) `project_id` key
  4. git remote get-url origin → owner/repo
  5. basename($PWD)

Session: minted as UUIDv7 (draft RFC 9562) and persisted in a per-harness
state file so all five hooks within one harness lifetime read the same id.
The harness's own session id is preserved as `metadata.harness_session_id`
on every event by the hook layer — that wiring is not done here.

UUIDv7 is implemented locally because Python 3.11 does not ship `uuid.uuid7`;
we follow the draft layout: 48 bits ms-precision unix timestamp || 4-bit
version || 12 bits randomness || 2-bit variant || 62 bits randomness.
Monotonic ordering is preserved within a millisecond by stamping the
sub-millisecond counter into the leading random bits when `now_ms` does not
advance.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import subprocess
import threading
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from agent_memory.config import Config


log = logging.getLogger(__name__)


_PROJECT_ENV = "AGENT_MEMORY_PROJECT_ID"
_LOCAL_CONFIG_DIRNAME = ".agent-memory"
_LOCAL_CONFIG_FILENAME = "config.toml"


# ---------------------------------------------------------------------------
# project_id derivation
# ---------------------------------------------------------------------------


def resolve_project_id(config: Config, cwd: Path | None = None) -> str:
    cwd = (cwd or Path.cwd()).resolve()

    env_val = os.environ.get(_PROJECT_ENV)
    if env_val:
        return env_val

    if config.project_id:
        return config.project_id

    local = _project_from_local_config(cwd)
    if local:
        return local

    git = _project_from_git_remote(cwd)
    if git:
        return git

    return cwd.name


def _project_from_local_config(start: Path) -> str | None:
    for directory in [start, *start.parents]:
        candidate = directory / _LOCAL_CONFIG_DIRNAME / _LOCAL_CONFIG_FILENAME
        if not candidate.is_file():
            continue
        try:
            with candidate.open("rb") as fh:
                data = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            log.warning(
                "agent-memory: failed to read %s for project_id: %s",
                candidate,
                exc,
            )
            return None
        pid = data.get("project_id")
        if isinstance(pid, str) and pid:
            return pid
        return None
    return None


def _project_from_git_remote(cwd: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        log.debug("agent-memory: git remote lookup failed: %s", exc)
        return None
    if result.returncode != 0:
        return None
    return _parse_owner_repo(result.stdout.strip())


_SSH_REMOTE = re.compile(r"^(?:ssh://)?git@[^:/]+[:/](?P<path>.+?)(?:\.git)?/?$")
_HTTPS_REMOTE = re.compile(r"^https?://[^/]+/(?P<path>.+?)(?:\.git)?/?$")


def _parse_owner_repo(remote_url: str) -> str | None:
    if not remote_url:
        return None
    for pattern in (_SSH_REMOTE, _HTTPS_REMOTE):
        m = pattern.match(remote_url)
        if not m:
            continue
        path = m.group("path").strip("/")
        # Want exactly the trailing two segments: owner/repo.
        parts = path.split("/")
        if len(parts) >= 2:
            return f"{parts[-2]}/{parts[-1]}"
    return None


# ---------------------------------------------------------------------------
# UUIDv7
# ---------------------------------------------------------------------------


_uuid7_lock = threading.Lock()
_uuid7_last_ms: int = 0
_uuid7_seq: int = 0


def mint_session_id() -> UUID:
    """Mint a UUIDv7 (draft RFC 9562).

    Layout (128 bits big-endian):
      - bits 0..47   : unix_ts_ms (48 bits)
      - bits 48..51  : version (0x7)
      - bits 52..63  : rand_a (12 bits) — used as a sub-ms monotonic counter
                       when `now_ms` has not advanced since the previous mint
      - bits 64..65  : variant (0b10)
      - bits 66..127 : rand_b (62 bits)
    """
    global _uuid7_last_ms, _uuid7_seq

    with _uuid7_lock:
        now_ms = time.time_ns() // 1_000_000
        if now_ms <= _uuid7_last_ms:
            # Same (or backwards) clock tick: bump the counter to keep
            # monotonicity within the same millisecond.
            _uuid7_seq += 1
            if _uuid7_seq >= (1 << 12):
                # Overflow: borrow from the timestamp by advancing it.
                now_ms = _uuid7_last_ms + 1
                _uuid7_seq = 0
            else:
                now_ms = _uuid7_last_ms
        else:
            _uuid7_seq = secrets.randbits(12)
        _uuid7_last_ms = now_ms
        rand_a = _uuid7_seq & 0xFFF
        rand_b = secrets.randbits(62)

    value = (now_ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76  # version
    value |= rand_a << 64
    value |= 0b10 << 62  # variant
    value |= rand_b
    return UUID(int=value)


# ---------------------------------------------------------------------------
# Per-harness session state file
# ---------------------------------------------------------------------------


def _session_state_dir() -> Path:
    return Path.home() / ".local" / "state" / "agent-memory" / "sessions"


def _session_state_path(harness_pid: int) -> Path:
    return _session_state_dir() / f"{harness_pid}.json"


def current_session_id(harness_pid: int | None = None) -> UUID:
    """Return the session_id for the current harness, minting if absent.

    Defaults `harness_pid` to `os.getppid()` — when the harness invokes our
    hook script, our process's *parent* PID is the harness PID. All five
    hook firings within one harness lifetime therefore share the same state
    file and the same session_id.
    """
    pid = harness_pid if harness_pid is not None else os.getppid()
    state_path = _session_state_path(pid)

    if state_path.is_file():
        try:
            with state_path.open("r") as fh:
                payload = json.load(fh)
            return UUID(payload["session_id"])
        except (OSError, ValueError, KeyError) as exc:
            log.warning(
                "agent-memory: session state file %s is unreadable (%s); "
                "minting a fresh session_id.",
                state_path,
                exc,
            )

    new_id = mint_session_id()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "session_id": str(new_id),
        "minted_at": datetime.now(timezone.utc).isoformat(),
    }
    state_path.write_text(json.dumps(payload))
    return new_id


# ---------------------------------------------------------------------------
# Per-session auxiliary state — slice 06: profile-injected memory IDs
# ---------------------------------------------------------------------------


def _read_session_state(pid: int) -> dict:
    state_path = _session_state_path(pid)
    if not state_path.is_file():
        return {}
    try:
        return json.loads(state_path.read_text())
    except (OSError, ValueError):
        return {}


def _write_session_state(pid: int, payload: dict) -> None:
    state_path = _session_state_path(pid)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(payload))


def set_profile_memory_ids(
    memory_ids: list[str], harness_pid: int | None = None
) -> None:
    """Persist the IDs of memories injected at SessionStart so subsequent
    UserPromptSubmit hooks can dedup against them."""
    pid = harness_pid if harness_pid is not None else os.getppid()
    payload = _read_session_state(pid)
    payload["profile_memory_ids"] = list(memory_ids)
    _write_session_state(pid, payload)


def get_profile_memory_ids(harness_pid: int | None = None) -> list[str]:
    """Return the persisted profile memory IDs for this harness, or []."""
    pid = harness_pid if harness_pid is not None else os.getppid()
    payload = _read_session_state(pid)
    ids = payload.get("profile_memory_ids", [])
    if not isinstance(ids, list):
        return []
    return [s for s in ids if isinstance(s, str)]
