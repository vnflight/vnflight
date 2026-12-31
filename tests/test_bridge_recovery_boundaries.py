"""Lost request publications and interrupted bridge operations."""
import json
from pathlib import Path

import pytest

from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.format import build_state_data
from vnflight.jsonl_store import JsonlStore


@pytest.fixture
def state(tmp_path):
    game = GameState(storage_dir=str(tmp_path))
    yield game
    game._close_log()
    game._durability.close()


def submit(state, name):
    command = dict(name=name, nonce="owned", args={"slot": "1-owned"} if name == "load" else {},
                   instance_id=state.instance_id, reset_generation=state.reset_generation,
                   command_replay_epoch=state._command_replay_epoch)
    assert state.submit_command_with_ack(command)[0]
    return state.consume_command()


@pytest.mark.parametrize("event", ["choice_withdrawn", "choice_resolved"])
@pytest.mark.parametrize("frame_first", [False, True])
@pytest.mark.parametrize("published", [None, "root", "alias"])
def test_choice_end_owns_unpublished_wire_id(state, event, frame_first, published):
    state.push_event(dict(type="game_started"))
    state.push_event(dict(type="context", context="in_game"))
    choice = dict(source="choice", type="choice", id="1", display_label="Leave", index=1)
    timer = dict(source="button", type="other", screen="_timed_choice", id="timer",
                 display_label="Expire", action_names=["ReleaseTimer"])
    request = dict(type="choice_request", id="wire", logical_request_id="root",
                   choices=["Leave"], interactions=[choice, timer])
    if published:
        state.set_pending_request(dict(request, id=published))
    frame = dict(type="game_state", choice_request_id="wire", interactions=[choice, timer],
                 choices=["Leave"], timed_choice=dict(id="old", held=True, mode="hold"))
    if frame_first:
        state.push_event(dict(frame))
    before = state.get_state()["decision"]
    state.push_event(dict(type=event, request_id="wire", logical_request_id="root"))
    if not frame_first:
        state.push_event(dict(frame))
    current = state.get_state()
    assert not current["pending_request"]
    assert current["game_state"]["interactions"] == []
    assert not current["game_state"].get("timed_choice")
    assert not build_state_data(current).get("pending")
    if frame_first:
        ok, _, _ = state.submit_command_with_ack(dict(name="act", nonce="leave", reset_generation=0,
                                                      args=dict(index=1, decision=before)))
        assert not ok
        assert state.consume_command() is None
    for wire_id in ("wire", "root", "another-alias"):
        state.set_pending_request(dict(request, id=wire_id))
        assert not state.get_pending_request()


def test_unpublished_predecessor_cannot_reopen_over_successor(state):
    state.set_pending_request(dict(type="choice_request", id="new", choices=["Next"]))
    state.push_event(dict(type="choice_withdrawn", request_id="missing"))
    state.set_pending_request(dict(type="choice_request", id="missing", choices=["Old"]))
    assert state.get_pending_request()["id"] == "new"


def test_late_publication_can_identify_a_timer_drawn_before_the_request(state):
    timer = dict(source="button", type="other", screen="_timed_choice", id="timer",
                 display_label="Expire", action_names=["ReleaseTimer"])
    common = dict(interaction_owner="3:1", timeline_serial=3, interactions=[timer])
    state.push_event(dict(type="game_state", timed_choice=dict(id="old", held=True), **common))
    state.push_event(dict(type="choice_resolved", request_id="lost"))
    # Until the request arrives, the timer cannot be attributed safely.
    assert state.get_state()["game_state"]["timed_choice"]
    state.set_pending_request(dict(type="choice_request", id="lost", choices=["Leave"], **common))
    assert not state.get_state()["game_state"].get("timed_choice")
    assert not state.get_pending_request()


def test_choice_cleanup_does_not_replace_prior_resolution(state):
    state.set_pending_request(dict(type="choice_request", id="old", choices=["Leave"]))
    state.push_event(dict(type="choice_resolved", request_id="old", label="Leave"))
    state.push_event(dict(type="choice_withdrawn", request_id="old"))
    assert state.requests_by_id["old"]["resolution"]["type"] == "choice_resolved"


