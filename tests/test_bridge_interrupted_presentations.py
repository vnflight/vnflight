"""An intervening timeline or choice ending can overtake a rendered snapshot."""
import time

import pytest

from test_back_ready_bridge import dispatch
from test_bridge_recovery_boundaries import submit
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.format import build_state_data


@pytest.fixture
def state(tmp_path):
    game = GameState(storage_dir=str(tmp_path))
    yield game
    game._close_log()
    game._durability.close()


def observe(game, nonce):
    client = BridgeClient("http://127.0.0.1:1")
    client._get = lambda *a, **kw: (200, game.get_state())
    client._post = lambda *a, **kw: (409, {})
    client._pending_load = dict(nonce=nonce, instance_id=game.instance_id, start_seq=0)
    result = client._wait_load_ready(nonce, timeout=.2)
    assert not client._pending_load, result
    return result


@pytest.mark.parametrize("event", [
    dict(type="process_gone"), dict(type="game_started"), dict(type="left_to_title"),
    dict(type="game_resumed", reason="rollback"),
    dict(type="game_resumed", reason="load", restore_id="other")])
@pytest.mark.parametrize("reset", [False, True])
def test_applied_load_interrupted_before_begin(state, event, reset):
    cmd = submit(state, "load")
    seq = state.push_event(dict(type="command_result", command="load", success=True,
                                nonce=cmd["nonce"], slot="1-owned", restore_id="r"))
    state.push_event(dict(event))
    if reset:
        assert state.reset()
    result = observe(state, cmd["nonce"])
    assert result["success"] and result["confirmed"] and result["applied"]
    assert result["restore_id"] == "r" and result["slot"] == "1-owned"
    assert result["left_before_ready"] == event.get("reason", event["type"])
    assert result["_load_boundary"] == seq
    assert not result["presentation_ready"] and "_load_state" not in result


@pytest.mark.parametrize("other", [None, "another"])
@pytest.mark.parametrize("handoff", [False, True])
def test_different_restore_ends_dispatched_load_even_when_reset_hides_it(state, other, handoff):
    cmd = submit(state, "load")
    if handoff:
        state.push_event(dict(type="command_result", command="load", nonce=cmd["nonce"],
                              success=True, execution_pending=True))
    state.push_event(dict(type="game_resumed", reason="load", restore_id="different", command_nonce=other))
    assert state.reset()
    result = observe(state, cmd["nonce"])
    assert result["reason"] == "load_superseded" and result["outcome_unconfirmed"]
    assert not result["retry_safe"]


def test_back_receipt_retires_when_only_binding_revision_changed(state):
    event = dispatch(state)
    row = dict(id="door", display_label="Go", screen="home", source="button",
               type="other", binding_revision=1)
    frame = dict(type="game_state", interactions=[row], interaction_owner="new")
    state.push_event(dict(event, pending_request=None, game_state=dict(frame)))
    query = dict(name="back", nonce=event["nonce"])
    state.push_event(dict(frame))
    assert state.observe_command_result(query)[2]["command_result"]["presentation_ready"]
    state.push_event(dict(frame, interactions=[dict(row, binding_revision=2)]))
    result = state.observe_command_result(query)[2]["command_result"]
    assert result.get("presentation_superseded") and not result["presentation_ready"]


