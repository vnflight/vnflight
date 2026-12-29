"""Back completion certifies the same committed rendered presentation."""
from credential_helpers import bound_act_command
import copy
import threading

import pytest
from vnflight.bridge import GameState
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def dispatch(state, nonce="back"):
    assert state.submit_command({"name": "back", "nonce": nonce})[0]
    command = state.consume_command()
    return {"type": "command_result", "command": "back", "nonce": nonce,
            "instance_id": command["instance_id"], "reset_generation": command["reset_generation"],
            "success": True, "presentation_ready": True, "context": {"context": "in_game"},
            "screen_content": {"screens": ["choice"], "texts": ["Returned"], "buttons": []},
            "game_state": {"stats": {"evidence": 2}, "inventory": ["note"], "interactions": []},
            "pending_request": {"type": "choice_request", "id": "story", "choices": ["Next"]}}


@pytest.mark.parametrize("sample", ["missing", "title", "before_title", "restarting", "empty", "changed"])
def test_back_uses_the_same_inventory_sample_as_ordinary_progress(sample):
    state = GameState()
    state.push_event(dict(type="game_state", inventory=["key"], interactions=[]))
    version = state.inventory_version
    if sample == "restarting":
        state.push_event(dict(type="game_started"))
    event = dispatch(state)
    event["pending_request"] = None
    if sample == "missing":
        del event["game_state"]["inventory"]
    elif sample != "changed":
        event["game_state"]["inventory"] = []
    if sample == "title":
        state.push_event(dict(type="left_to_title"))
    if sample in ("title", "before_title", "restarting"):
        event["context"]["context"] = "main_menu"
        event["screen_content"].update(screens=["main_menu"], main_menu=True)
    state.push_event(event)
    snapshot = state.get_state()
    expected = {"empty": [], "changed": ["note"]}.get(sample, ["key"])
    assert snapshot["game_state"]["inventory"] == expected
    assert snapshot["inventory"] == {"current": expected, "version": version + (expected != ["key"])}
    if sample in ("before_title", "restarting"):
        assert state.current_game_state["inventory"] == []
        assert "progress_frozen" not in snapshot["game_state"]
        state.push_event(dict(type="left_to_title"))
        assert state.get_game_state()["inventory"] == expected
        assert state.inventory_version == version


@pytest.mark.parametrize("sample", [None, [], ["note"]])
def test_back_during_restart_keeps_inventory_until_gameplay_is_confirmed(sample):
    state = GameState()
    state.push_event(dict(type="game_state", inventory=["key"], interactions=[]))
    version = state.inventory_version
    state.push_event(dict(type="game_started"))
    event = dispatch(state)
    if sample is None:
        del event["game_state"]["inventory"]
        event["pending_request"] = None
    else:
        event["game_state"]["inventory"] = sample
    state.push_event(event)

    snapshot = state.get_state()
    assert snapshot["context"]["context"] == "in_game"
    assert snapshot["game_state"]["inventory"] == ["key"]
    assert snapshot["inventory"] == {"current": ["key"], "version": version}
    assert state.current_game_state.get("inventory") == sample
    assert "progress_frozen" not in snapshot["game_state"]

    state.push_event(dict(type="narration", text="A new run."))
    state.push_event(dict(type="game_state", inventory=[], interactions=[]))
    snapshot = state.get_state()
    assert snapshot["game_state"]["inventory"] == []
    assert snapshot["inventory"] == {"current": [], "version": version + 1}


def test_back_receipt_and_complete_presentation_become_visible_atomically(monkeypatch):
    state = GameState()
    state.push_event({"type": "screen_content", "screens": ["preferences"]})
    event = dispatch(state)
    halfway, release, reader_started, reader_done = [threading.Event() for _ in range(4)]
    apply = state._apply_game_state_locked
    def paused(snapshot):
        halfway.set()
        assert release.wait(2)
        apply(snapshot)
    monkeypatch.setattr(state, "_apply_game_state_locked", paused)
    writer = threading.Thread(target=state.push_event, args=(event,))
    results = []
    def read():
        reader_started.set()
        results.append(state.get_state())
        reader_done.set()
    writer.start()
    assert halfway.wait(2)
    reader = threading.Thread(target=read)
    reader.start()
    assert reader_started.wait(2)
    assert not reader_done.wait(.05)
    release.set()
    writer.join(2)
    reader.join(2)
    assert reader_done.is_set()
    snapshot = results[0]
    assert snapshot["screen"]["screens"] == ["choice"]
    assert snapshot["context"]["context"] == "in_game"
    assert snapshot["game_state"]["stats"] == {"evidence": 2}
    assert snapshot["pending_request"]["id"] == "story"
    assert snapshot["transcript"][-1]["presentation_ready"] is True
    assert state.current_inventory == ["note"]


