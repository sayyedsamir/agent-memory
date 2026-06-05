#!/usr/bin/env python
"""List all AgentCore Memory resources in the account, with strategies.

Usage:
    .venv/bin/python scripts/list_memories.py
    .venv/bin/python scripts/list_memories.py --region us-west-2
"""

from __future__ import annotations

import argparse
import sys

import boto3


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--region", default="us-west-2")
    args = parser.parse_args()

    control = boto3.client("bedrock-agentcore-control", region_name=args.region)

    summaries = control.list_memories().get("memorySummaries", []) or []
    if not summaries:
        print("(no memories in this account)")
        return 0

    for s in summaries:
        mid = s["id"]
        name = s.get("name", "?")
        status = s.get("status", "?")
        arn = s.get("arn", "?")
        print(f"\n{name}")
        print(f"  id      : {mid}")
        print(f"  status  : {status}")
        print(f"  arn     : {arn}")

        try:
            mem = control.get_memory(memoryId=mid)["memory"]
        except Exception as exc:  # pragma: no cover
            print(f"  (get_memory failed: {exc})")
            continue

        strategies = mem.get("strategies") or []
        if not strategies:
            print("  strategies: (none configured — extraction will not happen)")
            continue
        print("  strategies:")
        for st in strategies:
            print(
                f"    - {st.get('type'):20s} "
                f"{st.get('name'):24s} "
                f"{st.get('status')}"
            )

    return 0


if __name__ == "__main__":
    sys.exit(main())