@pytest.mark.parametrize("kind", ["load_ready", "back"])
@pytest.mark.parametrize("alias", [False, True])
def test_nested_choice_that_already_ended_cannot_reopen(state, kind, alias):
    if kind == "load_ready":
        state.push_event(dict(type="game_resumed", reason="load", restore_id="r"))
        event = dict(type="load_ready", restore_id="r", screen_content={})
    else:
        event = dispatch(state)
    state.push_event(dict(type="choice_withdrawn", request_id="story"))
    rid = "alias" if alias else "story"
    request = dict(type="choice_request", id=rid, logical_request_id="story", choices=["Next"])
    row = dict(id="next", type="choice", source="choice", display_label="Next")
    hud = dict(id="journal", type="other", source="button", screen="hud", display_label="Journal")
    frame = dict(choice_request_id=rid, choices=["Next"], interactions=[row, hud])
    state.push_event(dict(event, game_state=dict(frame), pending_request=request))
    snapshot = state.get_state()
    assert not snapshot["pending_request"] and not build_state_data(snapshot).get("pending")
    assert snapshot["game_state"]["interactions"] == [hud]
    assert snapshot["transcript"][-1].get("pending_request") is None
    if kind == "back":
        result = state.observe_command_result(dict(name="back", nonce=event["nonce"]))[2]["command_result"]
        assert not result.get("pending_request") and not result["game_state"]["choices"]
    state.set_pending_request(dict(request))
    state.push_event(dict(frame, type="game_state"))
    assert not state.get_pending_request()
    assert state.get_state()["game_state"]["interactions"] == [hud]


@pytest.mark.parametrize("kind", ["load_ready", "back"])
def test_empty_retired_snapshot_never_forwards_a_raw_index(state, kind):
    if kind == "load_ready":
        state.push_event(dict(type="game_resumed", reason="load", restore_id="r"))
        event = dict(type="load_ready", restore_id="r", screen_content={})
    else:
        event = dispatch(state)
    state.push_event(dict(type="choice_withdrawn", request_id="old"))
    state.push_event(dict(event, game_state=dict(choice_request_id="old", choices=["Next"]),
                          pending_request=dict(type="choice_request", id="old", choices=["Next"])))

    def act(nonce):
        return state.submit_command_with_ack(dict(name="act", nonce=nonce,
            reset_generation=state.reset_generation, args=dict(index=1, decision=state.get_state()["decision"])))

    assert not act("stale")[0]
    assert state.consume_command() is None
    state.set_pending_request(dict(type="choice_request", id="next", choices=["Next"]))
    assert act("fresh")[0]
    assert state.consume_command()["nonce"] == "fresh"


@pytest.mark.parametrize("event", [dict(type="process_gone"), dict(type="game_resumed", reason="rollback")])
@pytest.mark.parametrize("reset", [False, True])
def test_success_after_interruption_preserves_earlier_boundary(state, event, reset):
    cmd = submit(state, "load")
    state.push_event(dict(event))
    before, = state.get_state()["restoration_invalidations"]
    if reset:
        assert state.reset()
    seq = state.push_event(dict(type="command_result", command="load", success=True,
                                nonce=cmd["nonce"], restore_id="r"))
    result = observe(state, cmd["nonce"])
    assert result["success"] and result["applied"] and result["confirmed"]
    assert result["restore_id"] == "r" and result["slot"] == "1-owned"
    assert result["left_before_ready"] == before["superseded_by"]
    assert not result["presentation_ready"] and "_load_state" not in result
    after, = state.get_state()["restoration_invalidations"]
    assert after["boundary_seq"] == seq
    for field in ("superseded_seq", "superseded_generation", "reset_generation"):
        assert after[field] == before[field]


