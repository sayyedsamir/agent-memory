"""Local SQLite spool + background drainer (slice 09, ADR-0004).

The hook write path appends two rows per fire (audit always, extraction when
the filter passes) and returns. A separate `agent-memory drainer` process
reads pending entries, batches them to AgentCore, acks on success, retries
with exponential backoff on failure, dead-letters after 24 h.

This package owns nothing but the durability machinery — synthesis and
filtering remain in `agent_memory.extraction`, redaction in
`agent_memory.redaction`, identity in `agent_memory.identity`. The spool is
a transport layer between the hook and AgentCore.
"""

from agent_memory.spool.store import (
    DeadLetterEntry,
    SpoolEntry,
    SpoolStats,
    SpoolStore,
    default_spool_path,
)

__all__ = [
    "DeadLetterEntry",
    "SpoolEntry",
    "SpoolStats",
    "SpoolStore",
    "default_spool_path",
]
