"""A queued act behind a command that never answers fails at its decision deadline.

consume_command once retired an expired act only at the
queue head. A save that never got its receipt stayed at the head, so the act
behind it stayed accepted forever and every later act was refused as
action_in_flight. The act now fails, unapplied, once its decision expires.
"""
import time

from vnflight.bridge import GameState


def test_an_act_behind_a_receiptless_command_expires_and_reopens_admission():
    state = GameState()
    assert state.submit_command({"name": "save", "nonce": "sv", "args": {}})[0]
    assert state.consume_command()["nonce"] == "sv"
    ok, _, ack = state.submit_command_with_ack({
        "name": "act", "nonce": "a1", "reset_generation": state.reset_generation,
        "args": {"label": "Stay"}, "decision_expires_at": time.time() + 600})
    assert ok and ack["transaction_state"] == "accepted"

    state._act_transactions["a1"]["decision_deadline"] = time.monotonic() - 1
    state._expire_stale_transactions_locked()

    record = state._act_transactions["a1"]
    assert record["transaction_state"] == "failed"
    assert record["reason"] == "decision_expired_before_dispatch"
    assert not record.get("dispatched") and record["outcome_unconfirmed"] is False
    assert [command["nonce"] for command in state.pending_commands] == ["sv"]
    ok, _, ack = state.submit_command_with_ack({
        "name": "act", "nonce": "a2", "reset_generation": state.reset_generation,
        "args": {"label": "Stay"}, "decision_expires_at": time.time() + 600})
    assert ok and ack["transaction_state"] == "accepted"


def test_an_act_before_its_deadline_keeps_waiting_behind_the_command():
    state = GameState()
    state.submit_command({"name": "save", "nonce": "sv", "args": {}})
    state.consume_command()
    state.submit_command_with_ack({
        "name": "act", "nonce": "a1", "reset_generation": state.reset_generation,
        "args": {"label": "Stay"}, "decision_expires_at": time.time() + 600})
    state._expire_stale_transactions_locked()
    assert state._act_transactions["a1"]["transaction_state"] == "accepted"
    assert [command["nonce"] for command in state.pending_commands] == ["sv", "a1"]


def test_an_overdue_act_at_the_head_is_retired_as_expired():
    # The head was once excluded from the sweep, then
    # retired as "timeline changed" (or never, without a shim poll).
    state = GameState()
    ok, _, ack = state.submit_command_with_ack({
        "name": "act", "nonce": "a1", "reset_generation": state.reset_generation,
        "args": {"label": "Stay"}, "decision_expires_at": time.time() + 600})
    assert ok
    state._act_transactions["a1"]["decision_deadline"] = time.monotonic() - 1
    state._expire_stale_transactions_locked()
    assert state._act_transactions["a1"]["reason"] == "decision_expired_before_dispatch"
    assert state.pending_commands == []


def test_an_act_without_an_expiry_still_gets_a_bounded_decision_age():
    # The decision age is bounded even when the act names no expiry.
    state = GameState()
    ok, _, _ = state.submit_command_with_ack({
        "name": "act", "nonce": "a1", "reset_generation": state.reset_generation, "args": {"label": "Stay"}})
    assert ok
    deadline = state._act_transactions["a1"]["decision_deadline"]
    assert deadline is not None and deadline - time.monotonic() <= GameState._QUEUED_COMMAND_MAX_AGE + 1


def test_generic_commands_behind_a_receiptless_head_expire_unapplied():
    # A save whose receipt never came once held every
    # later save/back/advance until the queue refused new work.
    state = GameState()
    assert state.submit_command({"name": "save", "nonce": "sv", "args": {}})[0]
    assert state.consume_command()["nonce"] == "sv"
    assert state.submit_command({"name": "advance", "nonce": "adv", "args": {}})[0]
    state._expire_stale_transactions_locked()
    assert [c["nonce"] for c in state.pending_commands] == ["sv", "adv"]  # Not yet overdue.
    state._recent_command_nonces["adv"]["queued_at"] -= GameState._QUEUED_COMMAND_MAX_AGE + 1
    state._expire_stale_transactions_locked()
    assert [c["nonce"] for c in state.pending_commands] == ["sv"]
    receipt = [row for row in state.transcript if row.get("nonce") == "adv"][-1]
    assert receipt["success"] is False and receipt["reason"] == "queue_expired_before_dispatch"
    assert receipt["mutation_may_have_applied"] is False and receipt["retry_safe"] is True

