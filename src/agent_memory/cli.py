"""Top-level argv dispatcher for the agent-memory console script.

Modes (slice 02 implements all five hook subcommands):
    agent-memory hook <event-name>     run a lifecycle hook
    agent-memory redaction-test        dry-run scrubbers over stdin (slice 04)
    agent-memory mcp-server            (slice 10)
    agent-memory <admin-cmd>           (slice 13)
"""

from __future__ import annotations

import sys
from typing import Callable


HOOK_DISPATCH: dict[str, str] = {
    "session-start": "agent_memory.hooks.session_start",
    "user-prompt-submit": "agent_memory.hooks.user_prompt_submit",
    "pre-tool-use": "agent_memory.hooks.pre_tool_use",
    "post-tool-use": "agent_memory.hooks.post_tool_use",
    "stop": "agent_memory.hooks.stop",
}


USAGE = (
    "usage: agent-memory <command> [args]\n"
    "  install [--harness=NAME] [--root=PATH]    wire hooks + MCP into harness configs\n"
    "  uninstall [--harness=NAME] [--root=PATH]  reverse install\n"
    "  hook <event-name>     run a lifecycle hook\n"
    "  mcp-server            run the stdio MCP server (5 tools)\n"
    "  search-memory <query> [--top-k=N] [--filters-json=JSON]\n"
    "  pin-memory <content> [--scope=actor|project] [--tag=T ...]\n"
    "  update-memory <id> [--content=...] [--tag=T ...]\n"
    "  delete-memory <id>\n"
    "  profile-summary\n"
    "                        the 5 memory tools as CLI (for non-MCP harnesses, e.g. Cursor)\n"
    "  server [--port=7000] [--host=127.0.0.1]\n"
    "                        run the memory service (Postgres + embedding)\n"
    "  migrate [--database-url=URL]\n"
    "                        apply pending Postgres migrations (DATABASE_URL env)\n"
    "  distill --session=ID [--harness=NAME]\n"
    "                        distill a session's turns into memory candidates\n"
    "  drainer               ship the spool to the memory service (long-running)\n"
    "  drain                 drain the spool synchronously, exit when empty\n"
    "  status [--json]       spool stats + memory-service reachability\n"
    "  audit [--actor=X] [--project=Y] [--since=24h] [--limit=N] [--json]\n"
    "                        list audit events from the Postgres events table\n"
    "  dashboard [--port=7420] [--open]\n"
    "                        local web dashboard (127.0.0.1 only)\n"
    "  redaction-test        dry-run default scrubbers on stdin\n"
    "  --help                show this message\n"
    "\n"
    "hook events: " + ", ".join(HOOK_DISPATCH) + "\n"
)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(USAGE)
        return 0 if args else 2

    cmd, *rest = args
    if cmd == "hook":
        return _dispatch_hook(rest)
    if cmd == "mcp-server":
        from agent_memory.mcp_server import run as run_mcp_server
        return run_mcp_server()
    if cmd == "search-memory":
        return _search_memory(rest)
    if cmd == "pin-memory":
        return _pin_memory(rest)
    if cmd == "update-memory":
        return _update_memory(rest)
    if cmd == "delete-memory":
        return _delete_memory(rest)
    if cmd == "profile-summary":
        return _profile_summary(rest)
    if cmd == "migrate":
        return _migrate(rest)
    if cmd == "distill":
        from agent_memory.distill import main as distill_main
        return distill_main(rest)
    if cmd == "server":
        return _server(rest)
    if cmd == "drainer":
        return _run_drainer(rest)
    if cmd == "drain":
        return _drain_until_empty(rest)
    if cmd == "install":
        return _install(rest)
    if cmd == "uninstall":
        return _uninstall(rest)
    if cmd == "status":
        return _status(rest)
    if cmd == "audit":
        return _audit(rest)
    if cmd == "dashboard":
        return _dashboard(rest)
    if cmd == "redaction-test":
        return _redaction_test(rest)

    print(f"agent-memory: unknown command: {cmd}\n{USAGE}", file=sys.stderr)
    return 2