@pytest.mark.parametrize("kind", ["load_ready", "back"])
@pytest.mark.parametrize("frame_only", [False, True])
def test_delayed_ended_menu_does_not_replace_successor(state, kind, frame_only):
    if kind == "load_ready":
        cmd = submit(state, "load")
        state.push_event(dict(type="command_result", command="load", success=True,
                              nonce=cmd["nonce"], restore_id="r"))
        state.push_event(dict(type="game_resumed", reason="load", restore_id="r", command_nonce=cmd["nonce"]))
        event = dict(type="load_ready", restore_id="r", command_nonce=cmd["nonce"], screen_content={})
    else:
        event = dispatch(state)
    state.push_event(dict(type="choice_withdrawn", request_id="story"))
    state.set_pending_request(dict(type="choice_request", id="new", choices=["Fresh"],
                                   interaction_owner="new-owner"))
    state.push_event(dict(type="game_state", choice_request_id="new", choices=["Fresh"],
                          interaction_owner="new-owner"))
    state.push_event(dict(type="screen_content", screens=["new-screen"]))
    request = None if frame_only else dict(type="choice_request", id="story", choices=["Next"])
    state.push_event(dict(event, pending_request=request,
                          game_state=dict(choice_request_id="story", interaction_owner="old-owner", choices=["Next"])))
    snapshot = state.get_state()
    assert snapshot["pending_request"]["id"] == "new"
    assert snapshot["decision"]["interaction_owner"] == "new-owner"
    assert snapshot["game_state"]["choice_request_id"] == "new"
    assert snapshot["screen"]["screens"] == ["new-screen"]
    assert snapshot["status"] == "waiting_for_input"
    if kind == "back":
        result = state.observe_command_result(dict(name="back", nonce=event["nonce"]))[2]["command_result"]
        assert result["success"] and result["presentation_superseded"] and not result["presentation_ready"]
        assert "game_state" not in result and "pending_request" not in result
    else:
        result = observe(state, cmd["nonce"])
        assert result["success"] and result["applied"] and not result["presentation_ready"]
        assert result["left_before_ready"] == "presentation_superseded"


@pytest.mark.parametrize("phase", ["queued", "dispatched", "applied", "late_receipt", "ready", "begin_first"])
@pytest.mark.parametrize("latest", [False, True])
def test_fresh_load_observer_checks_the_original_other_flag(state, phase, latest):
    slot = "quick-1" if latest else "1-shared"
    args = dict(other=True) if latest else dict(slot=slot, other=True)
    command = dict(name="load", nonce="shared", args=args, instance_id=state.instance_id,
                   reset_generation=state.reset_generation)
    assert state.submit_command_with_ack(command)[0]
    if phase != "queued":
        assert state.consume_command()["nonce"] == "shared"
    receipt = dict(type="command_result", command="load", nonce="shared",
                   success=True, slot=slot, restore_id="r")
    if phase in ("applied", "ready"):
        state.push_event(receipt)
    if phase in ("begin_first", "ready"):
        state.push_event(dict(type="game_resumed", reason="load", restore_id="r", command_nonce="shared"))
        if phase == "begin_first":
            state.push_event(receipt)
        state.push_event(dict(type="load_ready", restore_id="r", command_nonce="shared",
                              game_state={}, screen_content={}, pending_request=None))
    else:
        state.push_event(dict(type="left_to_title"))
        if phase == "late_receipt":
            state.push_event(receipt)
        assert state.reset()

    def observe_args(**fields):
        client = BridgeClient("http://127.0.0.1:1")
        client._get = lambda *a, **kw: (200, state.get_state())
        def read_only(path, body, **kw):
            assert path == "/command-result"
            ok, message, ack = state.observe_command_result(body)
            return (200 if ok else 400), dict(ack, message=message)
        client._post = read_only
        return client.command("load", _nonce="shared", _deadline=time.monotonic() + .5, **fields)

    assert observe_args(slot=slot)["reason"] == "load_retry_payload_mismatch"
    if not latest:
        assert observe_args(other=True)["reason"] == "load_retry_payload_mismatch"
    for fields in (args, {}):
        result = observe_args(**fields)
        if phase in ("queued", "dispatched"):
            assert result["reason"] == ("load_superseded_before_dispatch" if phase == "queued"
                                        else "load_superseded")
        else:
            assert result["success"] and result["applied"]
            assert result["presentation_ready"] == (phase in ("begin_first", "ready"))
    assert not state.pending_commands


