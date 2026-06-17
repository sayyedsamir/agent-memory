"""Memory distillation via the client harness's own model (MDLive pattern).

AgentCore's strategies distilled raw turns server-side. On Postgres we do it
ourselves, at session end, using *the model the developer is already using*:
shell out to the harness-native CLI (`claude -p`, `cursor-agent -p`) chosen by
the detected harness, with a fallback chain ending at the LiteLLM gateway for
headless/CI runs.

This module is pure transform: given a transcript it returns structured memory
candidates. It does not touch the spool or Postgres (the `distill` entrypoint
wires those). Everything external (subprocess, gateway) is injectable for tests.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from agent_memory.config import Config


log = logging.getLogger(__name__)


MEMORY_TYPES = frozenset({"preference", "semantic", "summary"})
DEFAULT_CANDIDATE_CAP = 5

# Detected harness -> its native reasoning provider. Anything else starts at the
# configured chain (gateway-first in practice).
_HARNESS_PROVIDER = {
    "claude_code": "claude",
    "cursor": "cursor-agent",
    "codex": "gateway",
}


EXTRACTION_SYSTEM_PROMPT = """\
You are a memory distiller for an AI coding assistant. Read a single coding
session transcript and extract durable, reusable memories that would help in a
FUTURE session with the same developer or project.

Emit memories of exactly these types:
- "preference": a stable developer/tooling preference or convention
  ("prefers pytest", "uses 4-space indents", "commits with conventional commits").
  Identity-level — applies across projects.
- "semantic": a durable fact about THIS project/codebase
  ("auth uses JWT middleware in api/auth.py", "db is Postgres on port 5432").
- "summary": a concise summary of what was accomplished or decided this session.

Skip: one-off debugging noise, secrets, anything that won't generalize, and
anything already obviously known. Prefer fewer, higher-quality memories.

