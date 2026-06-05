#!/usr/bin/env python
"""Diagnostic probe: figure out where AgentCore actually stores records and
whether direct writes need a `memoryStrategyId`."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from uuid import uuid4

import boto3

from agent_memory.config import load_config


def _avs(s: str) -> dict:
    return {"stringValue": s}


def main() -> int:
    cfg = load_config()
    print(f"memory_id  : {cfg.memory_id}\n")

    control = boto3.client("bedrock-agentcore-control", region_name=cfg.aws_region)
    client = boto3.client("bedrock-agentcore", region_name=cfg.aws_region)

    # 0. Discover the strategy IDs on this Memory.
    mem = control.get_memory(memoryId=cfg.memory_id)["memory"]
    strategies = {s["type"]: s for s in mem.get("strategies") or []}
    print("[0] strategies on this Memory")
    for stype, s in strategies.items():
        print(f"    {stype:18s} id={s['strategyId']:40s} ns={s.get('namespaces')}")
    print()

    # --- Trial A: write WITHOUT memoryStrategyId (current adapter behaviour) ---
    print("[A] write record without memoryStrategyId")
    rid = str(uuid4())
    ns = f"/probe/{rid}/"
    resp = client.batch_create_memory_records(
        memoryId=cfg.memory_id,
        records=[{
            "requestIdentifier": rid,
            "namespaces": [ns],
            "content": {"text": "probe-no-strategy"},
            "metadata": {"trial": _avs("A")},
            "timestamp": datetime.now(timezone.utc),
        }],
    )
    record_id_a = resp["successfulRecords"][0]["memoryRecordId"]
    print(f"    record_id : {record_id_a}")
    print(f"    status    : {resp['successfulRecords'][0].get('status')}\n")

    # --- Trial B: write WITH memoryStrategyId pointing at SEMANTIC strategy ---
    sem_strategy = strategies.get("SEMANTIC")
    if sem_strategy:
        # Use the strategy's actual configured namespace (we can't substitute
        # template vars from the client side; the strategy was created with
        # /strategies/{memoryStrategyId}/actors/{actorId}/, so we substitute
        # ourselves).
        actor = "samir"
        target_ns = f"/strategies/{sem_strategy['strategyId']}/actors/{actor}/"
        print("[B] write record WITH memoryStrategyId on the SEMANTIC strategy")
        print(f"    target_ns : {target_ns}")
        rid_b = str(uuid4())
        resp_b = client.batch_create_memory_records(
            memoryId=cfg.memory_id,
            records=[{
                "requestIdentifier": rid_b,
                "namespaces": [target_ns],
                "memoryStrategyId": sem_strategy["strategyId"],
                "content": {"text": "probe-with-strategy"},
                "metadata": {"trial": _avs("B")},
                "timestamp": datetime.now(timezone.utc),
            }],
        )
        record_id_b = resp_b["successfulRecords"][0]["memoryRecordId"]
        print(f"    record_id : {record_id_b}")
        print(f"    status    : {resp_b['successfulRecords'][0].get('status')}\n")
    else:
        record_id_b = None

    # Wait a beat for any indexing.
    print("[*] sleeping 5s for indexing")
    import time
    time.sleep(5)
    print()

    # --- Look up by namespacePath and print actual stored namespace ---
    print("[C] list under namespacePath=/probe/  (trial A)")
    r = client.list_memory_records(
        memoryId=cfg.memory_id, namespacePath="/probe/", maxResults=10,
    )
    summaries = r.get("memoryRecordSummaries") or []
    print(f"    found     : {len(summaries)}")
    for s in summaries[:5]:
        print(f"      id={s.get('memoryRecordId')}  stored_namespaces={s.get('namespaces')}")
    print()

    if sem_strategy:
        print(f"[D] list under namespacePath=/strategies/{sem_strategy['strategyId']}/  (trial B)")
        r = client.list_memory_records(
            memoryId=cfg.memory_id,
            namespacePath=f"/strategies/{sem_strategy['strategyId']}/",
            maxResults=10,
        )
        summaries = r.get("memoryRecordSummaries") or []
        print(f"    found     : {len(summaries)}")
        for s in summaries[:5]:
            print(f"      id={s.get('memoryRecordId')}  stored_namespaces={s.get('namespaces')}")
        print()

    # --- Try GetMemoryRecord by ID for both ---
    print("[E] get_memory_record by ID")
    for label, rid in (("A", record_id_a), ("B", record_id_b)):
        if rid is None:
            continue
        try:
            got = client.get_memory_record(memoryId=cfg.memory_id, memoryRecordId=rid)
            mr = got.get("memoryRecord") or {}
            print(f"    [{label}] id={rid}")
            print(f"        namespaces : {mr.get('namespaces')}")
            print(f"        content    : {mr.get('content')}")
        except Exception as exc:
            print(f"    [{label}] id={rid} -> {type(exc).__name__}: {exc}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
