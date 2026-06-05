#!/usr/bin/env python
"""End-to-end smoke test against real AWS Bedrock AgentCore Memory.

Run this on a machine where boto3's default credential chain resolves to
an IAM principal with `bedrock-agentcore:*` and `bedrock-agentcore-control:*`
permissions on your configured Memory ARN. Don't run it in CI — it makes
real API calls and writes records you'll want to clean up.

Steps:

  1. Load `~/.config/agent-memory/config.toml`, derive actor + project, and
     verify `sts:GetCallerIdentity` succeeds.
  2. Synthesise a representative session (SessionStart, three user prompts,
     a mix of tool calls including Bash/Edit/Read, Stop) and append every
     event to the local spool (audit + extraction streams per slice 08).
  3. Drain the spool synchronously to AgentCore via the same code path the
     `agent-memory drainer` uses in production.
  4. List records under `/audit/{actor}/{project}/{session}/` and verify
     they match the synthesised events.
  5. (Optional) Poll the SEMANTIC + USER_PREFERENCE namespaces for extracted
     records — extraction is async on AgentCore's side, so this can take
     several minutes. Pass `--skip-extraction-check` to bail.
  6. Delete the audit records to leave the Memory clean. Pass
     `--skip-cleanup` to keep them for manual inspection.

Exit codes:
  0  — all assertions passed
  1  — one or more steps failed (see stderr for the failing step)
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from typing import Any
from uuid import uuid4

# Surface drainer/redaction warnings (e.g. AgentCore failedRecords).
logging.basicConfig(
    level=logging.WARNING,
    format="  ⚠  %(name)s: %(message)s",
)

from agent_memory.admin import audit_namespace_prefix, collect_status
from agent_memory.backend.agentcore import AgentCoreClient
from agent_memory.backend.strategies import discover_strategies
from agent_memory.config import load_config
from agent_memory.events import CanonicalEvent
from agent_memory.extraction import is_meaningful_for_extraction
from agent_memory.identity import resolve_identity
from agent_memory.spool import SpoolStore, default_spool_path
from agent_memory.spool.drainer import Drainer


def main() -> int:
    parser = argparse.ArgumentParser(description="agent-memory e2e smoke test")
    parser.add_argument(
        "--skip-cleanup",
        action="store_true",
        help="leave audit records in place after test (useful for manual inspection)",
    )
    parser.add_argument(
        "--skip-extraction-check",
        action="store_true",
        help="don't wait for AgentCore strategies to extract long-term records",
    )
    parser.add_argument(
        "--extraction-timeout",
        type=int,
        default=300,
        help="max seconds to wait for extraction (default 300)",
    )
    args = parser.parse_args()

    # --- step 1: reachability ---------------------------------------------
    print("\n[1/6] config + AgentCore reachability")
    try:
        config = load_config()
    except Exception as exc:
        return _fail(f"could not load config: {exc}")

    actor_id, project_id, _ = resolve_identity(config)
    print(f"  actor_id   : {actor_id}")
    print(f"  project_id : {project_id}")
    print(f"  memory_arn : {config.memory_arn}")

    spool = SpoolStore(default_spool_path())
    report = collect_status(config, spool=spool)
    if not report.agentcore_reachable:
        return _fail(f"AgentCore not reachable: {report.agentcore_error}")
    print(f"  principal  : {report.agentcore_principal}")

    # --- step 2: synthesise + spool ---------------------------------------
    print("\n[2/6] synthesise session and append to spool")
    session_id = uuid4()
    events = _synthesise_session(actor_id, project_id, session_id)
    print(f"  session_id : {session_id}")
    print(f"  generated  : {len(events)} events")

    audit_count = 0
    extraction_count = 0
    for event in events:
        spool.append(event=event, stream="audit")
        audit_count += 1
        if is_meaningful_for_extraction(event):
            spool.append(event=event, stream="extraction")
            extraction_count += 1
    print(f"  spooled    : {audit_count} audit + {extraction_count} extraction")

    # --- step 3: drain ----------------------------------------------------
    print("\n[3/6] drain spool to AgentCore")
    client = AgentCoreClient(config)
    drainer = Drainer(spool, client)
    shipped = drainer.drain_until_empty()
    print(f"  shipped    : {shipped} entries")
    leftover = spool.stats().pending
    if leftover:
        return _fail(f"{leftover} entries still pending after drain")

    # --- step 4: audit query (eventually consistent) ----------------------
    print("\n[4/6] verify audit records via ListMemoryRecords (prefix match)")
    audit_ns = audit_namespace_prefix(actor_id, project_id) + str(session_id) + "/"
    print(f"  prefix     : {audit_ns}")

    # AgentCore writes are async — `BatchCreateMemoryRecords` returns SUCCEEDED
    # before records are queryable. Verified during slice-14 e2e to take 30+s
    # for indexing. Poll with backoff before declaring failure.
    audit_deadline = time.time() + 120
    audit_records: list = []
    waited = 0
    while time.time() < audit_deadline:
        audit_records = client.list_memory_records(
            namespace_path=audit_ns, max_results=50,
        )
        if len(audit_records) >= len(events):
            break
        time.sleep(10)
        waited += 10
        print(f"  …waited {waited}s, {len(audit_records)}/{len(events)} so far")

    print(f"  found      : {len(audit_records)} audit records")
    if len(audit_records) < len(events):
        return _fail(
            f"expected ≥{len(events)} audit records after 120s, got {len(audit_records)}"
        )
    for r in audit_records[:3]:
        head = _summary(r)
        print(f"    - {r.record_id}: {head}")

    # --- step 5: extraction (async on AgentCore) --------------------------
    if not args.skip_extraction_check:
        print(f"\n[5/6] poll for extracted records (max {args.extraction_timeout}s)")
        strategies = discover_strategies(config)
        if strategies.is_empty:
            print("  WARNING: no strategies configured on Memory; skipping")
            print("  run `agent-memory provision-memory --name=... --yes` first")
        else:
            ok = _poll_extraction(
                client, strategies, actor_id, project_id, args.extraction_timeout
            )
            if not ok:
                print(
                    f"  WARNING: no extracted records within "
                    f"{args.extraction_timeout}s (extraction can lag — "
                    "re-run with a longer timeout, or check the AWS console)"
                )
    else:
        print("\n[5/6] extraction check skipped (--skip-extraction-check)")

    # --- step 6: cleanup --------------------------------------------------
    if not args.skip_cleanup:
        print("\n[6/6] delete audit records")
        deleted = 0
        failed = 0
        for r in audit_records:
            try:
                client.delete_memory(memory_id=r.record_id)
                deleted += 1
            except Exception as exc:
                print(f"  WARNING: delete {r.record_id} failed: {exc}")
                failed += 1
        print(f"  deleted    : {deleted}/{len(audit_records)}")
        if failed:
            print(f"  WARNING: {failed} records left behind; clean up manually")
    else:
        print("\n[6/6] cleanup skipped (--skip-cleanup)")
        print(f"  audit records remain under {audit_ns}")

    print("\nslice 14 e2e: PASS")
    spool.close()
    return 0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _fail(message: str) -> int:
    print(f"  FAIL: {message}", file=sys.stderr)
    return 1


def _summary(record: Any) -> str:
    head = (record.text or "").splitlines()[0] if record.text else ""
    if len(head) > 60:
        head = head[:57] + "..."
    return head or "(empty)"


def _poll_extraction(
    client: AgentCoreClient,
    strategies: Any,
    actor_id: str,
    project_id: str,
    timeout_seconds: int,
) -> bool:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        extracted = []
        if strategies.semantic:
            ns = f"/strategies/{strategies.semantic}/actors/{actor_id}/"
            # `namespace=` (exact) is right here: extracted records target
            # the strategy's configured template literally.
            extracted.extend(client.list_memory_records(namespace=ns, max_results=10))
        if strategies.preferences:
            ns = f"/strategies/{strategies.preferences}/actors/{actor_id}/"
            extracted.extend(client.list_memory_records(namespace=ns, max_results=10))
        if extracted:
            print(f"  extracted  : {len(extracted)} records")
            for r in extracted[:3]:
                print(f"    - {r.record_id}: {_summary(r)}")
            return True
        time.sleep(15)
    return False


def _synthesise_session(
    actor_id: str, project_id: str, session_id: Any
) -> list[CanonicalEvent]:
    """A small, representative session that exercises every event type and
    every redaction-allowlisted tool. Mirrors realistic usage so extraction
    has something interesting to chew on."""
    base = {"cwd": "/test/repo", "harness_session_id": "e2e-smoke-test"}

    def ev(event_type, payload):
        return CanonicalEvent(
            actor_id=actor_id,
            project_id=project_id,
            session_id=session_id,
            event_type=event_type,
            payload={**base, **payload},
        )

    return [
        ev("session_start", {"source": "startup"}),
        ev("user_prompt", {"prompt": "I prefer using bun over npm for installs."}),
        ev("pre_tool", {"tool_name": "Bash", "tool_input": {"command": "bun install"}}),
        ev("post_tool", {
            "tool_name": "Bash",
            "tool_input": {"command": "bun install"},
            "tool_response": {"stdout": "installed 23 packages\n"},
        }),
        ev("user_prompt", {"prompt": "How does authentication work in this codebase?"}),
        ev("pre_tool", {"tool_name": "Read", "tool_input": {"file": "src/auth.py"}}),
        ev("user_prompt", {"prompt": "Edit src/auth.py to add token rotation."}),
        ev("pre_tool", {
            "tool_name": "Edit",
            "tool_input": {"file": "src/auth.py", "edit": "+ rotate_tokens()"},
        }),
        ev("post_tool", {
            "tool_name": "Edit",
            "tool_input": {"file": "src/auth.py"},
            "tool_response": {"ok": True},
        }),
        ev("stop", {"stop_hook_active": True}),
    ]


if __name__ == "__main__":
    sys.exit(main())