@pytest.mark.parametrize("boundary", ["left_to_title", "process_gone"])
@pytest.mark.parametrize("late_receipt", [False, True])
def test_invalidation_before_begin_blocks_a_delayed_load_generation(state, boundary, late_receipt):
    cmd = submit(state, "load")
    receipt = dict(type="command_result", command="load", nonce=cmd["nonce"], success=True,
                   restore_id="retired")
    if not late_receipt:
        state.push_event(receipt)
    state.push_event(dict(type=boundary))
    if late_receipt:
        state.push_event(receipt)
    before = state.get_state()
    begin = dict(type="game_resumed", reason="load", restore_id="retired", command_nonce=cmd["nonce"])
    assert state.request_kind("/event", begin) == "replay"
    state.push_event(begin)
    state.push_event(dict(type="load_ready", restore_id="retired", command_nonce=cmd["nonce"],
                          screen_content={}, game_state={}, pending_request=dict(
                              type="choice_request", id="old", choices=["Old"])))
    after = state.get_state()
    for field in ("event_counter", "reset_generation", "status", "pending_request", "restoration",
                  "restoration_invalidations"):
        assert after[field] == before[field]
    assert observe(state, cmd["nonce"])["left_before_ready"] == boundary


@pytest.mark.parametrize("kind", ["back", "load_ready"])
@pytest.mark.parametrize("successor", [False, True])
def test_terminal_input_cannot_be_restored_by_a_delayed_frame(state, kind, successor):
    if kind == "load_ready":
        state.push_event(dict(type="game_resumed", reason="load", restore_id="r"))
        event = dict(type="load_ready", restore_id="r", screen_content={})
    else:
        event = dispatch(state)
    old = dict(type="input_request", id="old", prompt="Name?")
    state.set_pending_request(dict(old))
    state.push_event(dict(type="input_resolved", request_id="old", success=True,
                          resolved_by="user", value="Test"))
    if successor:
        state.set_pending_request(dict(type="input_request", id="new", prompt="City?",
                                       interaction_owner="new-owner"))
    state.push_event(dict(event, pending_request=old, game_state=dict(interaction_owner="old-owner")))
    snapshot = state.get_state()
    assert not snapshot["transcript"][-1].get("pending_request")
    assert state.get_input_result("old")["status"] == "resolved"
    if successor:
        assert snapshot["pending_request"]["id"] == "new"
        assert snapshot["decision"]["interaction_owner"] == "new-owner"
        assert state.submit_action(dict(type="input", request_id="new", text="Cracow",
                                        instance_id=state.instance_id, reset_generation=state.reset_generation))[0]
    else:
        assert snapshot["pending_request"] is None and snapshot["status"] == "running"


def story_publisher(state, source="shim"):
    state._shim_transport.claim(source, replaces=state._shim_transport.instance)

    def publish(seq, kind, **fields):
        route = "/request" if kind == "choice_request" else "/event"
        event = dict(type=kind, _source_id=source, _shim_instance=source, _source_seq=seq,
                     _source_lane="story", timeline_serial=1, **fields)
        assert state._shim_transport.check(route, event) is None
        if route == "/request":
            state.set_pending_request(event)
        else:
            state.push_event(event)
        state._shim_transport.commit(route, event)

    return publish


@pytest.mark.parametrize("late_id,ended", [("old", False), ("old", True), (None, False), ("new", False)])
def test_late_ordinary_menu_frame_preserves_the_successor_and_its_queued_act(state, late_id, ended):
    publish = story_publisher(state)
    publish(1, "game_started")
    publish(2, "choice_request", id="old", choices=["Old"])
    if ended:
        publish(4, "choice_resolved", request_id="old")
    publish(5, "choice_request", id="new", choices=["New"], interaction_owner="new-owner")
    publish(7, "game_state", choice_request_id="new", choices=["New"], interaction_owner="new-owner")
    before = state.get_state()
    assert state.submit_command_with_ack(dict(name="act", nonce="new-act", reset_generation=0,
                                              args=dict(index=1, decision=before["decision"])))[0]
    # A prior non-menu scrape has no wire id. Two different rendered frames
    # of the live menu can also share the same wire id.
    publish(6 if late_id == "new" else 3, "game_state", choice_request_id=late_id,
            choices=["Old"] if late_id else [], interaction_owner="old-owner")
    after = state.get_state()
    assert after["game_state"] == before["game_state"]
    assert after["decision"] == before["decision"]
    assert state.consume_command()["nonce"] == "new-act"


