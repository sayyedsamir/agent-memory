from __future__ import annotations

from typing import IO

from agent_memory.hooks._common import run_hook


def run(stdin: IO[str] | None = None, stderr: IO[str] | None = None) -> int:
    return run_hook("post_tool", stdin=stdin, stderr=stderr)
