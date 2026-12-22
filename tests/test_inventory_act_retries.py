"""An observation timeout never authorizes another input."""
import pytest

from vnflight import handlers
from test_handlers import ScriptedBridgeClient
from vnflight import format as vnflight_format


def button_client(transaction):
    rows = [dict(id="bell", index=1, source="button", type="button",
                 display_label="Ring bell", screen="shop")]
    client = ScriptedBridgeClient(state={
        "status": "running", "game_state": {
            "interactions": rows, "screen_buttons": rows, "choices": []},
    })
    client._track_action_nonce("first", 1)
    client.set_transaction(dict(action_nonce="first", action_id=1, events=[],
                                **transaction), nonce="first")
    return client


@pytest.mark.parametrize("state", ["accepted", "applied", "acceptance_unknown"])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_empty_pending_receipt_does_not_admit_a_second_click(state, fmt, monkeypatch, simulated_host_time):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    client = button_client(dict(transaction_state=state, pending=True))
    ctx = handlers.HandlerContext(client=client)
    handlers.handle_tool(ctx, "state", {"format": fmt})
    result = handlers.handle_tool(ctx, "act", {
        # Leave time after the three-second drain to submit a duplicate.
        # Exhausting the whole call budget would mask this regression.
        "target": "Ring bell", "wait": False, "result_timeout": 5, "format": fmt})
    assert result["_act_not_submitted"] is True
    if state != "acceptance_unknown":
        assert result["reason"] == "previous_action_pending"
    else:
        assert "unconfirmed" in result["error"]
    guidance = result.get("error", "") + result.get("warning", "")
    assert "first" in guidance and "wait(" in guidance
    assert not client.http_posts
    assert "first" in client._active_action_nonces


@pytest.mark.parametrize("released", [
    dict(transaction_state="settled", pending=False),
    dict(transaction_state="applied", pending=True, admission_open=True),
])
def test_finished_or_explicitly_released_empty_receipt_allows_another_click(released):
    client = button_client(released)
    ctx = handlers.HandlerContext(client=client)
    handlers.handle_tool(ctx, "state", {})
    result = handlers.handle_tool(ctx, "act", {
        "target": "Ring bell", "wait": False, "result_timeout": 2})
    assert not result.get("_act_not_submitted"), result
    commands = [body for path, body in client.http_posts if path == "/command"]
    assert len(commands) == 1
    assert commands[0]["nonce"] != "first"


def _drain(clock, monkeypatch, budget, settle_after):
    from types import SimpleNamespace
    reads = []
    def wait(ctx, params):
        reads.append(params["_result_deadline"] - clock.monotonic())
        if len(reads) >= settle_after:
            return {"transaction": {"transaction_state": "settled"}}
        clock.sleep(0.05)
        return {"transaction": {"transaction_state": "applied"}}
    monkeypatch.setattr(handlers, "handle_wait", wait)
    client = SimpleNamespace(_next_auto_action_nonce=lambda: "first", _active_action_nonces=())
    call = SimpleNamespace(params={}, act_deadline=clock.monotonic() + budget)
    started = clock.monotonic()
    result = handlers._drain_previous_action_before_act(
        SimpleNamespace(client=client, output_format="text"), call)
    return result, reads, clock.monotonic() - started


def test_silent_pending_predecessor_gets_further_reads_then_the_act_proceeds(monkeypatch, simulated_host_time):
    # Echoes: the predecessor settled a moment after one 3 s read, so a
    # ready menu was refused as "has not finished".
    result, reads, _ = _drain(simulated_host_time, monkeypatch, 60.0, settle_after=3)
    assert result is None and len(reads) == 3
    assert all(r <= 3.05 for r in reads), reads  # streaming story still returns promptly


def test_silent_pending_predecessor_is_refused_when_budget_runs_short(monkeypatch, simulated_host_time):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    result, reads, elapsed = _drain(simulated_host_time, monkeypatch, 5.0, settle_after=10 ** 6)
    assert result["reason"] == "previous_action_pending" and "wait(action_nonce=" in result["error"]
    assert 2.5 < elapsed < 3.6, elapsed  # 5 s budget keeps 2 s to submit