@pytest.mark.parametrize("rid", [None, "menu"])
def test_first_frame_and_newer_frames_are_not_filtered_by_request_order(state, rid):
    publish = story_publisher(state)
    publish(1, "game_started")
    publish(4, "choice_request", id="menu", choices=["Pick"])
    # A request can overtake its first rendered frame or enrich it later.
    publish(3, "game_state", choice_request_id=rid, interaction_owner="first")
    assert state.get_state()["game_state"]["interaction_owner"] == "first"
    publish(6, "game_state", choice_request_id=rid, interaction_owner="updated")
    assert state.get_state()["game_state"]["interaction_owner"] == "updated"
    # A replacement publisher restarts its own sequence.
    story_publisher(state, "replacement")(1, "game_state", choice_request_id=rid, interaction_owner="next")
    assert state.get_state()["game_state"]["interaction_owner"] == "next"


@pytest.mark.parametrize("reset", [False, True])
def test_dispatched_load_survives_generic_receipt_churn_until_exit(state, reset):
    cmd = submit(state, "load")
    state.push_event(dict(type="command_result", command="load", nonce=cmd["nonce"],
                          success=True, execution_pending=True))
    if reset:
        assert state.reset()
    for index in range(state._MAX_COMMAND_RESULT_NONCES + 1):
        nonce = str(index)
        assert state.submit_command(dict(name="progress", nonce=nonce))[0]
        assert state.consume_command()["nonce"] == nonce
        state.push_event(dict(type="command_result", command="progress", nonce=nonce, success=True))
    assert cmd["nonce"] not in state._delivered_command_result_nonces
    state.push_event(dict(type="process_gone"))
    interrupted, = state.get_state()["restoration_invalidations"]
    assert interrupted["slot"] == "1-owned" and interrupted["dispatch_started"]
    assert observe(state, cmd["nonce"])["reason"] == "load_superseded"


def test_unfinished_load_admissions_stay_bounded(state):
    state._MAX_COMMAND_NONCES = state._MAX_COMMAND_RESULT_NONCES = 2
    for index in range(20):
        command = dict(name="load", nonce=str(index), instance_id=state.instance_id,
                       reset_generation=state.reset_generation, args={"slot": "1-owned"})
        assert state.submit_command_with_ack(command)[0]
        assert state.consume_command()["nonce"] == str(index)
        state.push_event(dict(type="command_result", command="load", nonce=str(index),
                              success=True, execution_pending=True))
    assert len(state._recent_command_nonces) <= 2 * state._MAX_COMMAND_RESULT_NONCES + 1
    state.push_event(dict(type="process_gone"))
    assert {row["command_nonce"] for row in state.get_state()["restoration_invalidations"]} == {"18", "19"}


def test_late_panel_cannot_replace_a_newer_frame_or_cancel_its_action(state):
    publish = story_publisher(state)
    publish(1, "game_started")

    def panel(seq, label):
        row = dict(id="panel:use", source="button", type="other", index=1,
                   display_label=label, screen="panel", binding_revision=seq)
        publish(seq, "game_state", interactions=[row], awaited_screens=["panel"],
                screen_buttons=[dict(label=label, screen="panel", index=1)])

    panel(7, "New")
    args = dict(id="panel:use", decision=state.get_state()["decision"])
    assert state.submit_command_with_ack(dict(name="act", nonce="new", reset_generation=0, args=args))[0]
    panel(6, "Old")
    assert state.get_state()["game_state"]["interactions"][0]["display_label"] == "New"
    assert state.consume_command()["nonce"] == "new"
