"""Queue ordering, late completions and lost load responses."""
import time
from unittest.mock import patch

import pytest

from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_tool


@pytest.fixture
def state(tmp_path):
    state = GameState(str(tmp_path))
    yield state
    state._close_log()
    state._durability.close()


def submit(state, name, nonce):
    cmd = dict(name=name, nonce=nonce, args={}, instance_id=state.instance_id,
               reset_generation=state.reset_generation, command_replay_epoch=state._command_replay_epoch)
    assert state.submit_command_with_ack(cmd)[0]
    return cmd


def finish(state, cmd, pending=False):
    state.push_event(dict(type="command_result", command=cmd["name"], nonce=cmd["nonce"],
                          success=True, execution_pending=pending))


@pytest.mark.parametrize("sweep,age", [(True, 301), (False, 301), (False, 299)])
def test_follower_expiry_survives_promotion(state, sweep, age):
    with patch('vnflight.bridge.time.monotonic', return_value=2000) as clock:
        first = submit(state, "progress", "head")
        assert state.consume_command() == first
        second = submit(state, "advance", "follower")
        clock.return_value += age
        if sweep:
            assert state.consume_command() == first
        finish(state, first)
        returned = state.consume_command()
        if age >= 300:
            assert returned is None
            receipt = state.observe_command_result(dict(name="advance", nonce="follower"))[2]
            assert receipt["command_result"]["reason"] == "queue_expired_before_dispatch"
        else:
            assert returned == second


@pytest.mark.parametrize("churn,boundary", [(64, True), (65, True), (65, False)])
def test_native_completion_can_correct_a_retired_deferred_command(state, churn, boundary):
    first = submit(state, "inventory_scan", "original")
    assert state.consume_command() == first
    finish(state, first, pending=True)
    for i in range(churn):
        other = submit(state, "progress", str(i))
        assert state.consume_command() == other
        finish(state, other)
    query = dict(name="inventory_scan", nonce="original")
    assert state.observe_command_result(query)[2]["command_result"]["execution_pending"]
    if boundary:
        state.push_event(dict(type="game_resumed", reason="rollback"))
        assert state.observe_command_result(query)[2]["command_result"]["outcome_unconfirmed"]
    seq = state.event_counter
    finish(state, first)
    receipt = state.observe_command_result(query)[2]["command_result"]
    assert receipt["success"] and not receipt.get("execution_pending")
    assert state.event_counter == seq + 1


@pytest.mark.parametrize("event,fetch,lose_ack", [
    (dict(type="left_to_title"), True, False),
    (dict(type="left_to_title"), False, False),
    (dict(type="game_resumed", reason="rollback"), True, False),
    (dict(type="game_resumed", reason="rollback"), True, True),
    (dict(type="left_to_title"), True, True),
])
def test_load_recovery_after_timeline_exit(state, event, fetch, lose_ack):
    state.push_event(dict(type="narration", text="Original"))
    client = BridgeClient('http://127.0.0.1:1')
    submits = []

    def get(path, params=None, **kw):
        assert path == "/state"
        return 200, state.get_state(since=int((params or {}).get("since", 0)))

    def post(path, body, **kw):
        assert path == "/command"
        submits.append(body["nonce"])
        ok, msg, ack = state.submit_command_with_ack(body)
        if len(submits) == 1:
            assert ok
            if fetch:
                assert state.consume_command() == body
            state.push_event(event)
            assert not state.pending_commands
            if lose_ack:
                return 0, dict(error="simulated lost ack")
        return (200 if ok else 400), dict(ack, message=msg)

    client._get = get
    client._post = post
    ctx = HandlerContext(client)

    def call(**kw):
        return handle_tool(ctx, 'load', dict(kw, _transport_deadline=time.monotonic() + 1))

    result = call(slot="1-owned")
    if lose_ack:
        result = call(command_nonce=submits[0])
    assert result["reason"] == ("load_superseded" if fetch else "load_superseded_before_dispatch")
    assert client._pending_load is None
    assert len(set(submits)) == 1


@pytest.mark.parametrize("handoff", [False, True])
def test_title_boundary_survives_reset_but_yields_to_a_real_load_result(state, handoff):
    cmd = submit(state, "load", "dispatched")
    assert state.consume_command() == cmd
    if handoff:
        finish(state, cmd, pending=True)
        assert not state.pending_commands
    state.push_event(dict(type="left_to_title"))
    assert state.reset()
    records = state.get_state()["restoration_invalidations"]
    assert any(r["command_nonce"] == "dispatched" and r["dispatch_started"] for r in records)
    state.push_event(dict(type="command_result", command="load", nonce="dispatched",
                          success=False, reason="load_declined", error="Declined"))
    assert not any(r["command_nonce"] == "dispatched"
                   for r in state.get_state()["restoration_invalidations"])
