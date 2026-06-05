#!/usr/bin/env python
"""Inspect a single AgentCore Memory by ID.

Usage:
    .venv/bin/python scripts/inspect_memory.py <memory-id>
    .venv/bin/python scripts/inspect_memory.py <memory-id> --region us-west-2
"""

from __future__ import annotations

import argparse
import json
import sys

import boto3


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("memory_id", help="e.g. agent_memory_e2e-YWdqI4FxMp")
    parser.add_argument("--region", default="us-west-2")
    args = parser.parse_args()

    control = boto3.client("bedrock-agentcore-control", region_name=args.region)
    try:
        response = control.get_memory(memoryId=args.memory_id)
    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    mem = response["memory"]
    print(f"name        : {mem.get('name')}")
    print(f"id          : {mem.get('id')}")
    print(f"arn         : {mem.get('arn')}")
    print(f"status      : {mem.get('status')}")
    print(f"created_at  : {mem.get('createdAt')}")
    print(f"updated_at  : {mem.get('updatedAt')}")
    print(f"event expiry: {mem.get('eventExpiryDuration')} days")

    strategies = mem.get("strategies") or []
    if not strategies:
        print("strategies  : (none — extraction will not happen)")
    else:
        print("strategies  :")
        for st in strategies:
            print(
                f"  - {st.get('type'):20s} "
                f"{st.get('name'):28s} "
                f"{st.get('status')}"
            )
            for ns in st.get("namespaces") or []:
                print(f"      namespace: {ns}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