def _dispatch_hook(args: list[str]) -> int:
    if not args:
        print(
            "agent-memory hook: missing event name\n"
            f"available: {', '.join(HOOK_DISPATCH)}",
            file=sys.stderr,
        )
        return 2

    name, *_ = args
    if name not in HOOK_DISPATCH:
        print(f"agent-memory hook: unknown event: {name}", file=sys.stderr)
        return 2

    _wire_production_seams()

    import importlib

    module = importlib.import_module(HOOK_DISPATCH[name])
    return module.run()


def _wire_production_seams() -> None:
    """Plug slice-03 identity and slice-04 redaction into hooks/_common.py.

    Done at CLI dispatch time (not at package import) so unit tests that call
    hook modules' `run()` directly keep the slice-02 default seams (config-
    provided actor/project, fresh UUID per fire, no redaction). Production
    hooks invoked via `agent-memory hook <name>` get the full wired pipeline.
    """
    from agent_memory.hooks._common import (
        set_event_pre_write_filter,
        set_identity_provider,
    )
    from agent_memory.identity import resolve_identity
    from agent_memory.redaction import redact_event

    set_identity_provider(resolve_identity)
    set_event_pre_write_filter(redact_event)


def _redaction_test(_args: list[str]) -> int:
    """Read stdin, run DEFAULT_SCRUBBERS, print result + per-scrubber summary.

    The scrubbed text goes to stdout; the summary goes to stderr so output
    is pipe-friendly. Exit non-zero if any scrubber raises (fail-closed
    discipline applied to the CLI surface, mirroring the pipeline).
    """
    from agent_memory.redaction import DEFAULT_SCRUBBERS
    from agent_memory.redaction.scrubbers import apply_scrubbers

    text = sys.stdin.read()
    try:
        scrubbed, counts = apply_scrubbers(text, DEFAULT_SCRUBBERS)
    except Exception as exc:
        print(f"agent-memory redaction-test: scrubber raised: {exc}", file=sys.stderr)
        return 1

    sys.stdout.write(scrubbed)
    if not scrubbed.endswith("\n"):
        sys.stdout.write("\n")

    print("# match counts", file=sys.stderr)
    for s in DEFAULT_SCRUBBERS:
        print(f"{s.name}: {counts.get(s.name, 0)}", file=sys.stderr)
    return 0


# --- memory tools as CLI -------------------------------------------------
#
# The same five tools the MCP server exposes, callable from the shell. This is
# the transport for harnesses where MCP is unavailable (e.g. Cursor with
# org-disabled MCP): the agent invokes `agent-memory <tool>` via its terminal,
# guided by the installed Cursor rule. Each prints one compact JSON line to
# stdout; errors go to stderr. Both transports share `dispatch_tool`, so tool
# semantics never drift between MCP and CLI.


def _make_toolset(config):
    """Build the toolset for the tool subcommands. A seam: tests monkeypatch
    this to inject a fake and avoid constructing a real MemoryServiceClient."""
    from agent_memory.mcp_toolset import AgentMemoryToolset

    return AgentMemoryToolset(config=config)


