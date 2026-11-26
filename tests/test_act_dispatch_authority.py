"""A queue entry never authorizes an act independently of its transaction."""

import pytest

from vnflight.bridge import GameState


def accepted_act(state, nonce="old"):
    ok, message, _ = state.submit_command_with_ack({
        "name": "act", "nonce": nonce,
        "reset_generation": state.reset_generation,
        "args": {"label": "Stay"},
    })
    assert ok, message


def test_native_load_retires_leased_act_and_unblocks_next_command():
    state = GameState()
    accepted_act(state)
    assert state.consume_command()["nonce"] == "old"
    state.push_event({
        "type": "game_resumed", "reason": "load", "restore_id": "load-1",
    })
    assert state._act_transactions["old"]["transaction_state"] == "failed"
    assert state.submit_command({"name": "save", "nonce": "next", "args": {}})[0]
    assert state.consume_command()["nonce"] == "next"
    assert all(command.get("nonce") != "old" for command in state.pending_commands)


@pytest.mark.parametrize("status", ["failed", "applied", "settled"])
def test_terminal_or_applied_record_cannot_be_dispatched(status):
    state = GameState()
    accepted_act(state)
    state._act_transactions["old"]["transaction_state"] = status
    assert state.consume_command() is None
    assert state.pending_commands == []


def test_old_generation_cannot_be_dispatched():
    state = GameState()
    accepted_act(state)
    state.reset_generation += 1
    assert state.consume_command() is None
    assert state.pending_commands == []


def test_missing_record_cannot_authorize_an_act():
    state = GameState()
    state.pending_commands.append({"name": "act", "nonce": "orphan", "args": {}})
    assert state.consume_command() is None
    assert state.pending_commands == []


def test_unbound_act_from_an_older_journal_cannot_be_dispatched():
    state = GameState()
    accepted_act(state)
    state.pending_commands[0]["args"].pop("decision")
    assert state.consume_command() is None
    assert state.get_action_transaction("old")["transaction_state"] == "failed"