@pytest.mark.parametrize("edge", ["reset", "game_started", "game_resumed", "newer_back"])
def test_late_back_receipt_cannot_overwrite_new_timeline_or_back(edge):
    state = GameState()
    event = dispatch(state)
    if edge == "reset":
        state.reset()
    elif edge == "newer_back":
        state.push_event(copy.deepcopy(event))
        dispatch(state, "newer")
    else:
        state.push_event({"type": edge, "reason": "rollback"})
    state.push_event({"type": "screen_content", "screens": ["new-scene"]})
    count = state.event_counter
    state.push_event(event)
    assert state.event_counter == count
    if edge == "newer_back":
        assert state.get_transcript()[-1]["success"] is True
        assert state.get_transcript()[-1]["presentation_superseded"] is True
    assert state.get_screen()["screens"] == ["new-scene"]


def test_back_rejects_early_or_malformed_success_and_ignores_wrong_identity():
    state = GameState()
    event = dispatch(state)
    with pytest.raises(ValueError):
        state.push_event({"type": "command_result", "command": "back", "nonce": "back", "success": True})
    for changes in ({"pending_request": {"type": "choice_request", "id": "x"}}, {"screen_content": []}):
        with pytest.raises(ValueError):
            state.push_event(dict(event, **changes))
    state.push_event(dict(event, instance_id="another-game"))
    state.push_event(dict(event, nonce="another-command"))
    assert not state.transcript
    state.push_event(copy.deepcopy(event))
    count = state.event_counter
    state.push_event(dict(event, screen_content={"screens": ["stale-replay"]}))
    assert state.event_counter == count
    assert state.get_screen()["screens"] == ["choice"]


def test_back_same_pending_input_preserves_accepted_delivery():
    state = GameState()
    request = {"type": "input_request", "id": "name", "prompt": "Name?"}
    state.set_pending_request(request)
    action = {"type": "input", "request_id": "name", "text": "Alex",
              "instance_id": state.instance_id, "reset_generation": state.reset_generation}
    assert state.submit_action(action)[0]
    delivery = state.consume_action("name")
    event = dispatch(state)
    event["pending_request"] = request
    state.push_event(event)
    assert state.consume_action("name") == delivery
    assert state.get_input_result("name")["status"] == "pending"


def test_back_dispatch_identity_stays_identical_on_same_nonce_retry():
    state = GameState()
    command = {"name": "back", "nonce": "retry"}
    assert state.submit_command(dict(command))[0]
    first = state.consume_command()
    assert state.submit_command(dict(command))[0]
    assert state.consume_command() is None
    state._recent_command_nonces["retry"]["reserved_at"] -= 6
    assert state.consume_command() == first
    state.reset()
    assert not state.submit_command(dict(command))[0]
    assert not state.submit_command({"name": "back"})[0]


def test_native_back_failure_has_no_presentation_side_effect():
    state = GameState()
    event = dispatch(state)
    state.push_event({"type": "screen_content", "screens": ["preferences"]})
    state.push_event(dict(event, success=False, error="Native return failed"))
    assert state.get_screen()["screens"] == ["preferences"]
    assert state.transcript[-1]["success"] is False


@pytest.mark.parametrize("first_arrival", ["before_prefetch", "before_second_result", "after_second_result"])
@pytest.mark.parametrize("first_success", [True, False])
def test_overlapping_back_outcomes_survive_without_replacing_newer_presentation(first_arrival, first_success):
    state = GameState()
    first = dispatch(state, "first")
    first.update(success=first_success)
    if not first_success:
        first["error"] = "Native return failed"
    # Receipt acknowledgement gates dispatch of the next command. A client's
    # delayed read/retry can still see the old outcome after a newer frame.
    state.push_event(copy.deepcopy(first))
    second = dispatch(state, "second")
    second["screen_content"]["screens"] = ["newer-screen"]
    second["pending_request"]["id"] = "newer-request"
    if first_arrival == "before_second_result":
        state.push_event(copy.deepcopy(first))
    state.push_event(second)
    if first_arrival == "after_second_result":
        state.push_event(copy.deepcopy(first))
    seq = state.event_counter
    assert state.submit_command({"name": "back", "nonce": "first"})[0]
    state.consume_command()
    state.push_event(copy.deepcopy(first))
    assert state.event_counter == seq  # cached native replay is deduplicated
    assert {e["nonce"] for e in state.get_transcript()} == {"first", "second"}
    for events in (state.get_transcript(), state.get_state()["transcript"],
                   state.get_state(since=1)["transcript"]):
        found = next((e for e in events if e.get("nonce") == "first"), None)
        if found is None:  # since=1 can exclude the first receipt
            continue
        assert found["success"] is first_success
        if first_success:
            assert found["presentation_ready"] is False
            assert found["presentation_superseded"] is True
            assert not {"screen_content", "game_state", "context", "pending_request"}.intersection(found)
        else:
            assert found["error"] == "Native return failed"
    assert state.get_screen()["screens"] == ["newer-screen"]
    assert state.pending_request["id"] == "newer-request"


