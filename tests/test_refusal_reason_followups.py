"""Frontend failure labels name the failed operation, not a guessed game event."""
import json

import pytest

from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime
from vnflight import mcp
from vnflight.client import BridgeClient
from vnflight.presentation_lane import _presentation_call_busy_result


@pytest.mark.parametrize("tool", ["act", "wait", "state", "save", "saves", "back", "command"])
def test_busy_lane_is_a_tool_failure_for_each_family(monkeypatch, tool):
    args = {"target": "Owned"} if tool == "act" else ({"name": "inspect"} if tool == "command" else {})
    captured = _capture_tool_arguments(monkeypatch, mcp, tool, args, capabilities="all",
        before_calls=[("set_format", {"format": "json"})],
        on_dispatch=lambda *_: _presentation_call_busy_result(), return_capture=True)
    assert captured["result"].isError is True
    body = json.loads(captured["result"].content[0].text)
    assert body["reason"] == "presentation_call_in_flight"
    assert "Retry after it returns" in body["error"]


@pytest.mark.parametrize("value", ["\ud800", float("nan"), object()])
def test_local_encoding_refusal_has_a_stable_reason_without_sending(monkeypatch, value):
    from vnflight import client as module
    monkeypatch.setattr(module, "bridge_urlopen", lambda *a, **kw: pytest.fail("invalid JSON was sent"))
    client = BridgeClient()
    code, body = client._post("/command", {"name": "act", "args": {"label": value}})
    assert code == 400 and body["reason"] == "invalid_payload"
    assert body["not_applied"] and not body["retryable"]
