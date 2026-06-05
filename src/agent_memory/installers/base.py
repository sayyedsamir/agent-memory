"""Installer protocol shared across harnesses.

An `Installer` is small: detect, install, uninstall, and `generated_settings`
for golden-file testing. Each implementation owns the JSON layout for one
harness's config files.

Idempotency rule: `install` is a deep-merge — agent-memory entries are
inserted if missing and updated in place if present, but pre-existing
user-owned entries are never overwritten or removed. `uninstall` only
removes entries it can prove are agent-memory's (hook commands prefixed
with `agent-memory hook ` and MCP servers named `agent-memory`).
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol


Action = Literal["wrote", "unchanged", "removed", "skipped"]


@dataclass(frozen=True)
class InstallAction:
    path: Path
    action: Action
    note: str | None = None


@dataclass
class InstallResult:
    harness: str
    actions: list[InstallAction] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return any(a.action in ("wrote", "removed") for a in self.actions)


class Installer(Protocol):
    """One installer per harness. Subclasses don't have to inherit anything;
    duck-typing on these four methods is enough."""

    name: str

    def detect(self, *, command_resolver=shutil.which) -> bool:
        """Return True if the harness's CLI is on PATH (or some other
        cheap availability signal). Tests inject `command_resolver`."""
        ...

    def install(self, root: Path) -> InstallResult: ...

    def uninstall(self, root: Path) -> InstallResult: ...

    def generated_settings(self, root: Path) -> dict[str, dict]:
        """For golden-file tests: return the on-disk file contents that
        `install` would produce, keyed by relative path. Does not write."""
        ...


# Populated by `agent_memory.installers.__init__` so we don't import every
# concrete installer here (avoids circular imports).
KNOWN_INSTALLERS: list[Installer] = []


# --- shared helpers ------------------------------------------------------


def load_json_or_empty(path: Path) -> dict:
    """Read JSON from `path` if it exists; return empty dict otherwise.

    Tolerant of empty files and slightly malformed JSON (returns empty dict
    with a logged warning) — the user might be in the middle of editing."""
    if not path.exists():
        return {}
    try:
        text = path.read_text().strip()
    except OSError:
        return {}
    if not text:
        return {}
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def write_json_pretty(path: Path, data: dict) -> None:
    """Write JSON with stable indentation + sorted keys at the *top* level
    only. Sub-keys keep insertion order so the file diffs cleanly when only
    one section changes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(data, indent=2, ensure_ascii=False)
    if not rendered.endswith("\n"):
        rendered += "\n"
    path.write_text(rendered)
