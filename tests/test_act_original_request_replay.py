"""Nonce recovery observes the original occurrence before looking at a new menu."""
import copy
import time

import pytest

from test_presented_label_followups import context, menu
from test_session_runtime import running_bridge
from vnflight import handlers
from vnflight.bridge import GameState
from vnflight.action_outcome import action_request_fingerprint


@pytest.mark.parametrize("target", ["1", "Go left", "Go le"])
@pytest.mark.parametrize("wait", [False, True])
@pytest.mark.parametrize("lost_reply", [False, True])
def test_retained_act_is_recovered_before_current_target_resolution(
        running_bridge, monkeypatch, target, wait, lost_reply):
    state, ctx = context(running_bridge)
    menu(state, "first", ["Go left", "Stay"])
    handlers.handle_tool(ctx, "state", {})
    result = handlers.handle_tool(ctx, "act", dict(target=target, action_nonce="once", wait=False))
    assert result.get("ok"), result
    command = state.consume_command()
    assert command["nonce"] == "once" and command["args"]["id"] == "choice:1"
    fingerprint = action_request_fingerprint(target)
    assert command["request_fingerprint"] == fingerprint
    state.push_event(dict(type="command_result", command="act", nonce="once", success=True,
                         label="Go left", resolved_as="choice", execution_applied=True,
                         request_fingerprint="f" * 64))  # A shim receipt cannot alter admission identity.
    # Settlement is covered separately; set a terminal fixture and exercise
    # its actual durable snapshot, HTTP read, handler and acknowledgement.
    with state._lock:
        record = state._act_transactions["once"]
        state._settle_transaction_locked(record)
        snapshot = copy.deepcopy(record)
    assert state._persist_transaction_snapshot(snapshot)
    state.push_event(dict(type="choice_resolved", request_id="first"))
    menu(state, "second", ["Go left forever", "Stay instead"])
    if lost_reply:
        ctx.client._uncertain_act_commands["once"] = ctx.client._accepted_act_commands.pop("once")
    else:
        ctx.client._retire_auto_action_nonce("once", "settled")
    for name in ("_read_pre_act_surface", "_resolve_act_target", "_drain_previous_action_before_act"):
        monkeypatch.setattr(handlers, name, lambda *a: pytest.fail("Re-resolved a retained act"))
    started = time.monotonic()
    replay = handlers.handle_tool(ctx, "act", dict(target=target, action_nonce="once", wait=wait,
                                                  result_timeout=2))
    assert replay["deduplicated"] is True, replay
    assert replay["transaction_state"] == "settled", replay
    assert replay.get("execution_applied", (replay.get("transaction") or {}).get("execution_applied")) is True
    assert time.monotonic() - started < 3
    assert state.consume_command() is None and len(state._act_transactions) == 1
    assert state.get_action_transaction("once")["request_fingerprint"] == fingerprint
    # The identity survives the fully-drained tombstone, not just a hot record.
    with state._lock:
        record["drain_index"] = state._transaction_event_total(record)
        state._compact_transaction_locked(record)
        assert record["request_fingerprint"] == fingerprint
        compacted = copy.deepcopy(record)
    if target == "1" and not wait and not lost_reply:
        assert state._persist_transaction_snapshot(compacted)
        recovered = GameState()
        recovered._transaction_log_path = state._transaction_log_path
        try:
            recovered._load_transaction_journal()
            assert recovered.get_action_transaction("once")["request_fingerprint"] == fingerprint
        finally:
            recovered._durability.close()


@pytest.mark.parametrize("change", [
    {"target": "Stay"}, {"target": "2"}, {"target": "choice:1"},
])
def test_changed_selector_never_borrows_a_previous_success(running_bridge, change):
    state, ctx = context(running_bridge)
    menu(state, "first", ["Go left", "Stay"])
    handlers.handle_tool(ctx, "state", {})
    assert handlers.handle_tool(ctx, "act", dict(target="1", action_nonce="once", wait=False)).get("ok")
    assert state.consume_command()["nonce"] == "once"
    result = handlers.handle_tool(ctx, "act", dict(action_nonce="once", wait=False, **change))
    assert result["reason"] == "nonce_payload_mismatch", result
    assert not result.get("success") and state.consume_command() is None


def test_request_identity_separates_operation_adjustment_and_drag_destination():
    first = action_request_fingerprint("Power", "adjust", value=1)
    assert first == action_request_fingerprint("Power", "adjust", value=1.0)
    assert first != action_request_fingerprint("Power", "adjust", value=2)
    assert action_request_fingerprint("Power", "adjust", value=2 ** 53) != (
        action_request_fingerprint("Power", "adjust", value=2 ** 53 + 1))
    assert first != action_request_fingerprint("Power")
    assert action_request_fingerprint("Gem", "drag", drop_target="Box") != (
        action_request_fingerprint("Gem", "drag", drop_target="Hole"))
