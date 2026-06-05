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
    "  drainer               run the spool-to-AgentCore drainer (long-running)\n"
    "  drain                 drain the spool synchronously, exit when empty\n"
    "  status [--json]       spool stats + AgentCore reachability\n"
    "  audit [--actor=X] [--project=Y] [--since=24h] [--limit=N] [--json]\n"
    "                        list audit records under /audit/{actor}/{project}/\n"
    "  dashboard [--port=7420] [--open]\n"
    "                        local web dashboard (127.0.0.1 only)\n"
    "  provision-memory --name=X [--region=R] [--yes]\n"
    "                        create an AgentCore Memory with the recommended trio\n"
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
    if cmd == "provision-memory":
        return _provision_memory(rest)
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


def _run_drainer(_args: list[str]) -> int:
    """Long-running spool drainer. Ships pending entries to AgentCore.

    Intended to run as a per-user background process (systemd-user / launchd /
    nohup). Exit on Ctrl-C; wrapper supervisors restart on crash.
    """
    from agent_memory.backend.agentcore import AgentCoreClient
    from agent_memory.config import load_config
    from agent_memory.spool import SpoolStore, default_spool_path
    from agent_memory.spool.drainer import Drainer

    try:
        config = load_config()
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory drainer: {exc}", file=sys.stderr)
        return 2

    store = SpoolStore(default_spool_path())
    client = AgentCoreClient(config)
    drainer = Drainer(store, client)
    try:
        drainer.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        store.close()
    return 0


def _drain_until_empty(_args: list[str]) -> int:
    """One-shot drain: ship pending entries, exit when none remain."""
    from agent_memory.backend.agentcore import AgentCoreClient
    from agent_memory.config import load_config
    from agent_memory.spool import SpoolStore, default_spool_path
    from agent_memory.spool.drainer import Drainer

    try:
        config = load_config()
    except (FileNotFoundError, ValueError) as exc:
        print(f"agent-memory drain: {exc}", file=sys.stderr)
        return 2

    store = SpoolStore(default_spool_path())
    client = AgentCoreClient(config)
    drainer = Drainer(store, client)
    try:
        shipped = drainer.drain_until_empty()
        print(f"agent-memory drain: shipped {shipped} entries")
    finally:
        store.close()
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
    return 0 if report.agentcore_reachable else 1


def _audit(args: list[str]) -> int:
    """Query the `/audit/{actor}/{project}/` namespace."""
    import json as _json

    from agent_memory.admin import (
        parse_duration,
        query_audit,
        render_audit_human,
        render_audit_json,
    )
    from agent_memory.backend.agentcore import AgentCoreClient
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

    client = AgentCoreClient(config)
    records = query_audit(client, actor=actor, project=project, since=since, limit=limit)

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


def _provision_memory(args: list[str]) -> int:
    """Create an AgentCore Memory with the recommended strategy trio."""
    from agent_memory.admin import build_provision_plan, provision_memory
    from agent_memory.config import load_config

    name: str | None = None
    region: str | None = None
    confirm = False

    for a in args:
        if a.startswith("--name="):
            name = a.split("=", 1)[1]
        elif a.startswith("--region="):
            region = a.split("=", 1)[1]
        elif a == "--yes":
            confirm = True
        elif a in ("-h", "--help"):
            print(USAGE)
            return 0
        else:
            print(f"agent-memory provision-memory: unknown arg: {a}", file=sys.stderr)
            return 2

    if not name:
        print(
            "agent-memory provision-memory: --name=<memory-name> is required",
            file=sys.stderr,
        )
        return 2

    if region is None:
        try:
            region = load_config().aws_region
        except (FileNotFoundError, ValueError):
            print(
                "agent-memory provision-memory: --region=<aws-region> required "
                "(no config.toml to fall back on)",
                file=sys.stderr,
            )
            return 2

    plan = build_provision_plan(name, region=region)
    if not confirm:
        print(plan.render_human())
        return 2

    try:
        arn = provision_memory(plan)
    except Exception as exc:
        print(f"agent-memory provision-memory: failed: {exc}", file=sys.stderr)
        return 1

    print(f"created: {arn}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
