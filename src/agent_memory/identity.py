"""Identity resolution from the local git identity + hook integration entry.

On the Postgres backend there is no AWS STS, so `actor_id` is derived from the
developer's git identity: ``git config user.email`` (preferred, stable and
human-readable) falling back to ``git config user.name``. If neither is set we
fall back to ``actor_id="unknown"`` rather than crashing the hook — the hook
write path is the last line of audit defence and an "unknown" actor is itself a
visible signal.

``AGENT_MEMORY_ACTOR_ID_OVERRIDE`` is honoured only when the resolved git
identity appears on ``config.trusted_impersonators`` (exact or prefix match) —
e.g. a CI bot's git email attributing a run to the triggering developer.

PROVENANCE NOTE (supersedes ADR-0004): git identity is freely settable
(``git config user.email "anyone@x"``), so unlike the old STS-derived actor_id
this is **not** independently verifiable. `trusted_impersonators` is a
convenience, not a security boundary. See docs/adr/0005.
"""

from __future__ import annotations

import logging
import os
import subprocess
from typing import Callable, Optional
from uuid import UUID

from agent_memory.config import Config
from agent_memory.tenancy import current_session_id, resolve_project_id


log = logging.getLogger(__name__)


_OVERRIDE_ENV = "AGENT_MEMORY_ACTOR_ID_OVERRIDE"

# Injected by tests; returns the resolved git identity string (or None).
GitIdentityProvider = Callable[[], Optional[str]]


def resolve_git_identity(cwd: str | None = None) -> Optional[str]:
    """Return ``git config user.email`` else ``user.name`` else None.

    Mirrors the 2s-timeout subprocess pattern used for project_id derivation in
    `tenancy._project_from_git_remote`. Fails soft to None on any error.
    """
    for key in ("user.email", "user.name"):
        value = _git_config(key, cwd=cwd)
        if value:
            return value
    return None


def _git_config(key: str, *, cwd: str | None = None) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "config", "--get", key],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        log.debug("agent-memory: git config %s lookup failed: %s", key, exc)
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _principal_matches_allowlist(principal: str, allowlist: list[str]) -> bool:
    """Allowlist semantics: an entry matches if it equals the principal exactly
    OR is a non-empty prefix of it."""
    for entry in allowlist:
        if not entry:
            continue
        if principal == entry or principal.startswith(entry):
            return True
    return False


def _resolve_actor_with_override(
    config: Config, *, git_identity: GitIdentityProvider | str | None = None
) -> tuple[str, Optional[str]]:
    """Internal helper: returns (actor_id, overridden_by_principal_or_None).

    `git_identity` may be a resolved string (tests), a zero-arg callable, or
    None (resolve from git). The second tuple element is the git principal whose
    identity authorised an honoured override (None if no override applied).
    """
    if callable(git_identity):
        principal = git_identity()
    elif isinstance(git_identity, str):
        principal = git_identity
    else:
        principal = resolve_git_identity()

    derived = principal or "unknown"

    override = os.environ.get(_OVERRIDE_ENV)
    if override is None or override == "":
        return derived, None

    if principal and _principal_matches_allowlist(principal, config.trusted_impersonators):
        log.info(
            "agent-memory: honouring %s=%r for trusted git identity %s",
            _OVERRIDE_ENV,
            override,
            principal,
        )
        return override, principal

    log.warning(
        "agent-memory: %s=%r ignored — git identity %r is not on "
        "trusted_impersonators allowlist.",
        _OVERRIDE_ENV,
        override,
        principal,
    )
    return derived, None


def resolve_actor_id(
    config: Config, *, git_identity: GitIdentityProvider | str | None = None
) -> str:
    """Public entry: resolve actor_id.

    Short-circuit: if `config.actor_id` is set, the operator has explicitly
    declared identity — use it directly. Otherwise derive from the git identity,
    applying the impersonation-override allowlist.
    """
    if config.actor_id:
        return config.actor_id
    actor_id, _ = _resolve_actor_with_override(config, git_identity=git_identity)
    return actor_id


def resolve_identity(
    config: Config, session_id_override: UUID | None = None
) -> tuple[str, str, UUID]:
    """Integration entry point wired into hooks via `set_identity_provider`.

    Returns (actor_id, project_id, session_id). Callers that already hold a
    minted session_id can supply it via `session_id_override`; otherwise we
    read/mint via `current_session_id`.
    """
    actor_id = resolve_actor_id(config)
    project_id = resolve_project_id(config)
    session_id = session_id_override or current_session_id()
    return actor_id, project_id, session_id
