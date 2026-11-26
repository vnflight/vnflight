"""Native input completion, not HTTP consumption, owns input settlement."""
import pytest

from vnflight.bridge import GameState


def input_state():
    state = GameState()
    state.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
    action = {"type": "input", "request_id": "name", "text": "Alex",
              "instance_id": state.instance_id, "reset_generation": state.reset_generation}
    return state, action


def test_modal_block_reports_pending_delivery_then_native_completion():
    state, action = input_state()
    assert state.submit_action(action)[0]
    delivery = state.consume_action("name")
    event = dict(type="input_blocked", request_id="name",
                 input_nonce=delivery["input_nonce"], reason="Dismiss KIT first")
    state.push_event(dict(event, input_nonce="stale"))
    assert "blocked" not in state.get_input_result("name")
    state.push_event(event)
    result = state.get_input_result("name")
    assert result["status"] == "pending" and result["blocked"] == "Dismiss KIT first"
    assert state.consume_action("name") == delivery
    state.push_event(dict(type="input_resolved", request_id="name",
                         input_nonce=delivery["input_nonce"], success=True,
                         value="Alex", resolved_by="external"))
    assert state.get_input_result("name")["success"]
    assert "blocked" not in state.get_input_result("name")
    assert state.consume_action("name") is None


def test_lost_action_response_redelivers_until_correlated_native_return():
    state, action = input_state()
    assert state.get_input_result("name")["status"] == "available"
    assert state.submit_action(action)[0]
    first = state.consume_action("name")  # pretend response was lost
    assert state.consume_action("name") == first
    assert state.get_input_result("name")["status"] == "pending"
    assert not state.get_input_result("name")["success"]
    assert state.submit_action(dict(action))[0]
    assert not state.submit_action(dict(action, text="Other"))[0]
    outcome = {"type": "input_resolved", "request_id": "name",
               "input_nonce": first["input_nonce"], "success": True,
               "value": "ALEX", "resolved_by": "external"}
    state.push_event(dict(outcome, input_nonce="wrong"))
    assert state.consume_action("name") == first
    state.push_event(outcome)
    assert state.consume_action("name") is None
    result = state.get_input_result("name")
    assert result["success"] and result["status"] == "resolved"
    assert result["submitted_text"] == "Alex" and result["value"] == "ALEX"
    count = state.event_counter
    state.push_event(dict(outcome))
    assert state.event_counter == count
    assert state.submit_action(dict(action))[0]
    assert state.consume_action("name") is None


@pytest.mark.parametrize("edge", ["reset", "game_started", "game_resumed", "replacement"])
def test_superseded_input_never_reenters_new_timeline(edge):
    state, action = input_state()
    assert state.submit_action(action)[0]
    delivered = state.consume_action("name")
    if edge == "reset":
        state.reset()
    elif edge == "replacement":
        state.set_pending_request({"type": "input_request", "id": "next"})
    else:
        state.push_event({"type": edge, "reason": "rollback"})
    result = state.get_input_result("name")
    assert result["status"] == "superseded" and not result["success"]
    assert state.submit_action(dict(action))[0]
    assert state.consume_action("name") is None
    state.push_event({"type": "input_resolved", "request_id": "name",
                      "input_nonce": delivered["input_nonce"], "success": True,
                      "value": "Alex", "resolved_by": "external"})
    assert state.get_input_result("name")["status"] == "superseded"


def test_native_cancel_and_human_input_are_distinct_from_submitted_success():
    state, action = input_state()
    assert state.submit_action(action)[0]
    state.push_event({"type": "input_resolved", "request_id": "name",
                      "input_nonce": action["input_nonce"], "success": False,
                      "reason": "context_abandoned", "resolved_by": "external"})
    assert state.get_input_result("name")["status"] == "cancelled"
    assert state.pending_request is None
    assert state.consume_action() is None
    state.set_pending_request({"type": "input_request", "id": "human"})
    state.push_event({"type": "input_resolved", "request_id": "human", "success": True,
                      "value": "Sam", "resolved_by": "user"})
    assert state.get_input_result("human")["submitted_text"] is None
    assert not state.submit_action(dict(action, request_id="human", text="Sam"))[0]


def test_input_requires_current_atomic_identity_pins_and_bounded_outcomes():
    state, action = input_state()
    assert not state.submit_action(dict(action, instance_id="old"))[0]
    assert not state.submit_action(dict(action, reset_generation=-1))[0]
    for i in range(270):
        request_id = str(i)
        state.set_pending_request({"type": "input_request", "id": request_id})
        state.push_event({"type": "input_resolved", "request_id": request_id,
                          "success": True, "value": "x", "resolved_by": "user"})
    assert len(state._input_results) == 256
    assert state.get_input_result("0")["status"] == "unknown"
    assert state.get_input_result("269")["status"] == "resolved"


def test_native_user_can_resolve_before_accepted_action_is_fetched():
    state, action = input_state()
    assert state.submit_action(action)[0]
    state.push_event({"type": "input_resolved", "request_id": "name", "success": True,
                      "value": "Human name", "resolved_by": "user"})
    result = state.get_input_result("name")
    assert result["status"] == "resolved" and result["input_nonce"] == action["input_nonce"]
    assert result["value"] == "Human name" and result["resolved_by"] == "user"
    assert state.consume_action("name") is None


def test_native_cancellation_before_delivery_does_not_claim_execution():
    state, action = input_state()
    assert state.submit_action(action)[0]
    state.push_event({"type": "input_resolved", "request_id": "name", "success": False,
                      "reason": "Input context was abandoned before delivery"})
    result = state.get_input_result("name")
    assert result["status"] == "cancelled" and not result["success"]
    assert state.consume_action("name") is None


def test_duplicate_source_identity_cannot_mutate_input_outcome():
    state, action = input_state()
    assert state.submit_action(action)[0]
    state.push_event({"type": "narration", "text": "Already received",
                      "_source_id": "shim", "_source_seq": 10})
    state.push_event({"type": "input_resolved", "request_id": "name", "success": True,
                      "input_nonce": action["input_nonce"], "value": "Alex", "resolved_by": "external",
                      "_source_id": "shim", "_source_seq": 10})
    assert state.get_input_result("name")["status"] == "pending"
    assert state.consume_action("name") is not None


@pytest.mark.parametrize("terminal", ["resolved", "reset", "replacement"])
def test_late_request_publication_cannot_resurrect_terminal_input(terminal):
    state, action = input_state()
    assert state.submit_action(action)[0]
    accepted = state.consume_action("name")
    # Retrying the live publication enriches without losing accepted delivery.
    assert state.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
    assert state.consume_action("name") == accepted
    if terminal == "resolved":
        state.push_event({"type": "input_resolved", "request_id": "name", "success": True,
                          "input_nonce": accepted["input_nonce"], "value": "Alex", "resolved_by": "external"})
    elif terminal == "reset":
        state.reset()
    else:
        state.set_pending_request({"type": "input_request", "id": "new"})
    pending_before = state.pending_request
    assert state.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
    assert state.pending_request == pending_before
    assert state.consume_action("name") is None
