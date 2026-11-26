"""Exercise the installed MCP SDK's validation before our argument filter."""
import asyncio

import pytest
from mcp.server.lowlevel import Server
from mcp import types

from vnflight import mcp
from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime


@pytest.mark.parametrize("name,arguments,accepted", [
    ("wait", {"timeout": 30.5}, True),
    ("wait", {"timeout": 0}, True),
    ("wait", {"timeout": -1}, False),
    ("wait", {"timeout": None}, False),
    ("act", {"target": "Leave", "wait": False}, True),
    ("act", {"target": "Leave", "wait": "false"}, False),
    ("act", {"target": "Leave", "wait": "maybe"}, False),
    ("act", {"target": "Leave", "wait": None}, False),
    ("act", {"target": "Leave", "action_nonce": None}, False),
    ("input_text", {"text": "Name", "timeout": .25}, True),
    ("input_text", {"text": "Name", "timeout": None}, False),
])
def test_sdk_validates_public_arguments_before_dispatch(name, arguments, accepted):
    server = Server("argument-contract")
    received = []

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=row["name"], inputSchema=row["parameters"])
                for row in mcp._TOOLS]

    @server.call_tool()
    async def call_tool(name, arguments):
        received.append(mcp.normalize_tool_arguments(arguments))
        return types.CallToolResult(content=[], isError=False)

    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments))
    result = asyncio.run(server.request_handlers[types.CallToolRequest](request)).root
    assert result.isError is not accepted
    assert received == ([arguments] if accepted else [])


@pytest.mark.parametrize("name,arguments", [
    ("act", {"target": "Leave"}),
    ("adjust", {"target": "Volume", "value": 5}),
    ("drag", {"source": "Key", "target": "Lock"}),
])
def test_mcp_action_timeout_names_refuse_before_dispatch(monkeypatch, name, arguments):
    result = _capture_tool_arguments(
        monkeypatch, mcp, name, dict(arguments, timeout=1), return_capture=True)
    assert "arguments" not in result
    assert result["result"].isError
    assert "result_timeout" in result["result"].content[0].text


def test_fractional_input_timeout_is_advertised_and_passed_through(monkeypatch):
    schema = next(row["parameters"] for row in mcp._TOOLS if row["name"] == "input_text")
    assert schema["properties"]["timeout"]["type"] == "number"
    received = _capture_tool_arguments(
        monkeypatch, mcp, "input_text", {"text": "Name", "timeout": .25})
    assert received["timeout"] == .25