@pytest.mark.parametrize("event", [
    dict(type="process_gone"), dict(type="process_exiting"),
    dict(type="game_started"), dict(type="game_resumed", reason="rollback")])
@pytest.mark.parametrize("handoff", [False, True])
def test_load_losing_its_timeline_ends_observation(state, event, handoff):
    cmd = submit(state, "load")
    if handoff:
        state.push_event(dict(type="command_result", command="load", nonce=cmd["nonce"],
                              success=True, execution_pending=True))
    state.push_event(dict(event))
    if not event["type"].startswith("process_"):
        assert state.reset()
    def read_only(path, body, **kwargs):
        assert path == "/command-result"
        ok, message, ack = state.observe_command_result(body)
        return (200 if ok else 400), dict(ack, message=message)

    client = BridgeClient("http://127.0.0.1:1")
    client._get = lambda *a, **kw: (200, state.get_state())
    client._post = read_only
    client._pending_load = dict(nonce=cmd["nonce"], instance_id=state.instance_id, start_seq=0)
    result = client._wait_load_ready(cmd["nonce"], timeout=.25)
    assert result["reason"] == "load_superseded"
    assert result["mutation_may_have_applied"] and not result["retry_safe"]
    assert client._pending_load is None
    state.push_event(dict(type="command_result", command="load", nonce=cmd["nonce"],
                          success=False, reason="load_declined"))
    assert not state.get_state()["restoration_invalidations"]
    assert state.observe_command_result(dict(name="load", nonce=cmd["nonce"]))[2][
        "command_result"]["reason"] == "load_declined"


def test_exit_after_preliminary_load_reset_still_ends_observation(state):
    cmd = submit(state, "load")
    assert state.reset()
    assert not state.get_state()["restoration_invalidations"]
    state.push_event(dict(type="process_gone"))
    invalidation, = state.get_state()["restoration_invalidations"]
    assert invalidation["command_nonce"] == cmd["nonce"] and invalidation["dispatch_started"]


def test_load_can_complete_after_own_reset(state):
    cmd = submit(state, "load")
    assert state.reset()
    assert not state.get_state()["restoration_invalidations"]
    state.push_event(dict(type="game_resumed", reason="load", restore_id="r", command_nonce=cmd["nonce"]))
    state.push_event(dict(type="command_result", command="load", success=True,
                          nonce=cmd["nonce"], restore_id="r"))
    state.push_event(dict(type="load_ready", restore_id="r", command_nonce=cmd["nonce"],
                          screen_content={}, game_state={}, pending_request=None))
    restored = state.get_state()
    assert restored["restoration"]["ready"] and restored["restoration"]["applied"]
    assert not restored["restoration_invalidations"]


@pytest.mark.parametrize("success", [True, False])
def test_reset_cannot_resurrect_a_corrected_command_interruption(state, success):
    cmd = submit(state, "save")
    query = dict(name="save", nonce=cmd["nonce"])
    state.push_event(dict(type="game_resumed", reason="rollback"))
    assert state.observe_command_result(query)[2]["command_result"]["outcome_unconfirmed"]
    state.push_event(dict(type="command_result", command="save", nonce=cmd["nonce"], success=success))
    assert state.observe_command_result(query)[2]["command_result"]["success"] is success
    assert state.reset()
    # Reset discards prior receipts. It must not restore the synthetic one.
    ok, _, ack = state.observe_command_result(query)
    assert not ok and ack["reason"] == "command_result_unavailable"


