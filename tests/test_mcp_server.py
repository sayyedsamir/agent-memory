"""Slice 10 — MCP server transport / dispatch.

These tests cover the thin shim between the MCP `Server` and the toolset.
End-to-end protocol-level testing belongs in the slice-14 e2e harness.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from agent_memory.mcp_server import _TOOL_DEFINITIONS
from agent_memory.mcp_toolset import AgentMemoryToolset, PinResult, dispatch_tool


@pytest.fixture
def toolset() -> MagicMock:
    """A pure mock toolset; we only verify dispatch wiring here."""
    ts = MagicMock(spec=AgentMemoryToolset)
    return ts


# --- tool definitions -----------------------------------------------------


def test_exactly_five_tools_are_exposed() -> None:
    names = [t.name for t in _TOOL_DEFINITIONS]
    assert names == [
        "search_memory",
        "pin_memory",
        "update_memory",
        "delete_memory",
        "profile_summary",
    ]


def test_every_tool_has_input_schema() -> None:
    for tool in _TOOL_DEFINITIONS:
        assert tool.inputSchema is not None
        assert tool.inputSchema["type"] == "object"


def test_search_memory_schema_requires_query() -> None:
    [search] = [t for t in _TOOL_DEFINITIONS if t.name == "search_memory"]
    assert "query" in search.inputSchema["required"]


def test_pin_memory_scope_enum_constrains_values() -> None:
    [pin] = [t for t in _TOOL_DEFINITIONS if t.name == "pin_memory"]
    assert pin.inputSchema["properties"]["scope"]["enum"] == ["actor", "project"]


# --- dispatch -------------------------------------------------------------


def test_dispatch_search_memory_passes_args(toolset: MagicMock) -> None:
    toolset.search_memory.return_value = []
    dispatch_tool(toolset, "search_memory", {"query": "hi", "top_k": 7})
    toolset.search_memory.assert_called_once_with(query="hi", top_k=7, filters=None)


def test_dispatch_search_memory_default_top_k(toolset: MagicMock) -> None:
    toolset.search_memory.return_value = []
    dispatch_tool(toolset, "search_memory", {"query": "hi"})
    toolset.search_memory.assert_called_once_with(query="hi", top_k=5, filters=None)


def test_dispatch_pin_memory_returns_id_and_namespace(toolset: MagicMock) -> None:
    toolset.pin_memory.return_value = PinResult(memory_id="rec-1", namespace="/pins/...")
    result = dispatch_tool(toolset, "pin_memory", {"content": "hi", "tags": ["pref"], "scope": "actor"})
    assert result == {"memory_id": "rec-1", "namespace": "/pins/..."}
    toolset.pin_memory.assert_called_once_with(content="hi", tags=["pref"], scope="actor")


def test_dispatch_pin_memory_default_scope(toolset: MagicMock) -> None:
    toolset.pin_memory.return_value = PinResult(memory_id="r", namespace="/n/")
    dispatch_tool(toolset, "pin_memory", {"content": "hi"})
    toolset.pin_memory.assert_called_once_with(content="hi", tags=None, scope="actor")


def test_dispatch_update_memory_returns_updated_marker(toolset: MagicMock) -> None:
    result = dispatch_tool(toolset, "update_memory", {"memory_id": "rec-1", "content": "new"})
    assert result == {"updated": True}
    toolset.update_memory.assert_called_once_with(
        memory_id="rec-1", content="new", tags=None,
    )


def test_dispatch_delete_memory_returns_deleted_marker(toolset: MagicMock) -> None:
    result = dispatch_tool(toolset, "delete_memory", {"memory_id": "rec-bye"})
    assert result == {"deleted": True}
    toolset.delete_memory.assert_called_once_with(memory_id="rec-bye")


def test_dispatch_profile_summary_no_args(toolset: MagicMock) -> None:
    toolset.profile_summary.return_value = [{"memory_id": "p1", "text": "..."}]
    result = dispatch_tool(toolset, "profile_summary", {})
    assert result == [{"memory_id": "p1", "text": "..."}]
    toolset.profile_summary.assert_called_once_with()


def test_dispatch_unknown_tool_raises_value_error(toolset: MagicMock) -> None:
    with pytest.raises(ValueError, match="unknown tool"):
        dispatch_tool(toolset, "frobnicate", {})


# --- build_server smoke ---------------------------------------------------


def test_build_server_returns_a_configured_mcp_server(toolset: MagicMock) -> None:
    """End-to-end stdio is exercised in slice 14. Here we just confirm the
    server object constructs and accepts the toolset closure."""
    from agent_memory.mcp_server import SERVER_NAME, build_server

    server = build_server(toolset)
    assert server.name == SERVER_NAME
