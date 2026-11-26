"""MCP launch tells the agent it replaces the game it is playing.

On a private bridge every MCP launch carries ``_stop_existing`` and starts the
child with ``--auto``. The description the agent reads must say both.
"""
from vnflight import mcp


def test_launch_description_names_the_pre_stop_and_auto_advance():
    tool = next(tool for tool in mcp._TOOLS if tool["name"] == "launch")
    text = tool["description"].lower()
    assert "stops the game this session is playing" in text
    assert "unsaved progress is lost" in text
    assert "auto-advance on" in text


def test_private_launch_policy_still_requests_the_pre_stop():
    prepared = mcp.apply_private_launch_policy("launch", {"game": "g"}, shared_bridge=False)
    assert prepared["_stop_existing"] is True
    assert "_stop_existing" not in mcp.apply_private_launch_policy("launch", {"game": "g"}, shared_bridge=True)
