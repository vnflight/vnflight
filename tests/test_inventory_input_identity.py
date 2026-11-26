"""Fresh input is never answered by an unrelated historical request."""
import copy

import pytest

from test_input_delivery_client import wire, resolve
from vnflight import handlers
from vnflight.action_outcome import mcp_tool_failed


@pytest.mark.parametrize("stale", ["name", "old-choice", None])
@pytest.mark.parametrize("text", ["Alex", "different"])
def test_no_prompt_refuses_without_reading_an_old_input(wire, stale, text, monkeypatch):
    client, state, receipt, posts, now = wire
    client.last_request_id = stale
    state["pending_request"] = {}
    resolve(receipt)
    original = client._get
    def get(path, **kwargs):
        assert path != "/input-result", "A fresh input must not borrow an old receipt"
        return original(path, **kwargs)
    monkeypatch.setattr(client, "_get", get)
    result = client.input_text(text)
    assert result["reason"] == "input_not_requested"
    assert result["confirmed"] is False and result["execution_applied"] is False
    assert posts == []


def test_fresh_prompt_wins_over_stale_choice_id(wire):
    client, state, receipt, posts, now = wire
    client.last_request_id = "old-choice"
    result = client.input_text("Alex", wait=False)
    assert result["accepted"] and result["input_pending"]
    assert posts[0]["request_id"] == "name"


def test_saved_continuation_stays_pinned_when_last_seen_request_changes(wire):
    client, state, receipt, posts, now = wire
    client.input_text("Alex", wait=False)
    client.last_request_id = "different-observation"
    state["pending_request"] = {}
    resolve(receipt)
    result = client.input_text("Alex")
    assert result["confirmed"] and result["request_id"] == "name"
    assert len(posts) == 1


def test_explicit_input_identity_can_observe_its_historical_result(wire):
    client, state, receipt, posts, now = wire
    client.input_text("Alex", wait=False)
    resolve(receipt)
    assert client.input_text("Alex")["confirmed"]
    state["pending_request"] = {}
    result = client.input_text("Alex", request_id="name")
    assert result["confirmed"] and result["_input_outcome_replayed"]
    assert len(posts) == 1


def test_confirmed_input_followup_failure_is_not_an_input_failure(wire, monkeypatch):
    client, state, receipt, posts, now = wire
    client.input_text("Alex", wait=False)
    resolve(receipt)
    monkeypatch.setattr(handlers, "_run_after_input_text_hook", lambda *a, **kw: None)
    monkeypatch.setattr(handlers, "handle_wait", lambda *a, **kw:
                        dict(error="state read failed", _state_unavailable=True))
    result = handlers.handle_tool(handlers.HandlerContext(client), "input_text",
                                  {"text": "Alex"})
    assert result["confirmed"] and result["action_outcome"] == "applied"
    assert result["wait"]["_state_unavailable"]
    assert mcp_tool_failed("input_text", result) is False
    assert mcp_tool_failed("state", result["wait"]) is True
