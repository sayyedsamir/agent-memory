"""Regex-based scrubbers for the pre-write redaction layer.

Each `Scrubber` pairs a compiled pattern with a typed replacement marker
(e.g. ``<REDACTED:aws_access_key>``). The marker shape is deliberately
chosen so it cannot itself be matched by any of the default scrubbers —
this is what makes the pipeline idempotent.

Heuristic notes:

- ``aws_secret_key`` is not a context-free regex (a 40-char base64 blob
  is indistinguishable from many file digests, build IDs, etc.). We only
  scrub when the candidate appears within ~80 chars of a ``secret`` /
  ``SECRET`` token. This is the spec-mandated trade-off: false-positives
  are acceptable; missing a real secret is not.
- ``env_assignment`` preserves the matched key name so debuggers reading
  the audit log can still tell *which* env var was scrubbed. The
  replacement therefore depends on the captured group.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Scrubber:
    name: str
    pattern: re.Pattern[str]
    replacement: str
    # Optional callable replacement used for scrubbers (like env_assignment)
    # that need to preserve part of the match. Takes precedence over
    # ``replacement`` when set. Kept as a separate field so the simple
    # cases stay declarative.
    replacement_fn: Callable[[re.Match[str]], str] | None = None


# --- Pre-compiled patterns ---------------------------------------------------

_AWS_ACCESS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")

# 40-char base64-ish blob within 80 chars of a "secret" hint, in either order.
# Two alternatives — secret-before-blob and blob-before-secret — to avoid
# variable-length lookbehinds (which Python's `re` doesn't support).
_AWS_SECRET_KEY_RE = re.compile(
    r"(?:[Ss][Ee][Cc][Rr][Ee][Tt][^\n]{0,80}?([A-Za-z0-9/+]{40}))"
    r"|(?:([A-Za-z0-9/+]{40})[^\n]{0,80}?[Ss][Ee][Cc][Rr][Ee][Tt])"
)

_GITHUB_PAT_RE = re.compile(
    r"\bgh[opusr]_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
)

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")

_SLACK_TOKEN_RE = re.compile(r"\bxox[abprs]-[A-Za-z0-9-]+\b")

_PRIVATE_KEY_HEADER_RE = re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----")

_ENV_ASSIGNMENT_RE = re.compile(
    r"\b(PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY|ACCESS_KEY)\s*=\s*\S+"
)


def _aws_secret_replacement(match: re.Match[str]) -> str:
    """Replace only the captured 40-char blob, leaving the surrounding context.

    The pattern has two alternatives with the blob in group 1 or group 2.
    We splice the marker back into the original match span at the right place.
    """
    full = match.group(0)
    blob = match.group(1) or match.group(2) or ""
    if not blob:
        return full
    return full.replace(blob, "<REDACTED:aws_secret_key>", 1)


def _env_assignment_replacement(match: re.Match[str]) -> str:
    key = match.group(1)
    return f"{key}=<REDACTED:env_assignment>"


DEFAULT_SCRUBBERS: list[Scrubber] = [
    Scrubber(
        name="aws_access_key",
        pattern=_AWS_ACCESS_KEY_RE,
        replacement="<REDACTED:aws_access_key>",
    ),
    Scrubber(
        name="aws_secret_key",
        pattern=_AWS_SECRET_KEY_RE,
        replacement="<REDACTED:aws_secret_key>",
        replacement_fn=_aws_secret_replacement,
    ),
    Scrubber(
        name="github_pat",
        pattern=_GITHUB_PAT_RE,
        replacement="<REDACTED:github_pat>",
    ),
    Scrubber(
        name="jwt",
        pattern=_JWT_RE,
        replacement="<REDACTED:jwt>",
    ),
    Scrubber(
        name="slack_token",
        pattern=_SLACK_TOKEN_RE,
        replacement="<REDACTED:slack_token>",
    ),
    Scrubber(
        name="private_key_header",
        pattern=_PRIVATE_KEY_HEADER_RE,
        replacement="<REDACTED:private_key_header>",
    ),
    Scrubber(
        name="env_assignment",
        pattern=_ENV_ASSIGNMENT_RE,
        replacement="<REDACTED:env_assignment>",
        replacement_fn=_env_assignment_replacement,
    ),
]


def apply_scrubbers(
    text: str, scrubbers: list[Scrubber]
) -> tuple[str, dict[str, int]]:
    """Run every scrubber over ``text`` in declared order.

    Returns the scrubbed string and a dict of ``{scrubber_name: count}``
    for scrubbers that matched at least once. Scrubbers that didn't fire
    are omitted from the dict.
    """
    counts: dict[str, int] = {}
    out = text
    for s in scrubbers:
        repl: str | Callable[[re.Match[str]], str] = (
            s.replacement_fn if s.replacement_fn is not None else s.replacement
        )
        out, n = s.pattern.subn(repl, out)
        if n:
            counts[s.name] = counts.get(s.name, 0) + n
    return out, counts
