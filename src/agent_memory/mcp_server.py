"""stdio MCP server exposing the five agent-driven memory tools.

The transport layer is deliberately thin — every tool call delegates to a
method on `AgentMemoryToolset`. That keeps tool semantics testable without
having to spin up an MCP client/server pair.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from agent_memory.backend.agentcore import AgentCoreClient
from agent_memory.config import load_config
from agent_memory.mcp_toolset import AgentMemoryToolset


log = logging.getLogger(__name__)


SERVER_NAME = "agent-memory"
SERVER_VERSION = "0.1.0"


# Tool input schemas (JSON Schema). Kept small and explicit; `mcp` exposes
# `inputSchema` to clients so the agent's LLM sees parameter names + types.

_TOOL_DEFINITIONS: list[Tool] = [
    Tool(
        name="search_memory",
        description=(
            "Semantic-search the actor + project's long-term memory. Returns "
            "up to `top_k` matching records. Useful when you remember "
            "discussing something and want the prior context."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text query."},
                "top_k": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
                "filters": {"type": "object", "additionalProperties": True},
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="pin_memory",
        description=(
            "Persist a specific insight as a long-term memory. Use when the "
            "user states a preference or convention you should remember "
            "across sessions, and the autoextraction pipeline hasn't already "
            "captured it."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "scope": {
                    "type": "string",
                    "enum": ["actor", "project"],
                    "default": "actor",
                    "description": (
                        "`actor` for cross-project preferences; `project` for "
                        "facts specific to this codebase."
                    ),
                },
            },
            "required": ["content"],
        },
    ),
    Tool(
        name="update_memory",
        description="Modify an existing memory record's content and/or tags.",
        inputSchema={
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "content": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["memory_id"],
        },
    ),
    Tool(
        name="delete_memory",
        description=(
            "Remove a memory record. Use sparingly: prefer update_memory for "
            "stale information so audit history is preserved."
        ),
        inputSchema={
            "type": "object",
            "properties": {"memory_id": {"type": "string"}},
            "required": ["memory_id"],
        },
    ),
    Tool(
        name="profile_summary",
        description=(
            "Return the actor's stable preferences (the same content that's "
            "auto-injected at SessionStart). Useful when introducing yourself "
            "or sanity-checking what the agent already knows about the user."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
]


def build_server(toolset: AgentMemoryToolset) -> Server:
    """Construct an `mcp.Server` wired to the given toolset.

    Tests instantiate a server with a stub toolset; production calls
    `agent-memory mcp-server`, which builds the toolset from `load_config()`.
    """
    server: Server = Server(SERVER_NAME, version=SERVER_VERSION)

    @server.list_tools()
    async def _list_tools() -> list[Tool]:
        return list(_TOOL_DEFINITIONS)

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        try:
            result = _dispatch(toolset, name, arguments or {})
        except ValueError as exc:
            return [TextContent(type="text", text=f"error: {exc}")]
        except Exception as exc:  # pragma: no cover - surfaces upstream
            log.exception("agent-memory mcp tool %s raised", name)
            return [TextContent(type="text", text=f"error: {exc!r}")]
        return [TextContent(type="text", text=json.dumps(result, default=str))]

    return server


def _dispatch(
    toolset: AgentMemoryToolset, name: str, args: dict[str, Any]
) -> Any:
    if name == "search_memory":
        return toolset.search_memory(
            query=args.get("query", ""),
            top_k=int(args.get("top_k", 5)),
            filters=args.get("filters"),
        )
    if name == "pin_memory":
        result = toolset.pin_memory(
            content=args.get("content", ""),
            tags=args.get("tags"),
            scope=args.get("scope", "actor"),
        )
        return {"memory_id": result.memory_id, "namespace": result.namespace}
    if name == "update_memory":
        toolset.update_memory(
            memory_id=args.get("memory_id", ""),
            content=args.get("content"),
            tags=args.get("tags"),
        )
        return {"updated": True}
    if name == "delete_memory":
        toolset.delete_memory(memory_id=args.get("memory_id", ""))
        return {"deleted": True}
    if name == "profile_summary":
        return toolset.profile_summary()
    raise ValueError(f"unknown tool: {name}")


async def _serve() -> None:
    config = load_config()
    client = AgentCoreClient(config)
    toolset = AgentMemoryToolset(config=config, client=client)
    server = build_server(toolset)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


def run() -> int:
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass
    return 0
