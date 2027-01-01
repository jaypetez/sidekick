import json
from unittest.mock import MagicMock, patch

import mcp.types as types
import pytest

from sidekick import runtime_config
from sidekick.mcp_server import MCPServer


@patch("sidekick.mcp_server.Server")
def _make_server(mock_server_cls):
    """Create an MCPServer without starting a real MCP server."""
    server = MCPServer()
    return server


# -------------------------------------------------------------------
# _dispatch
# -------------------------------------------------------------------


def test_dispatch_unknown_tool():
    server = _make_server()
    result = server._dispatch("nonexistent_tool", {})
    assert result == {"error": "Unknown tool: nonexistent_tool"}


def test_dispatch_all_tools_registered():
    """Every advertised MCP tool name must resolve through _dispatch."""
    server = _make_server()
    expected_tools = [
        "list_events",
        "create_event",
        "update_event",
        "delete_event",
        "find_free_time",
        "list_task_lists",
        "list_tasks",
        "add_tasks",
        "complete_task",
        "delete_task",
        "clear_completed",
        "delete_task_list",
        "rename_task_list",
        "remember",
        "list_memories",
        "forget",
    ]
    for tool_name in expected_tools:
        handler = MagicMock(return_value={"ok": True})
        setattr(server, f"_{tool_name}", handler)

    for tool_name in expected_tools:
        result = server._dispatch(tool_name, {"test": True})
        assert result != {"error": f"Unknown tool: {tool_name}"}, f"{tool_name} not registered"


def test_timezone_passed_by_sidekick_wins_over_a_pending_change(monkeypatch):
    """This process can be restarted while a saved timezone waits for a full restart."""
    monkeypatch.setenv("TIMEZONE", "America/Chicago")
    runtime_config.set_value("TIMEZONE", "Europe/Paris")
    with patch("sidekick.mcp_server.Server"):
        assert MCPServer().timezone == "America/Chicago"
        monkeypatch.delenv("TIMEZONE")
        assert MCPServer().timezone == "Europe/Paris"


@pytest.mark.asyncio
async def test_tools_say_that_an_all_day_end_is_exclusive():
    server = MCPServer().server
    result = await server.request_handlers[types.ListToolsRequest](
        types.ListToolsRequest(method="tools/list")
    )
    tools = {t.name: t for t in result.root.tools}
    for name in ("create_event", "update_event"):
        end = tools[name].inputSchema["properties"]["end_datetime"]["description"]
        assert "day after" in end, name


def test_find_free_time_delegates_to_calendar():
    server = _make_server()
    server._calendar = MagicMock()
    server._calendar.find_free_time.return_value = {"free": []}

    result = server._dispatch("find_free_time", {"start_date": "2030-12-12"})

    server._calendar.find_free_time.assert_called_once_with({"start_date": "2030-12-12"})
    assert result == {"free": []}


@pytest.mark.asyncio
async def test_tool_error_is_redacted():
    """The result goes to the LLM and into the chat history."""
    server = MCPServer()
    handler = server.server.request_handlers[types.CallToolRequest]
    params = types.CallToolRequestParams(name="list_task_lists", arguments={})
    with patch.object(server, "_dispatch", side_effect=RuntimeError("Bearer FAKEVALUE")):
        result = await handler(types.CallToolRequest(method="tools/call", params=params))
    assert json.loads(result.root.content[0].text) == {"error": "Bearer [REDACTED]"}
