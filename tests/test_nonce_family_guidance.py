"""Wrong nonce families get a finite observation error, never another dispatch."""

import pytest

from session_fixtures import command_without_receipt
from test_command_eviction_http import CounterPeer
from test_command_recovery_contract_http import fresh
from test_input_retirement_http import bridge, shim
from vnflight.handlers import HandlerContext, handle_tool


@pytest.mark.parametrize("phase", ["queued", "dispatched", "completed", "receipt_only"])
def test_action_wait_recognizes_a_retained_command_nonce(bridge, phase, monkeypatch):
    peer = CounterPeer(bridge)
    original = fresh(peer)
    pending = command_without_receipt(original, "advance")
    nonce = pending["command_nonce"]
    if phase != "queued":
        assert shim(peer.client, "GET", "command")[1]["command"]["nonce"] == nonce
    if phase in {"completed", "receipt_only"}:
        assert shim(peer.client, "POST", "event", dict(
            type="command_result", command="advance", nonce=nonce, success=True))[0] == 200
    if phase == "receipt_only":
        with peer.state._lock:
            peer.state._recent_command_nonces.pop(nonce)
    observer = fresh(peer)
    monkeypatch.setattr(observer, "_post_continuation",
                        lambda *a, **kw: pytest.fail("A wrong-family wait submitted work"))
    before = list(peer.state.pending_commands)
    result = observer.wait(timeout=0, action_nonce=nonce)
    assert result.transaction["reason"] == "nonce_family_mismatch"
    assert result.transaction["command"] == "advance"
    assert not result.transaction["pending"]
    assert "command_nonce" in result.transaction["error"]
    assert list(peer.state.pending_commands) == before
    assert not peer.state._act_transactions
    code, reply = observer._get("/transaction", params={"action_nonce": "never-seen"})
    assert code == 404 and reply["error_reason"] == "unknown_action_nonce"


def test_handler_does_not_recommend_repeating_wrong_family_wait(bridge):
    peer = CounterPeer(bridge)
    client = fresh(peer)
    pending = command_without_receipt(client, "advance")
    result = handle_tool(HandlerContext(client), "wait", dict(
        timeout=0, action_nonce=pending["command_nonce"]))
    assert "command nonce" in str(result)
    assert "command_nonce" in str(result)
