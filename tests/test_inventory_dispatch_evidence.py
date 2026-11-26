"""A refused poll and a broken response carry different execution evidence."""
import threading
import pytest
from vnflight.bridge import GameState
from test_act_dispatch_authority import accepted_act


@pytest.mark.parametrize("kind", ["act", "save", "load", "advance"])
@pytest.mark.parametrize("previous_possible", [False, True])
@pytest.mark.parametrize("refused", [False, True])
def test_poll_refusal_only_retracts_its_own_first_dispatch(kind, previous_possible, refused):
    state = GameState()
    if kind == "act":
        accepted_act(state, "owned")
        record = state._act_transactions["owned"]
    else:
        assert state.submit_command(dict(name=kind, nonce="owned",
            instance_id=state.instance_id, reset_generation=state.reset_generation,
            args={"slot": "1-owned"} if kind == "load" else {}))[0]
        record = state._recent_command_nonces["owned"]
    assert state.consume_command()["nonce"] == "owned"
    if previous_possible:
        state.release_undelivered_dispatch("owned", record["reserved_at"])  # Socket loss: uncertain.
        assert state.consume_command()["nonce"] == "owned"
    lease = record["reserved_at"]
    state.release_undelivered_dispatch("owned", lease, proved_not_delivered=refused)
    assert record["dispatched"] is (previous_possible or not refused)
    if kind == "act":
        state.reset()
        result = state.get_action_transaction("owned")
        assert bool(result.get("outcome_unconfirmed")) is (previous_possible or not refused)


def test_obsolete_poll_refusal_cannot_retract_a_new_lease():
    state = GameState()
    accepted_act(state, "owned")
    state.consume_command()
    record = state._act_transactions["owned"]
    old = record["reserved_at"]
    state.release_undelivered_dispatch("owned", old)
    state.consume_command()
    state.release_undelivered_dispatch("owned", old, proved_not_delivered=True)
    assert record["dispatched"]


def test_status_queue_view_is_read_under_the_slot_lock():
    state = GameState()
    entered, result = threading.Event(), []
    def read():
        entered.set()
        result.append(state.pending_command)
    with state._lock:
        state.pending_commands.append(dict(name="save"))
        worker = threading.Thread(target=read)
        worker.start()
        assert entered.wait(1)
        state.pending_commands.clear()
    worker.join(2)
    assert not worker.is_alive() and result == [None]