def _run_tool_command(tool_name: str, args_dict: dict) -> int:
    """Shared body for the five tool subcommands: load config, build the
    toolset, dispatch, emit JSON. `tool_name` is the underscored MCP tool name."""
    import json as _json

    from agent_memory.config import load_config
    from agent_memory.mcp_toolset import dispatch_tool

    label = tool_name.replace("_", "-")
    try:
        config = load_config()
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory {label}: {exc}", file=sys.stderr)
        return 2

    toolset = _make_toolset(config)
    try:
        result = dispatch_tool(toolset, tool_name, args_dict)
    except ValueError as exc:
        # Toolset-level validation (empty content, bad scope, nothing to
        # update): surface as a JSON error on stderr so stdout stays clean.
        print(_json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1

    print(_json.dumps(result, default=str))
    return 0


def _search_memory(args: list[str]) -> int:
    import json as _json

    query: str | None = None
    top_k: int | None = None
    filters = None
    for a in args:
        if a in ("-h", "--help"):
            print(USAGE)
            return 0
        if a.startswith("--top-k="):
            try:
                top_k = int(a.split("=", 1)[1])
            except ValueError:
                print("agent-memory search-memory: --top-k must be an integer", file=sys.stderr)
                return 2
        elif a.startswith("--filters-json="):
            try:
                filters = _json.loads(a.split("=", 1)[1])
            except _json.JSONDecodeError as exc:
                print(f"agent-memory search-memory: --filters-json is not valid JSON: {exc}", file=sys.stderr)
                return 2
        elif a.startswith("--"):
            print(f"agent-memory search-memory: unknown arg: {a}", file=sys.stderr)
            return 2
        elif query is None:
            query = a
        else:
            print(f"agent-memory search-memory: unexpected extra argument: {a}", file=sys.stderr)
            return 2

    if query is None:
        print("agent-memory search-memory: missing query", file=sys.stderr)
        return 2

    args_dict: dict = {"query": query}
    if top_k is not None:
        args_dict["top_k"] = top_k
    if filters is not None:
        args_dict["filters"] = filters
    return _run_tool_command("search_memory", args_dict)


def _pin_memory(args: list[str]) -> int:
    content: str | None = None
    scope: str | None = None
    tags: list[str] = []
    for a in args:
        if a in ("-h", "--help"):
            print(USAGE)
            return 0
        if a.startswith("--scope="):
            scope = a.split("=", 1)[1]
        elif a.startswith("--tag="):
            tags.append(a.split("=", 1)[1])
        elif a.startswith("--"):
            print(f"agent-memory pin-memory: unknown arg: {a}", file=sys.stderr)
            return 2
        elif content is None:
            content = a
        else:
            print(f"agent-memory pin-memory: unexpected extra argument: {a}", file=sys.stderr)
            return 2

    if content is None:
        print("agent-memory pin-memory: missing content", file=sys.stderr)
        return 2

    args_dict: dict = {"content": content}
    if scope is not None:
        args_dict["scope"] = scope
    if tags:
        args_dict["tags"] = tags
    return _run_tool_command("pin_memory", args_dict)


def _update_memory(args: list[str]) -> int:
    memory_id: str | None = None
    content: str | None = None
    tags: list[str] = []
    has_tags = False
    for a in args:
        if a in ("-h", "--help"):
            print(USAGE)
            return 0
        if a.startswith("--content="):
            content = a.split("=", 1)[1]
        elif a.startswith("--tag="):
            tags.append(a.split("=", 1)[1])
            has_tags = True
        elif a.startswith("--"):
            print(f"agent-memory update-memory: unknown arg: {a}", file=sys.stderr)
            return 2
        elif memory_id is None:
            memory_id = a
        else:
            print(f"agent-memory update-memory: unexpected extra argument: {a}", file=sys.stderr)
            return 2

    if memory_id is None:
        print("agent-memory update-memory: missing memory_id", file=sys.stderr)
        return 2

    # Don't pre-validate "needs content or tags" here — let update_memory raise
    # its own ValueError so that rule lives in one place (the toolset).
    args_dict: dict = {"memory_id": memory_id}
    if content is not None:
        args_dict["content"] = content
    if has_tags:
        args_dict["tags"] = tags
    return _run_tool_command("update_memory", args_dict)


def _delete_memory(args: list[str]) -> int:
    memory_id: str | None = None
    for a in args:
        if a in ("-h", "--help"):
            print(USAGE)
            return 0
        if a.startswith("--"):
            print(f"agent-memory delete-memory: unknown arg: {a}", file=sys.stderr)
            return 2
        elif memory_id is None:
            memory_id = a
        else:
            print(f"agent-memory delete-memory: unexpected extra argument: {a}", file=sys.stderr)
            return 2

    if memory_id is None:
        print("agent-memory delete-memory: missing memory_id", file=sys.stderr)
        return 2

    return _run_tool_command("delete_memory", {"memory_id": memory_id})


def _profile_summary(args: list[str]) -> int:
    for a in args:
        if a in ("-h", "--help"):
            print(USAGE)
            return 0
        print(f"agent-memory profile-summary: unexpected argument: {a}", file=sys.stderr)
        return 2
    return _run_tool_command("profile_summary", {})


def _server(args: list[str]) -> int:
    """Run the memory service (Postgres + embedding) over HTTP."""
    host = "127.0.0.1"
    port = 7000
    for a in args:
        if a.startswith("--port="):
            port = int(a.split("=", 1)[1])
        elif a.startswith("--host="):
            host = a.split("=", 1)[1]
        elif a in ("-h", "--help"):
            print(USAGE)
            return 0
        else:
            print(f"agent-memory server: unknown arg: {a}", file=sys.stderr)
            return 2

    from agent_memory.server.app import run_server

    try:
        return run_server(host=host, port=port)
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory server: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


def _migrate(args: list[str]) -> int:
    """Apply pending Postgres migrations.

    Connection string comes from ``--database-url=`` or the ``DATABASE_URL``
    env var. (Slice 2 wires this to ``config.database_url`` once config carries
    it; reading the env directly keeps this slice self-contained.)
    """
    import os

    database_url: str | None = os.environ.get("DATABASE_URL")
    for a in args:
        if a.startswith("--database-url="):
            database_url = a.split("=", 1)[1]
        elif a in ("-h", "--help"):
            print(USAGE)
            return 0
        else:
            print(f"agent-memory migrate: unknown arg: {a}", file=sys.stderr)
            return 2

    if not database_url:
        # Fall back to config.database_url (DATABASE_URL env still wins there too).
        try:
            from agent_memory.config import load_config

            database_url = load_config().database_url
        except (FileNotFoundError, ValueError):
            database_url = None

    if not database_url:
        print(
            "agent-memory migrate: no database URL — set DATABASE_URL or pass "
            "--database-url=postgresql://...",
            file=sys.stderr,
        )
        return 2

    import psycopg

    from agent_memory.migrate import run_migrations

    try:
        with psycopg.connect(database_url) as conn:
            applied = run_migrations(conn)
    except Exception as exc:  # connection/SQL errors surface as exit 1
        print(f"agent-memory migrate: {exc}", file=sys.stderr)
        return 1

    if applied:
        print(f"agent-memory migrate: applied {len(applied)}: {', '.join(applied)}")
    else:
        print("agent-memory migrate: up to date")
    return 0


def _run_drainer(_args: list[str]) -> int:
    """Long-running spool drainer. Ships pending entries to AgentCore.

    Intended to run as a per-user background process (systemd-user / launchd /
    nohup). Exit on Ctrl-C; wrapper supervisors restart on crash.
    """
    from agent_memory.backend.service_client import MemoryServiceClient
    from agent_memory.config import load_config
    from agent_memory.spool import SpoolStore, default_spool_path
    from agent_memory.spool.drainer import Drainer

    try:
        config = load_config()
        client = MemoryServiceClient.from_config(config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory drainer: {exc}", file=sys.stderr)
        return 2

    store = SpoolStore(default_spool_path())
    drainer = Drainer(store, client)
    try:
        drainer.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        store.close()
        client.close()
    return 0


def _drain_until_empty(_args: list[str]) -> int:
    """One-shot drain: ship pending entries, exit when none remain."""
    from agent_memory.backend.service_client import MemoryServiceClient
    from agent_memory.config import load_config
    from agent_memory.spool import SpoolStore, default_spool_path
    from agent_memory.spool.drainer import Drainer

    try:
        config = load_config()
        client = MemoryServiceClient.from_config(config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory drain: {exc}", file=sys.stderr)
        return 2

    store = SpoolStore(default_spool_path())
    drainer = Drainer(store, client)
    try:
        shipped = drainer.drain_until_empty()
        print(f"agent-memory drain: shipped {shipped} entries")
    finally:
        store.close()
        client.close()
    return 0


def _install(args: list[str]) -> int:
    return _run_installers(args, mode="install")


def _uninstall(args: list[str]) -> int:
    return _run_installers(args, mode="uninstall")


def _run_installers(args: list[str], *, mode: str) -> int:
    from pathlib import Path

    from agent_memory.installers import KNOWN_INSTALLERS

    harness_filter, root = _parse_install_args(args)
    selected = [i for i in KNOWN_INSTALLERS if not harness_filter or i.name == harness_filter]
    if not selected:
        names = ", ".join(i.name for i in KNOWN_INSTALLERS)
        print(
            f"agent-memory {mode}: unknown harness {harness_filter!r}; "
            f"known: {names}",
            file=sys.stderr,
        )
        return 2

    any_changed = False
    for installer in selected:
        if not harness_filter and not installer.detect():
            print(f"  [skip] {installer.name}: not detected on PATH")
            continue

        result = (
            installer.install(root) if mode == "install"
            else installer.uninstall(root)
        )
        any_changed = any_changed or result.changed
        marker = "✓" if result.changed else "·"
        print(f"  [{marker}] {installer.name}")
        for action in result.actions:
            note = f" ({action.note})" if action.note else ""
            print(f"      {action.action}: {action.path}{note}")
    return 0 if any_changed or selected else 0


def _parse_install_args(args: list[str]):
    from pathlib import Path

    harness: str | None = None
    root: Path = Path.cwd()
    for a in args:
        if a.startswith("--harness="):
            harness = a.split("=", 1)[1]
        elif a.startswith("--root="):
            root = Path(a.split("=", 1)[1]).expanduser().resolve()
        elif a in ("--help", "-h"):
            print(USAGE)
            raise SystemExit(0)
        else:
            print(f"agent-memory install: unknown arg: {a}", file=sys.stderr)
            raise SystemExit(2)
    return harness, root


def _status(args: list[str]) -> int:
    """Spool stats + AgentCore reachability check."""
    import json as _json

    from agent_memory.admin import collect_status, render_status_human
    from agent_memory.config import load_config
    from agent_memory.spool import SpoolStore, default_spool_path

    json_output = "--json" in args
    try:
        config = load_config()
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory status: {exc}", file=sys.stderr)
        return 2

    spool_path = default_spool_path()
    spool = SpoolStore(spool_path) if spool_path.exists() else None
    try:
        report = collect_status(config, spool=spool)
    finally:
        if spool is not None:
            spool.close()

    if json_output:
        print(_json.dumps(report.to_dict(), indent=2))
    else:
        print(render_status_human(report))
    return 0 if report.service_reachable else 1


def _audit(args: list[str]) -> int:
    """Query the `/audit/{actor}/{project}/` namespace."""
    import json as _json

    from agent_memory.admin import (
        parse_duration,
        query_audit,
        render_audit_human,
        render_audit_json,
    )
    from agent_memory.backend.service_client import MemoryServiceClient
    from agent_memory.config import load_config
    from agent_memory.identity import resolve_identity

    actor: str | None = None
    project: str | None = None
    since_str: str | None = None
    limit = 100
    json_output = False
    project_explicit = False

    for a in args:
        if a.startswith("--actor="):
            actor = a.split("=", 1)[1]
        elif a.startswith("--project="):
            project = a.split("=", 1)[1] or None
            project_explicit = True
        elif a.startswith("--since="):
            since_str = a.split("=", 1)[1]
        elif a.startswith("--limit="):
            limit = int(a.split("=", 1)[1])
        elif a == "--json":
            json_output = True
        elif a in ("-h", "--help"):
            print(USAGE)
            return 0
        else:
            print(f"agent-memory audit: unknown arg: {a}", file=sys.stderr)
            return 2

    try:
        config = load_config()
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory audit: {exc}", file=sys.stderr)
        return 2

    if actor is None or (not project_explicit and project is None):
        derived_actor, derived_project, _ = resolve_identity(config)
        actor = actor or derived_actor
        if not project_explicit:
            project = derived_project

    since = None
    if since_str:
        try:
            since = parse_duration(since_str)
        except ValueError as exc:
            print(f"agent-memory audit: {exc}", file=sys.stderr)
            return 2

    try:
        client = MemoryServiceClient.from_config(config)
    except ValueError as exc:
        print(f"agent-memory audit: {exc}", file=sys.stderr)
        return 2
    try:
        records = query_audit(client, actor=actor, project=project, since=since, limit=limit)
    finally:
        client.close()

    if json_output:
        print(_json.dumps(render_audit_json(records), indent=2, default=str))
    else:
        print(render_audit_human(records))
    return 0


def _dashboard(args: list[str]) -> int:
    """Run the local web dashboard on 127.0.0.1."""
    port = 7420
    open_browser = False
    for a in args:
        if a.startswith("--port="):
            port = int(a.split("=", 1)[1])
        elif a == "--open":
            open_browser = True
        elif a in ("-h", "--help"):
            print(USAGE)
            return 0
        else:
            print(f"agent-memory dashboard: unknown arg: {a}", file=sys.stderr)
            return 2

    try:
        from agent_memory.dashboard.app import run_dashboard

        return run_dashboard(host="127.0.0.1", port=port, open_browser=open_browser)
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory dashboard: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
