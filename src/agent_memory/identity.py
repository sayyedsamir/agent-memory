"""Identity resolution from STS + integration entrypoint for hooks.

Per ADR-0004, `actor_id` is derived from the IAM principal making the
`sts:GetCallerIdentity` call. This closes the provenance loop: the audit
log's `actor_id` matches the CloudTrail principal recorded by AWS.

`AGENT_MEMORY_ACTOR_ID_OVERRIDE` is honoured only when the caller principal
appears on `config.trusted_impersonators` — otherwise it is ignored with a
warning. This supports legitimate impersonation (e.g. a CI bot attributing
to the triggering developer) without introducing a general spoofing
primitive.

STS-failure policy: if `sts:GetCallerIdentity` raises, we log a warning and
fall back to ``actor_id="unknown"``. The hook write path keeps running so
local audit doesn't black-hole on transient AWS or credential issues; the
unknown actor is itself a visible audit signal worth keeping in the stream.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Optional
from uuid import UUID

from agent_memory.config import Config
from agent_memory.tenancy import current_session_id, resolve_project_id


log = logging.getLogger(__name__)


_OVERRIDE_ENV = "AGENT_MEMORY_ACTOR_ID_OVERRIDE"


def _build_default_sts_client(region: str) -> Any:
    # boto3 import is deferred so unit tests that inject `sts_client` don't
    # need boto3 at import time.
    import boto3  # type: ignore[import-untyped]

    return boto3.client("sts", region_name=region)


def parse_actor_id_from_arn(arn: str) -> str:
    """Map a principal ARN to an actor_id per ADR-0004.

    - Assumed-role with SSO email in session-name → return the email.
    - Assumed-role with non-empty session-name → return session-name.
    - IAM user → return the username.
    - Anything else (role-only, instance-role, federated, unrecognized) →
      return the ARN tail and log a WARNING that human attribution is missing.
    """
    # arn:aws:sts::ACCT:assumed-role/ROLE_NAME/SESSION_NAME
    m = re.match(r"^arn:aws:sts::\d+:assumed-role/([^/]+)/(.+)$", arn)
    if m:
        session_name = m.group(2)
        if session_name:
            # Both SSO emails and plain session names flow through the same
            # AWS-side field. We don't try to validate "is this an email"
            # because role-session-names are caller-controlled and the audit
            # log just needs the same string CloudTrail records.
            return session_name
        log.warning(
            "agent-memory: assumed-role ARN %r has empty session-name; "
            "falling back to ARN tail. Human attribution may be missing.",
            arn,
        )
        return arn.rsplit("/", 1)[-1]

    # arn:aws:iam::ACCT:user/USERNAME
    m = re.match(r"^arn:aws:iam::\d+:user/(.+)$", arn)
    if m:
        return m.group(1)

    log.warning(
        "agent-memory: principal ARN %r is not an SSO assumed-role or IAM "
        "user; using ARN tail as actor_id. Human attribution may be missing.",
        arn,
    )
    return arn.rsplit("/", 1)[-1] if "/" in arn else arn


def _principal_matches_allowlist(principal_arn: str, allowlist: list[str]) -> bool:
    """Allowlist semantics: an entry matches if it equals the principal ARN
    exactly OR is a non-empty prefix of it. Prefix matching lets operators
    list a role ARN and have all its sessions match."""
    for entry in allowlist:
        if not entry:
            continue
        if principal_arn == entry or principal_arn.startswith(entry):
            return True
    return False


def _resolve_actor_with_override(
    config: Config, *, sts_client: Any | None = None
) -> tuple[str, Optional[str]]:
    """Internal helper: returns (actor_id, overridden_by_principal_arn_or_None).

    The second element is the principal ARN whose call honoured the override
    (None if no override was applied). Hooks can record this in event metadata
    as `actor_id_overridden_by`.
    """
    client = sts_client or _build_default_sts_client(config.aws_region)
    try:
        ident = client.get_caller_identity()
    except Exception as exc:  # pragma: no cover - network/credential failures
        log.warning(
            "agent-memory: sts:GetCallerIdentity failed (%s); "
            "falling back to actor_id='unknown'. Audit attribution will be lost "
            "for this run.",
            exc,
        )
        return "unknown", None

    principal_arn = ident.get("Arn", "")
    derived = parse_actor_id_from_arn(principal_arn) if principal_arn else "unknown"

    override = os.environ.get(_OVERRIDE_ENV)
    if override is None or override == "":
        return derived, None

    if _principal_matches_allowlist(principal_arn, config.trusted_impersonators):
        log.info(
            "agent-memory: honouring %s=%r for trusted principal %s",
            _OVERRIDE_ENV,
            override,
            principal_arn,
        )
        return override, principal_arn

    log.warning(
        "agent-memory: %s=%r ignored — principal %r is not on "
        "trusted_impersonators allowlist.",
        _OVERRIDE_ENV,
        override,
        principal_arn,
    )
    return derived, None


def resolve_actor_id(config: Config, *, sts_client: Any | None = None) -> str:
    """Public entry: resolve actor_id.

    Short-circuit: if `config.actor_id` is set, the operator has explicitly
    declared identity — use it directly without an STS round-trip. Otherwise
    derive from `sts:GetCallerIdentity`, applying the impersonation-override
    allowlist.
    """
    if config.actor_id:
        return config.actor_id
    actor_id, _ = _resolve_actor_with_override(config, sts_client=sts_client)
    return actor_id


def resolve_identity(
    config: Config, session_id_override: UUID | None = None
) -> tuple[str, str, UUID]:
    """Integration entry point wired into hooks via `set_identity_provider`.

    Returns (actor_id, project_id, session_id). Callers that already hold a
    minted session_id (e.g. SessionStart writing the state file then passing
    it explicitly into subsequent in-process calls) can supply it via
    `session_id_override`; otherwise we read/mint via `current_session_id`.
    """
    actor_id = resolve_actor_id(config)
    project_id = resolve_project_id(config)
    session_id = session_id_override or current_session_id()
    return actor_id, project_id, session_id