def test_delayed_back_outcome_does_not_settle_a_newer_act():
    state = GameState()
    first = dispatch(state, "first")
    state.push_event(copy.deepcopy(first))
    state.push_event(dispatch(state, "second"))
    command = {"name": "act", "args": {"index": 1}, "nonce": "new-act",
               "reset_generation": state.reset_generation}
    assert state.submit_command_with_ack(command)[0]
    assert state.consume_command() == bound_act_command(state, command)
    state.push_event({"type": "command_result", "command": "act", "nonce": "new-act",
                      "success": True, "resolved_as": "choice", "label": "Go"})
    state.push_event(first)
    record = state.get_action_transaction("new-act")
    assert record["transaction_state"] == "applied"
    assert not any(e.get("nonce") == "first" for e in record["events"])


def test_two_clients_recover_extracted_native_back_results_and_retry(monkeypatch):
    from vnflight.client import BridgeClient
    from test_shim_back_readiness import env, render
    import vnflight.client as client_module

    state = GameState()
    ns, events, cache, _, focus, _, _ = env()
    now = [100.0]
    monkeypatch.setattr(client_module.time, "time", lambda: now[0])
    monkeypatch.setattr(client_module.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))

    def finish(command):
        ns['_vnf_queue_back_action'](object(), command)
        # The native executor consumes this queue before rendering its result.
        ns['_vnf_runtime']._vnf_native_action_queue = None
        ns['_vnf_back_pending']['phase'] = 'executed'
        render(ns, focus)
        state.push_event(copy.deepcopy(events[-1]))

    def post(path, body, timeout=3):
        if path == '/command-result':
            ok, message, ack = state.observe_command_result(body)
            return (200, ack) if ok else (409, dict(ack, error=message))
        assert path == "/command"
        ok, message, ack = state.submit_command_with_ack(body)
        assert ok, message
        if ack.get("command_result"):
            return 200, {"message": message, **ack}
        if body['nonce'] == 'first' and not events:
            first = state.consume_command()
            assert state.submit_command({'name': 'back', 'nonce': 'second'})[0]
            assert state.consume_command() is None  # Wait for the first receipt.
            finish(first)
            second = state.consume_command()
            finish(second)
        else:
            command = state.consume_command()
            if command['name'] == 'back':
                state.push_event(copy.deepcopy(cache[command['nonce']]))
            else:
                state.push_event({'type': 'command_result', 'command': command['name'],
                                  'nonce': command['nonce'], 'success': True})
        return 200, {'message': message}

    clients = [BridgeClient(), BridgeClient()]
    def get(path, params=None, timeout=3):
        return 200, ({'shim_protocol_version': SHIM_PROTOCOL_VERSION} if path == '/status'
                     else state.get_state(int((params or {}).get('since', 0))))
    for client in clients:
        client._get = get
        client._post = post
    first = clients[0].command('back', _fresh_nonce='first')
    assert first['success'] is True and first['presentation_superseded'] is True
    second = clients[1].command('back', _nonce='second')
    assert second['success'] is True and second['presentation_ready'] is True
    retry = clients[0].command('back', _nonce='first')
    assert retry['success'] is True and retry['presentation_ready'] is False
    assert len(events) == 2  # nonce recovery never repeated the native actions
    assert clients[0].command('save', _fresh_nonce='normal')['success'] is True



def test_a_back_for_an_earlier_screen_is_not_marked_dispatched():
    from vnflight.bridge import GameState
    game = GameState()
    assert game.submit_command(dict(name="back", nonce="owned-back", args={}))[0]
    accepted = game._recent_command_nonces["owned-back"]
    assert accepted.get("back_identity") is not None
    # An epoch change that (unlike today's) left the queued back in place.
    game._back_epoch += 1
    assert game.consume_command() is None
    assert not accepted.get("dispatched") and accepted.get("reserved_at") is None
