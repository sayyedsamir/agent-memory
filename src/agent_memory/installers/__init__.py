"""Per-harness installers (slice 11+).

Each installer knows how to write the hook + MCP-server config into a
specific harness's known-location files (e.g. `.claude/settings.json` for
Claude Code), how to remove only its own entries, and how to detect whether
the harness is installed on the local machine.

Slice 11 ships the framework + Claude Code installer.
Slice 12 adds Cursor and Codex installers.
"""

from agent_memory.installers.base import (
    InstallAction,
    InstallResult,
    Installer,
    KNOWN_INSTALLERS,
)
from agent_memory.installers.claude_code import ClaudeCodeInstaller
from agent_memory.installers.codex import CodexInstaller
from agent_memory.installers.cursor import CursorInstaller


# Order is the order in which `agent-memory install` runs detected installers.
KNOWN_INSTALLERS.extend([
    ClaudeCodeInstaller(),
    CursorInstaller(),
    CodexInstaller(),
])


__all__ = [
    "InstallAction",
    "InstallResult",
    "Installer",
    "KNOWN_INSTALLERS",
    "ClaudeCodeInstaller",
    "CursorInstaller",
    "CodexInstaller",
]
