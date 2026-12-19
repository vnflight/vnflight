"""An atomic load/back presentation carries the decision of the rendered frame."""
import os

import pytest

from test_back_ready_bridge import dispatch
from test_journal_name_and_archive_prune import claim, manager_at
from vnflight.bridge import GameState
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


@pytest.fixture
def state(tmp_path):
    game = GameState(storage_dir=str(tmp_path))
    game.push_event(dict(type="game_state", interaction_owner="old", timeline_serial=1))
    yield game
    game._close_log()
    game._durability.close()


@pytest.mark.parametrize("kind", ["load_ready", "back"])
@pytest.mark.parametrize("source", ["frame", "request", "suspended_request"])
def test_atomic_presentation_owns_the_next_act(state, kind, source):
    if kind == "load_ready":
        state.push_event(dict(type="game_resumed", reason="load", restore_id="restore"))
        event = dict(type="load_ready", restore_id="restore", screen_content={})
    else:
        event = dispatch(state)
    identity = dict(interaction_owner="restored", timeline_serial=2)
    frame = dict(type="game_state", choice_request_id="menu", choices=["Next"])
    request = dict(type="choice_request", id="menu", choices=["Next"])
    if source == "request":
        request.update(identity)
    else:
        frame.update(identity)
    if source == "suspended_request":
        request.update(interaction_owner="underlying", timeline_serial=1)
    state.push_event(dict(event, game_state=dict(frame), pending_request=request))
    decision = (state.get_transcript()[-1]["decision"] if kind == "back"
                else state.get_state()["decision"])
    # The next ordinary publication is another scrape of this same interaction.
    state.push_event(dict(frame, **identity))
    ok, _, ack = state.submit_command_with_ack(dict(name="act", nonce="next",
        reset_generation=state.reset_generation, args=dict(index=1, decision=decision)))
    assert ok, ack
    sent = state.consume_command()["args"]["decision"]
    assert sent["interaction_owner"] == "restored" and sent["timeline_serial"] == 2


@pytest.mark.parametrize("change", ["interaction_owner", "timeline_serial", "shim_instance"])
def test_back_receipt_retires_when_identical_buttons_have_a_new_owner(state, change):
    event = dispatch(state)
    state.push_event(event)
    query = dict(name="back", nonce=event["nonce"])
    assert state.observe_command_result(query)[2]["command_result"]["presentation_ready"]
    if change == "shim_instance":
        state._shim_transport.claim("new-shim")
    else:
        state.push_event(dict(event["game_state"], type="game_state",
                              **{change: "other" if change == "interaction_owner" else 2}))
    result = state.observe_command_result(query)[2]["command_result"]
    assert result["success"] and result.get("presentation_superseded")
    assert not result["presentation_ready"] and "game_state" not in result


def test_reset_drops_the_previous_interaction_owner(state):
    assert state.reset()
    assert state.get_state()["decision"]["interaction_owner"] is None


def test_reclaim_keeps_the_owner_but_replacing_the_shim_drops_it(tmp_path):
    manager = manager_at(tmp_path, "owned-bridge")
    slot = claim(manager, "owned")
    game = manager.get(slot)
    try:
        game.push_event(dict(type="game_state", interaction_owner="old", timeline_serial=1))
        headers = [("X-VNFlight-Shim-Token", "synthetic-shim-1")]
        body = dict(game_id="owned", game_pid=os.getpid(), launch_id="synthetic-launch-1",
                    shim_protocol_version=SHIM_PROTOCOL_VERSION, shim_instance="test-shim")
        manager.claim_registration(headers, body)
        assert game.get_state()["decision"]["interaction_owner"] == "old"
        manager.claim_registration(headers, dict(body, shim_instance="new", replaces="test-shim"))
        assert game.get_state()["decision"]["interaction_owner"] is None
    finally:
        game._close_log()
        game._durability.close()
