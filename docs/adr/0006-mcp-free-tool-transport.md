# 0006 — MCP-free tool transport (CLI + Cursor rule)

**Status**: Accepted
**Date**: 2026-06-17

## Context

ADR-0002 split the integration into hooks (deterministic write/inject) and five
agent-driven MCP tools (`search_memory`, `pin_memory`, `update_memory`,
`delete_memory`, `profile_summary`). The tools were exposed over exactly one
transport: a stdio MCP server (`agent-memory mcp-server`), wired into each
harness's MCP config by the installers.

Some organizations **disable MCP at the org level in Cursor**. There, the
`.cursor/mcp.json` entry is inert and the agent has no way to consciously call
the five tools mid-task. The hook surface is unaffected — `.cursor/hooks.json`
runs shell commands (`agent-memory hook <event>`) independently of MCP, so
recording and auto-injection keep working — but the deliberate recall/curate
surface is gone.

Claude Code is unaffected (MCP enabled); no change is wanted there.

Two facts make a second transport cheap. First, the five tools are already
plain methods on `AgentMemoryToolset`, and the MCP server is "deliberately
thin" — every call delegates through a small `name → method → JSON-envelope`
mapping. Second, `agent-memory` is already on `PATH` wherever the hooks run
(the hooks invoke it directly), so a CLI the agent calls from its terminal adds
no new environmental assumption.

## Decision

**Expose the same five tools over a second, MCP-free transport: a CLI surface
the agent invokes from the shell, taught via an always-applied Cursor rule.**

- **One dispatch, two transports.** The `name → method → JSON-envelope` mapping
  moves from `mcp_server._dispatch` to a transport-neutral
  `mcp_toolset.dispatch_tool`. Both the MCP server and the CLI call it, so tool
  semantics cannot drift. `mcp_toolset.py` imports no `mcp`-package symbols, so
  the CLI path works even if `mcp` isn't importable.
- **CLI subcommands** mirror the tool names (hyphenated, matching the existing
  `hook session-start` style): `agent-memory search-memory / pin-memory /
  update-memory / delete-memory / profile-summary`. Each builds the toolset
  exactly as the MCP server does (`load_config()` → `AgentMemoryToolset`),
  dispatches, and prints one compact JSON line to **stdout**; errors and usage
  go to **stderr** with non-zero exit. Identity resolution and the inline
  redaction in the toolset apply unchanged — both transports go through the same
  object.
- **Cursor rule.** The Cursor installer additionally writes
  `.cursor/rules/agent-memory.mdc` (`alwaysApply: true`). It tells the agent to
  **prefer native MCP tools when available and otherwise use the CLI**, and to
  **proactively pull** memory (`profile-summary` / `search-memory`) at the start
  of a task — so recall works regardless of whether Cursor hooks can inject
  context. `.cursor/mcp.json` is still written (inert when MCP is disabled, live
  if re-enabled); the "prefer native" instruction prevents double-calling.
- **Ownership.** The rule is a wholly-owned managed artifact: `install` rewrites
  it to canonical content, `uninstall` deletes it (the `.cursor/rules/` dir and
  other rules are left intact). This differs from the deep-merge,
  preserve-user-entries treatment of `hooks.json`/`mcp.json`, and is documented.
- **Scope: Cursor only.** Codex also wires MCP and would have the same exposure,
  but is out of scope here. The CLI subcommands are harness-agnostic, so a future
  Codex rule needs no further refactor.

## Consequences

**Positive**
- The five tools work on Cursor with MCP disabled, with no backend change.
- One dispatch implementation; MCP and CLI cannot diverge.
- The CLI is harness-agnostic — any harness with shell access (Codex, Cline, …)
  can use it later via its own rule/instruction file.
- No new process or port: unlike a local daemon, the CLI is invoked per call,
  matching the hooks' posture.

**Negative**
- The agent reaches the tools by running a shell command rather than a native
  tool call — it depends on `agent-memory` resolving on `PATH` in the harness's
  shell (same assumption the hooks already make) and on the model following the
  rule. Mitigated by an always-applied rule and a README troubleshooting note.
- A manual edit to the managed rule file is overwritten on the next `install`.
- Two transports for one surface is more to keep in sync; the shared
  `dispatch_tool` is the seam that keeps the cost low.

**Neutral**
- `search_memory`'s `filters` argument is plumbed through both transports for
  parity but is currently inert in the toolset implementation.

## Alternatives considered

- **A local HTTP daemon the agent curls.** Rejected: an always-on per-machine
  process with lifecycle and port management, for no benefit over a per-call CLI.
- **The agent curling the memory service directly.** Rejected: bypasses
  `AgentMemoryToolset` identity resolution (`actor_id`/`project_id`) and the
  defense-in-depth redaction applied on read and write, and couples the agent to
  the service's HTTP schema.
- **Drop `mcp.json` on Cursor and rely solely on the CLI.** Rejected (per
  product decision): keeping `mcp.json` means the native tools light up
  automatically if an org re-enables MCP, with the rule's "prefer native"
  instruction avoiding double exposure.
- **Reinstate MCP-only and ask orgs to re-enable MCP.** Not ours to decide; org
  policy is fixed, and the memory system must work within it.
