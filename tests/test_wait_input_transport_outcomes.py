"""Transport failure never becomes idle success or an unsent input replay."""
import threading
import urllib.error

import pytest

from session_fixtures import agent_sessions
from vnflight import call_scope, client as client_module, handlers
from vnflight.action_outcome import mcp_tool_failed
from vnflight.mcp import _mcp_result_text


@pytest.mark.parametrize("already_down", [False, True])
def test_wait_reports_dead_bridge_on_first_and_following_calls(agent_sessions, monkeypatch, already_down):
    client = agent_sessions[0].client
    client._consecutive_failures = client._DOWN_THRESHOLD - 1
    client._bridge_up = not already_down
    client._down_notified = already_down
    reads = []

    def unavailable(request, timeout):
        reads.append(request.full_url)
        raise urllib.error.URLError(ConnectionRefusedError("owned bridge is closed"))

    monkeypatch.setattr(client_module, "bridge_urlopen", unavailable)
    ctx = handlers.HandlerContext(client)
    for _ in range(2):
        result = handlers.handle_tool(ctx, "wait", {"timeout": 0})
        assert result["reason"] == "bridge_unavailable"
        assert result["ok"] is False
        assert mcp_tool_failed("wait", result)
        assert "bridge did not answer" in _mcp_result_text("wait", {}, result, "text").lower()
        assert not result.get("pending") and not result.get("buttons")
    assert not any("/pending" in url for url in reads)


def test_unsent_cancelled_input_allows_a_different_answer(agent_sessions, monkeypatch):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.set_pending_request(dict(type="input_request", id="name", prompt="Name?"))
    cancelled = threading.Event()
    original = client._post

    def cancel_before_send(path, body, **kwargs):
        if path == "/act":
            cancelled.set()
        return original(path, body, **kwargs)

    token = call_scope._CALL_CANCELLATION.set((cancelled, True))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(client, "_post", cancel_before_send)
            result = client.input_text("Alice", wait=False, timeout=2)
    finally:
        call_scope._CALL_CANCELLATION.reset(token)
    assert result["request_not_sent"] is True
    assert result["mutation_may_have_applied"] is False
    assert result["accepted"] is False and result["input_pending"] is False
    assert client._pending_input is None
    assert game.pending_action is None
    next_result = client.input_text("Bob", wait=False, timeout=2)
    assert next_result["accepted"] is True
    assert game.pending_action["text"] == "Bob"


def test_lost_input_reply_keeps_uncertainty_when_the_caller_cancels(agent_sessions, monkeypatch):
    fixture = agent_sessions[0]
    client = fixture.client
    game = fixture.server.slots.get(client.credential.binding.slot_id)
    game.set_pending_request(dict(type="input_request", id="name", prompt="Name?"))
    cancelled = threading.Event()
    original = client._post

    def lose_reply(path, body, **kwargs):
        answer = original(path, body, **kwargs)
        if path == "/act":
            assert answer[0] == 200
            cancelled.set()
            return 0, {"reason": "lost_reply"}
        return answer

    token = call_scope._CALL_CANCELLATION.set((cancelled, True))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(client, "_post", lose_reply)
            result = client.input_text("Alice", wait=False, timeout=2)
    finally:
        call_scope._CALL_CANCELLATION.reset(token)
    assert result["acceptance_unknown"] is True
    assert client._pending_input is not None
    assert game.pending_action["text"] == "Alice"
    assert client.input_text("Bob", wait=False, timeout=2)["reason"] == "input_in_progress"


@pytest.mark.parametrize("failures", [1, 2])
def test_short_wait_below_down_threshold_still_reports_dead_bridge(agent_sessions, monkeypatch, failures):
    """A wait ending after fewer than three failed requests probes /status."""
    client = agent_sessions[0].client
    client._consecutive_failures = failures
    client._bridge_up = True
    client._down_notified = False
    reads = []

    def unavailable(request, timeout):
        reads.append(request.full_url)
        raise urllib.error.URLError(ConnectionRefusedError("owned bridge is closed"))

    monkeypatch.setattr(client_module, "bridge_urlopen", unavailable)
    result = handlers.handle_tool(handlers.HandlerContext(client), "wait", {"timeout": 0})
    assert result["reason"] == "bridge_unavailable" and result["ok"] is False
    assert len(reads) >= client._DOWN_THRESHOLD - failures