Output ONLY a JSON array on stdout — no prose, no markdown fences. Each element:
{
  "type": "preference" | "semantic" | "summary",
  "content": "the memory, one self-contained sentence",
  "project_scoped": true | false,   // true => scope to this project; false => actor-global
  "tags": ["optional", "tags"]
}
Emit at most %(cap)d candidates. If nothing qualifies, output exactly [].
""" % {"cap": DEFAULT_CANDIDATE_CAP}


@dataclass(frozen=True)
class Candidate:
    type: str
    content: str
    project_scoped: bool = False
    tags: list[str] = field(default_factory=list)


# Subprocess runner signature (subprocess.run-compatible), injectable for tests.
Runner = Callable[..., Any]
# Gateway chat signature: (model, system, user) -> response text.
GatewayChat = Callable[[str, str, str], Optional[str]]


def build_provider_attempts(
    harness: Optional[str], reasoning: Any
) -> list[tuple[str, str]]:
    """Ordered (provider, model) attempts: the harness's native model first,
    then the configured chain. Only providers with a configured model survive."""
    order: list[str] = []
    preferred = _HARNESS_PROVIDER.get(harness or "")
    if preferred:
        order.append(preferred)
    for p in reasoning.provider_chain:
        if p not in order:
            order.append(p)
    attempts: list[tuple[str, str]] = []
    for p in order:
        model = reasoning.model_for(p)
        if model:
            attempts.append((p, model))
    return attempts


def build_user_prompt(transcript: str, existing: list[str]) -> str:
    parts = []
    if existing:
        parts.append(
            "Memories already stored (do NOT re-emit near-duplicates of these):\n"
            + "\n".join(f"- {e}" for e in existing[:50])
        )
    parts.append("Session transcript:\n" + transcript)
    parts.append("Extract memory candidates per the system prompt. Output JSON only.")
    return "\n\n".join(parts)


def parse_candidates(text: str, *, cap: int = DEFAULT_CANDIDATE_CAP) -> list[Candidate]:
    """Extract the first JSON array from `text` (tolerating stray prose/fences)
    and normalise to valid Candidates. Invalid elements are dropped."""
    array = _first_json_array(text)
    if array is None:
        log.warning("agent-memory distill: no JSON array in model output")
        return []
    out: list[Candidate] = []
    for el in array:
        if not isinstance(el, dict):
            continue
        ctype = str(el.get("type", "")).strip()
        content = str(el.get("content", "")).strip()
        if ctype not in MEMORY_TYPES or not content:
            continue
        tags = el.get("tags") or []
        if not isinstance(tags, list):
            tags = []
        out.append(
            Candidate(
                type=ctype,
                content=content,
                project_scoped=bool(el.get("project_scoped", False)),
                tags=[str(t) for t in tags],
            )
        )
        if len(out) >= cap:
            break
    return out


def _first_json_array(text: str) -> Optional[list]:
    if not text:
        return None
    # Strip ```json fences if present, then find the first [...] block.
    cleaned = re.sub(r"```(?:json)?", "", text)
    start = cleaned.find("[")
    if start == -1:
        return None
    depth = 0
    for i in range(start, len(cleaned)):
        c = cleaned[i]
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(cleaned[start : i + 1])
                except json.JSONDecodeError:
                    return None
                return parsed if isinstance(parsed, list) else None
    return None


def distill(
    *,
    transcript: str,
    existing: list[str],
    harness: Optional[str],
    config: Config,
    runner: Runner = subprocess.run,
    gateway_chat: Optional[GatewayChat] = None,
) -> list[Candidate]:
    """Run the provider chain until one returns output, then parse candidates.

    Fail-soft: returns [] if no provider produces output. A provider that
    returns text (even unparseable / empty-array) is considered the winner —
    we do not cascade past a working model.
    """
    if not transcript.strip():
        return []
    system = EXTRACTION_SYSTEM_PROMPT
    user = build_user_prompt(transcript, existing)
    attempts = build_provider_attempts(harness, config.reasoning)
    timeout = config.reasoning.timeout_seconds

    for provider, model in attempts:
        if provider == "gateway":
            text = _run_gateway(model, system, user, config, gateway_chat, timeout)
        else:
            text = _run_cli(provider, model, system, user, timeout=timeout, runner=runner)
        if text is not None:
            log.info("agent-memory distill: used %s model=%s", provider, model)
            return parse_candidates(text)
    log.warning("agent-memory distill: all reasoning providers failed")
    return []


def _run_cli(
    provider: str, model: str, system: str, user: str, *, timeout: float, runner: Runner
) -> Optional[str]:
    if provider == "claude":
        cmd = ["claude", "-p", "--model", model, "--append-system-prompt", system, user]
    elif provider == "cursor-agent":
        cmd = [
            "cursor-agent", "-p", "--model", model,
            "--output-format", "text", system + "\n\n---\n\n" + user,
        ]
    else:
        return None
    try:
        result = runner(cmd, capture_output=True, text=True, timeout=timeout)
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        log.warning("agent-memory distill: %s invocation failed: %s", provider, exc)
        return None
    if getattr(result, "returncode", 1) != 0:
        log.warning(
            "agent-memory distill: %s exited %s: %s",
            provider, getattr(result, "returncode", "?"),
            (getattr(result, "stderr", "") or "")[:500],
        )
        return None
    return getattr(result, "stdout", None)


def _run_gateway(
    model: str, system: str, user: str, config: Config,
    gateway_chat: Optional[GatewayChat], timeout: float,
) -> Optional[str]:
    if gateway_chat is not None:
        try:
            return gateway_chat(model, system, user)
        except Exception as exc:
            log.warning("agent-memory distill: gateway chat failed: %s", exc)
            return None
    # Default: the same LiteLLM OpenAI-compatible proxy used for embeddings.
    try:
        from openai import OpenAI

        emb = config.embedding
        kwargs: dict[str, Any] = {
            "api_key": emb.api_key or "sk-no-key-configured",
            "timeout": timeout,
            "max_retries": 1,
        }
        if emb.resolved_base_url:
            kwargs["base_url"] = emb.resolved_base_url
        client = OpenAI(**kwargs)
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        return resp.choices[0].message.content
    except Exception as exc:
        log.warning("agent-memory distill: gateway model failed: %s", exc)
        return None