@pytest.mark.parametrize("kind", ["back", "load_ready"])
@pytest.mark.parametrize("mask", ["explicit", "inherited", "ordinary"])
def test_nested_input_is_public_before_publication(state, kind, mask):
    if kind == "load_ready":
        state.push_event(dict(type="game_resumed", reason="load", restore_id="r"))
        event = dict(type="load_ready", restore_id="r")
    else:
        cmd = submit(state, "back")
        event = dict(type="command_result", command="back", nonce=cmd["nonce"], success=True,
                     instance_id=cmd["instance_id"], reset_generation=cmd["reset_generation"],
                     context=dict(context="in_game"), presentation_ready=True)
    if mask == "inherited":
        state.set_pending_request(dict(type="input_request", id="pin", masked=True))
    request = dict(type="input_request", id="pin", prompt="Code?", attempt_id="private-attempt",
                   masked=mask == "explicit", default="private-value", current="private-value",
                   value="private-value", text="private-value", submitted_text="private-value")
    state.push_event(dict(event, game_state={}, screen_content={}, pending_request=request))
    pending = state.get_pending_request()
    assert "attempt_id" not in pending
    assert pending["masked"] is (mask != "ordinary")
    assert pending.get("default") == ("private-value" if mask == "ordinary" else None)
    state._flush_log()
    log = Path(state._log_path).read_text(encoding="utf-8")
    outputs = [log, json.dumps(state.get_state()), json.dumps(state.get_transcript())]
    if kind == "back":
        outputs.append(json.dumps(state.observe_command_result(dict(name="back", nonce="owned"))))
    for value in outputs:
        assert "private-attempt" not in value
        if mask != "ordinary":
            assert "private-value" not in value


def test_sync_failure_after_acceptance_append_never_proves_rejection(state, monkeypatch, tmp_path):
    path = str(tmp_path / "transactions.jsonl")
    state._transaction_log_path = path

    def fail_after_append(stream):
        stream.flush()
        raise OSError("owned sync failure after append")

    with monkeypatch.context() as patch:
        patch.setattr(JsonlStore, "sync", staticmethod(fail_after_append))
        ok, _, ack = state.submit_command_with_ack(dict(
            name="act", nonce="one", reset_generation=0, args=dict(index=1)))
    assert not ok and not state.pending_commands
    restored = GameState(storage_dir=str(tmp_path))
    try:
        restored._transaction_log_path = path
        restored._load_transaction_journal()
        assert restored.pending_commands[0]["nonce"] == "one"
    finally:
        restored._close_log()
        restored._durability.close()
    assert ack["transaction_state"] == "acceptance_unknown"
    assert ack["delivery"] == "unknown" and ack["pending"]
    assert ack["reason"] == "persistence_error"


@pytest.mark.parametrize("event", [
    dict(type="game_started"), dict(type="left_to_title"),
    dict(type="game_resumed", reason="rollback"),
])
def test_load_read_before_a_new_timeline_is_still_sent(state, event):
    load = dict(name="load", args={"slot": "1-owned"}, nonce="load",
                instance_id=state.instance_id, reset_generation=state.reset_generation,
                command_replay_epoch=state.get_state()["command_replay_epoch"])
    state.push_event(dict(event))
    assert state.submit_command_with_ack(load)[0]
    assert state.consume_command()["nonce"] == "load"


@pytest.mark.parametrize("event", [
    dict(type="game_started"), dict(type="left_to_title"),
    dict(type="game_resumed", reason="rollback"),
])
def test_lost_save_cannot_be_replayed_on_a_new_timeline(state, event):
    def save(nonce):
        return dict(name="save", args={"slot": "1-owned"}, nonce=nonce,
                    instance_id=state.instance_id, reset_generation=state.reset_generation,
                    command_replay_epoch=state.get_state()["command_replay_epoch"])

    accepted = save("sent")
    assert state.submit_command_with_ack(accepted)[0]
    assert state.consume_command()["nonce"] == "sent"
    state.push_event(dict(type="command_result", command="save", nonce="sent",
                          success=True, execution_pending=False))
    lost = save("lost")
    assert state.observe_command_result(lost)[2]["retry_safe"]
    state.push_event(dict(event))

    for call in (state.observe_command_result, state.submit_command_with_ack):
        ok, _, ack = call(lost)
        assert not ok and ack["reason"] == "command_replay_window_expired"
        assert not ack["retry_safe"]
        assert ack["confirmed"] and ack["accepted"] is False
        assert not ack["mutation_may_have_applied"] and not ack["outcome_unconfirmed"]
    assert state.consume_command() is None
    assert state.observe_command_result(accepted)[2]["command_result"]["success"]
    assert state.submit_command_with_ack(save("fresh"))[0]
    assert state.consume_command()["nonce"] == "fresh"
