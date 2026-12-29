"""Load application and rendered presentation are separate wire boundaries."""

import threading
from copy import deepcopy

import pytest

from vnflight.bridge import GameState, TransactionJournalError


def begin(state, restore_id="restore-1", nonce="load-1", **extra):
    event = dict(type="game_resumed", reason="load", restore_id=restore_id, **extra)
    if nonce is not None:
        event["command_nonce"] = nonce
    return state.push_event(event)


def applied(state, restore_id="restore-1", nonce="load-1"):
    return state.push_event(dict(type="command_result", command="load", success=True,
                                nonce=nonce, restore_id=restore_id, presentation_ready=False))


def ready(restore_id="restore-1", nonce="load-1", pending=True):
    event = dict(type="load_ready", restore_id=restore_id,
                 screen_content={"screens": ["choice"], "texts": ["Restored story"],
                                 "main_menu": False, "buttons": []},
                 game_state={"stats": {"trust": 3}, "inventory": [{"name": "key"}]},
                 pending_request={"type": "choice_request", "id": "restored-menu",
                                  "choices": ["Continue", "Wait"]} if pending else None)
    if nonce is not None:
        event["command_nonce"] = nonce
    return event


@pytest.mark.parametrize("receipt_first", [False, True])
def test_applied_receipt_grafts_across_load_begin(receipt_first):
    state = GameState()
    if receipt_first:
        applied(state)
    boundary = begin(state)
    if not receipt_first:
        applied(state)
    restoration = state.get_state()["restoration"]
    assert restoration == dict(restore_id="restore-1", command_nonce="load-1",
                              boundary_seq=boundary, ready=False, ready_seq=None,
                              instance_id=state.instance_id, reset_generation=1, applied=True)
    state.push_event(ready())
    visible = state.get_state()
    assert visible["restoration"]["ready"] is True
    assert visible["restoration"]["ready_seq"] > boundary
    assert visible["pending_request"]["id"] == "restored-menu"
    assert visible["game_state"]["stats"] == {"trust": 3}
    assert visible["inventory"]["current"] == [{"name": "key"}]
    assert state.get_screen()["texts"] == ["Restored story"]


def test_native_load_readiness_is_not_command_application():
    state = GameState()
    begin(state, nonce=None)
    state.push_event(ready(nonce=None))
    assert state.get_state()["restoration"]["ready"] is True
    assert state.get_state()["restoration"]["applied"] is False


def test_late_matching_receipt_after_ready_updates_application_only():
    state = GameState()
    begin(state)
    state.push_event(ready())
    ready_seq = state.restoration["ready_seq"]
    command = dict(name="act", nonce="after-load", reset_generation=state.reset_generation,
                   args={"index": 1, "decision": state.get_state()["decision"]})
    assert state.submit_command_with_ack(command)[0]
    assert state.consume_command()["nonce"] == "after-load"
    state.push_event(dict(type="command_result", command="act", nonce="after-load",
                          success=True, resolved_as="choice", label="Continue"))
    applied(state)
    assert state.restoration["applied"] is True
    assert state.restoration["ready_seq"] == ready_seq
    assert state.get_action_transaction("after-load")["transaction_state"] == "applied"


def test_partial_scrapes_and_requests_are_not_exposed_or_actionable():
    state = GameState()
    begin(state)
    state.push_event({"type": "screen_content", "buttons": [{"label": "Wrong"}]})
    state.push_event({"type": "game_state", "interactions": [{"label": "Wrong"}]})
    state.set_pending_request({"type": "choice_request", "id": "partial", "choices": ["Wrong"]})
    assert state.get_state()["pending_request"] is None
    assert "game_state" not in state.get_state()
    assert state.get_pending_request() is None
    assert state.get_screen() is None
    assert state.get_game_state() is None
    assert state.submit_action({"type": "act", "request_id": "partial", "index": 1})[0] is False
    ok, _, ack = state.submit_command_with_ack(
        {"name": "act", "nonce": "new-act", "reset_generation": 1,
         "args": {"target": "1"}})
    assert not ok and ack["reason"] == "load_not_ready"
    state.push_event(ready())
    assert state.get_pending_request()["id"] == "restored-menu"


def test_restore_replaces_request_resolution_and_empty_pending():
    state = GameState()
    state.set_pending_request({"type": "choice_request", "id": "restored-menu", "choices": ["Old"]})
    state.push_event({"type": "choice_resolved", "request_id": "restored-menu", "index": 1})
    begin(state)
    state.push_event(ready())
    assert state.requests_by_id["restored-menu"]["resolution"] is None
    command = {"name": "act", "nonce": "restored-choice", "reset_generation": state.reset_generation,
               "args": {"index": 2}}
    ok, message, _ = state.submit_command_with_ack(command)
    assert ok, message
    assert state.consume_command()["nonce"] == "restored-choice"
    begin(state, "restore-2", "load-2")
    state.set_pending_request({"type": "choice_request", "id": "partial", "choices": ["Old"]})
    state.push_event(ready("restore-2", "load-2", pending=False))
    assert state.get_pending_request() is None
    assert state.status == "running"


@pytest.mark.parametrize("supersede", ["next_load", "rollback", "start", "reset"])
def test_stale_ready_cannot_overwrite_superseding_timeline(supersede):
    state = GameState()
    begin(state)
    if supersede == "next_load":
        begin(state, "restore-2", "load-2")
    elif supersede == "rollback":
        state.push_event({"type": "game_resumed", "reason": "rollback"})
    elif supersede == "start":
        state.push_event({"type": "game_started"})
    else:
        assert state.reset()
    state.push_event({"type": "screen_content", "texts": ["New timeline"]})
    counter = state.event_counter
    state.push_event(ready())
    assert state.current_screen["texts"] == ["New timeline"]
    assert state.event_counter == counter


def test_duplicate_begin_and_ready_are_idempotent_without_source_key():
    state = GameState()
    begin(state)
    boundary = state.event_counter
    begin(state)
    assert state.event_counter == boundary and state.reset_generation == 1
    state.push_event(ready())
    committed = state.event_counter
    duplicate = ready()
    duplicate["screen_content"]["texts"] = ["Must not replace"]
    state.push_event(duplicate)
    assert state.event_counter == committed
    assert state.current_screen["texts"] == ["Restored story"]
    begin(state, "restore-2", "load-2")
    begin(state)
    assert state.restoration["restore_id"] == "restore-2"


def test_same_source_dedup_does_not_advance_durable_generation(tmp_path):
    state = GameState(storage_dir=str(tmp_path))
    state.configure_identity(1, "restore-test", 123)
    begin(state, _source_id="source", _source_seq=1)
    begin(state, "different", "other", _source_id="source", _source_seq=1)
    assert state.reset_generation == 1
    restarted = GameState(storage_dir=str(tmp_path))
    restarted.configure_identity(1, "restore-test", 123)
    assert restarted.reset_generation == 1


@pytest.mark.parametrize("damage", ["screen", "state", "pending", "buttons", "nonce"])
def test_invalid_readiness_is_rejected_before_any_mutation(damage):
    state = GameState()
    begin(state)
    event = ready()
    if damage == "screen":
        event["screen_content"] = []
    elif damage == "state":
        event["game_state"] = None
    elif damage == "pending":
        del event["pending_request"]
    elif damage == "buttons":
        event["screen_content"]["buttons"] = [None]
    else:
        event["command_nonce"] = []
    before = deepcopy(state.get_state())
    with pytest.raises(ValueError):
        state.push_event(event)
    assert state.get_state() == before


def test_nonce_mismatch_is_not_a_restore_commit():
    state = GameState()
    begin(state)
    state.push_event(ready(nonce="wrong"))
    assert state.restoration["ready"] is False
    assert state.current_screen is None


def test_generation_barrier_failure_does_not_publish_a_begin(monkeypatch):
    state = GameState()
    monkeypatch.setattr(state, "_persist_transaction_meta", lambda **kwargs: False)
    with pytest.raises(TransactionJournalError):
        begin(state)
    assert state.restoration is None
    assert state.event_counter == 0 and state.reset_generation == 0


def test_load_barrier_serializes_act_admission_without_holding_state_lock(monkeypatch):
    state = GameState()
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    original = state._persist_transaction_meta

    def barrier(**kwargs):
        entered.set()
        assert release.wait(5)
        return original(**kwargs)

    monkeypatch.setattr(state, "_persist_transaction_meta", barrier)
    thread = threading.Thread(target=lambda: begin(state))
    thread.start()
    assert entered.wait(5)
    assert state.get_state()["restoration"] is None  # reads remain live during I/O
    results = []

    def submit():
        results.append(state.submit_command_with_ack({"name": "act", "nonce": "race",
                       "reset_generation": 0, "args": {"target": "1"}}))
        done.set()

    submitter = threading.Thread(target=submit)
    submitter.start()
    assert not done.wait(.05)
    release.set()
    thread.join(5)
    submitter.join(5)
    assert not thread.is_alive() and not submitter.is_alive()
    assert results[0][0] is False
    assert results[0][2]["reason"] == "stale_generation"


def test_receipt_and_restore_identity_memory_is_bounded():
    state = GameState()
    for index in range(80):
        applied(state, str(index), "nonce-" + str(index))
        begin(state, str(index), "nonce-" + str(index))
    assert len(state._load_applied_receipts) <= state._MAX_COMMAND_RESULT_NONCES
    assert len(state._seen_restorations) <= state._MAX_COMMAND_RESULT_NONCES
    assert state.restoration["applied"] is True


def test_passive_overlay_ready_uses_same_occurrence_accounting_as_live_scrape():
    state = GameState()
    begin(state)
    event = ready()
    event["screen_content"].update(overlay_screens=["log"], overlay_texts=["Restored log"],
        overlay_texts_by_screen={"log": ["Restored log"]}, overlay_generations={"log": "1"})
    state.push_event(event)
    assert state.current_screen["passive_overlay_snapshot"] is True
    state.push_event(dict(event["screen_content"], type="screen_content"))
    assert state.current_screen.get("passive_overlay_delta") == []


def test_reset_between_applied_receipt_and_begin_discards_old_application_proof():
    state = GameState()
    applied(state)
    assert state.reset()
    begin(state)
    assert state.restoration["applied"] is False
    assert state.restoration["reset_generation"] == state.reset_generation == 2


def test_seen_restore_begin_cannot_reopen_after_reset():
    state = GameState()
    begin(state)
    assert state.reset()
    counter, generation = state.event_counter, state.reset_generation
    begin(state)
    state.push_event(ready())
    assert state.restoration is None
    assert state.event_counter == counter and state.reset_generation == generation


def test_backlog_failure_is_checked_before_durable_load_barrier(monkeypatch):
    state = GameState()
    state._transaction_event_backlog = [("n", "line")] * state._MAX_TRANSACTION_EVENT_BACKLOG
    barriers = []
    monkeypatch.setattr(state, "_flush_transaction_events", lambda: False)
    monkeypatch.setattr(state, "_persist_transaction_meta", lambda **kwargs: barriers.append(kwargs) or True)
    with pytest.raises(TransactionJournalError):
        begin(state)
    assert barriers == []
    assert state.reset_generation == 0 and state.restoration is None


def test_committed_load_barrier_cannot_be_blocked_by_second_backlog_gate(monkeypatch):
    state = GameState()

    def barrier(**kwargs):
        # Another journal producer can fill the retry buffer while the
        # barrier's disk write runs. The committed generation still applies.
        state._transaction_event_backlog = [("n", "line")] * state._MAX_TRANSACTION_EVENT_BACKLOG
        return True

    monkeypatch.setattr(state, "_persist_transaction_meta", barrier)
    monkeypatch.setattr(state, "_flush_transaction_events", lambda: False)
    begin(state)
    assert state.reset_generation == 1
    assert state.restoration["reset_generation"] == 1


def test_ready_snapshot_is_atomic_and_owns_its_mutable_payload(monkeypatch):
    state = GameState()
    begin(state)
    inside, release, read_done = threading.Event(), threading.Event(), threading.Event()
    original = state._prepare_screen_content_locked

    def pause(screen):
        inside.set()
        assert release.wait(5)
        original(screen)

    monkeypatch.setattr(state, "_prepare_screen_content_locked", pause)
    payload = ready()
    writer = threading.Thread(target=lambda: state.push_event(payload))
    writer.start()
    assert inside.wait(5)
    snapshots = []

    def read():
        snapshots.append(state.get_state())
        read_done.set()

    reader = threading.Thread(target=read)
    reader.start()
    assert not read_done.wait(.05)
    release.set()
    writer.join(5)
    reader.join(5)
    assert not writer.is_alive() and not reader.is_alive()
    observed = snapshots[0]
    assert observed["restoration"]["ready"] is True
    assert observed["pending_request"]["choices"] == ["Continue", "Wait"]
    assert observed["game_state"]["stats"] == {"trust": 3}
    payload["game_state"]["stats"]["trust"] = 900
    payload["pending_request"]["choices"].clear()
    assert state.get_game_state()["stats"] == {"trust": 3}
    assert state.get_pending_request()["choices"] == ["Continue", "Wait"]


def test_snapshot_playback_settings_and_progress_are_authoritative():
    state = GameState()
    begin(state)
    event = ready()
    event["game_state"]["playback_config"] = {"auto_advance": False, "auto_advance_delay": 2}
    state.push_event(event)
    assert state.auto_advance is False and state.auto_advance_delay == 2
    # The title hold serves the restored run's final progress while Ren'Py
    # resets its store; an adapter game_terminal node freezes nothing.
    state.push_event({"type": "progress_change", "game_terminal": True})
    state.push_event({"type": "left_to_title"})
    state.push_event({"type": "game_state", "stats": {"trust": 0}})
    served = state.get_game_state()
    assert served["stats"] == {"trust": 3}
    assert served.get("progress_frozen") is True


@pytest.mark.parametrize("receipt_first", [False, True])
def test_normalized_applied_slot_survives_receipt_trimming(receipt_first):
    state = GameState()
    receipt = dict(type="command_result", command="load", success=True, nonce="load-1",
                   restore_id="restore-1", slot="1-my_save", presentation_ready=False)
    if receipt_first:
        state.push_event(dict(receipt))
    begin(state)
    if not receipt_first:
        state.push_event(dict(receipt))
    state.push_event(ready())
    state.transcript.clear()  # readiness must not depend on retained receipt rows
    assert state.get_state()["restoration"]["slot"] == "1-my_save"
    assert state.get_state()["restoration"]["applied"] is True


@pytest.mark.parametrize("supersede", ["next_load", "rollback", "start", "reset"])
@pytest.mark.parametrize("was_ready", [False, True])
def test_fresh_observer_can_prove_load_superseded_without_prior_observation(supersede, was_ready):
    state = GameState()
    applied(state)
    begin(state)
    if was_ready:
        state.push_event(ready())
    if supersede == "next_load":
        begin(state, "restore-2", "load-2")
        expected = "load"
    elif supersede == "rollback":
        state.push_event({"type": "game_resumed", "reason": "rollback"})
        expected = "rollback"
    elif supersede == "start":
        state.push_event({"type": "game_started"})
        expected = "game_started"
    else:
        assert state.reset()
        expected = "reset"
    state.transcript.clear()
    observed = state.get_state()
    invalidation, = observed["restoration_invalidations"]
    assert invalidation["command_nonce"] == "load-1"
    assert invalidation["restore_id"] == "restore-1"
    assert invalidation["superseded"] is True
    assert invalidation["superseded_by"] == expected
    assert invalidation["superseded_generation"] == observed["reset_generation"]
    assert invalidation["ready"] is was_ready


def test_prebegin_reset_does_not_invent_load_supersession():
    state = GameState()
    applied(state)
    assert state.reset()
    assert state.get_state()["restoration_invalidations"] == []
    begin(state)
    assert state.get_state()["restoration_invalidations"] == []


def test_restoration_invalidation_memory_is_bounded():
    state = GameState()
    for index in range(80):
        begin(state, str(index), "n-" + str(index))
        state.push_event({"type": "game_resumed", "reason": "rollback"})
    assert len(state.get_state()["restoration_invalidations"]) == state._MAX_COMMAND_RESULT_NONCES
    assert state.get_state()["restoration_invalidations"][-1]["command_nonce"] == "n-79"


def test_state_contains_same_commit_screen_and_game_state():
    state = GameState()
    begin(state)
    assert state.get_state()["screen"] is None
    event = ready()
    event["screen_content"].update(modal_screens=["console"], overlay_active=True,
                                   overlay_texts=["A restored terminal"])
    state.push_event(event)
    snapshot = state.get_state()
    assert snapshot["screen"]["modal_screens"] == ["console"]
    assert snapshot["screen"]["_seq"] == snapshot["game_state"]["_seq"]
    assert snapshot["screen"]["_seq"] == snapshot["restoration"]["ready_seq"]
    state.push_event({"type": "screen_content", "screens": ["other"]})
    assert snapshot["screen"]["modal_screens"] == ["console"]


def load_command(state, nonce="load-1"):
    return {"name": "load", "nonce": nonce, "args": {"slot": "1-save"},
            "instance_id": state.instance_id, "reset_generation": state.reset_generation}


@pytest.mark.parametrize("field,reason", [("nonce", "missing_nonce"),
    ("instance_id", "missing_instance"), ("reset_generation", "missing_generation")])
def test_public_load_admission_requires_nonce_and_identity(field, reason):
    state = GameState()
    command = load_command(state)
    del command[field]
    success, _, ack = state.submit_command_with_ack(command)
    assert not success and ack["reason"] == reason
    assert state.pending_commands == []


@pytest.mark.parametrize("changed", ["instance", "generation"])
def test_load_admission_rejects_replacement_after_client_preflight(changed):
    state = GameState()
    command = load_command(state)
    if changed == "instance":
        state = GameState()
        expected = "stale_game_instance"
    else:
        assert state.reset()
        expected = "stale_generation"
    success, _, ack = state.submit_command_with_ack(command)
    assert not success and ack["reason"] == expected
    assert state.pending_commands == []


def test_load_retry_before_or_after_queue_consumption_deduplicates_same_nonce():
    state = GameState()
    command = load_command(state)
    assert state.submit_command_with_ack(command)[0]
    assert state.submit_command_with_ack(dict(command))[0]
    assert len(state.pending_commands) == 1
    assert state.consume_command()["nonce"] == "load-1"
    # No receipt or timeline change proves execution. Identical same-epoch
    # delivery is safe: the shim deduplicates the retained nonce if received.
    assert state.submit_command_with_ack(dict(command))[0]
    assert len(state.pending_commands) == 1
    assert state.consume_command() is None  # Retry waits for the reservation.
    state._recent_command_nonces["load-1"]["reserved_at"] -= 6
    assert state.consume_command()["nonce"] == "load-1"


@pytest.mark.parametrize("begin_arrived", [False, True])
def test_applied_same_nonce_retry_never_requeues_even_after_generation_change(begin_arrived):
    state = GameState()
    command = load_command(state)
    assert state.submit_command_with_ack(command)[0]
    state.consume_command()
    applied(state)
    if begin_arrived:
        begin(state)
        state.push_event(ready())
    assert state.submit_command_with_ack(dict(command))[0]
    assert state.pending_commands == []


def test_retry_cannot_rebind_an_accepted_load_to_new_generation_or_arguments():
    state = GameState()
    command = load_command(state)
    assert state.submit_command_with_ack(command)[0]
    state.consume_command()
    applied(state)
    begin(state)
    for changed in (dict(command, args={"slot": "1-other"}),
                    dict(command, reset_generation=state.reset_generation)):
        success, _, ack = state.submit_command_with_ack(changed)
        assert not success and ack["reason"] == "load_retry_payload_mismatch"
    assert state.pending_commands == []


def test_accepted_load_without_execution_proof_cannot_reexecute_after_reset():
    state = GameState()
    command = load_command(state)
    assert state.submit_command_with_ack(command)[0]
    state.consume_command()
    assert state.reset()
    success, _, ack = state.submit_command_with_ack(command)
    assert success  # accepted previously; bare reset cannot prove supersession
    assert state.pending_commands == []


def test_evicted_load_nonce_with_retained_application_proof_never_executes_again():
    state = GameState()
    command = load_command(state)
    assert state.submit_command_with_ack(command)[0]
    state.consume_command()
    applied(state)
    begin(state)
    state.push_event(ready())
    state._recent_command_nonces.clear()
    success, _, ack = state.submit_command_with_ack(load_command(state))
    assert not success and ack["reason"] == "load_already_applied"
    assert state.pending_commands == []


def test_concurrent_load_admission_cannot_cross_a_committing_load_barrier(monkeypatch):
    state = GameState()
    command = load_command(state, "new-load")
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    original = state._persist_transaction_meta

    def barrier(**kwargs):
        entered.set()
        assert release.wait(5)
        return original(**kwargs)

    monkeypatch.setattr(state, "_persist_transaction_meta", barrier)
    boundary = threading.Thread(target=lambda: begin(state))
    boundary.start()
    assert entered.wait(5)
    results = []

    def submit():
        results.append(state.submit_command_with_ack(command))
        done.set()

    caller = threading.Thread(target=submit)
    caller.start()
    assert not done.wait(.05)
    release.set()
    boundary.join(5)
    caller.join(5)
    assert not boundary.is_alive() and not caller.is_alive()
    assert results[0][0] is False and results[0][2]["reason"] == "stale_generation"
    assert state.pending_commands == []


@pytest.mark.parametrize("boundary", ["reset", "rollback", "load", "game_started"])
def test_unconsumed_load_cancelled_by_boundary_is_not_acknowledged_forever(boundary):
    state = GameState()
    command = load_command(state)
    assert state.submit_command_with_ack(command)[0]
    # First acceptance response is lost. Before /command consumes it, the
    # timeline changes and discards the queued operation.
    if boundary == "reset":
        assert state.reset()
    elif boundary == "game_started":
        state.push_event({"type": "game_started"})
    elif boundary == "load":
        begin(state, "native-load", None)
    else:
        state.push_event({"type": "game_resumed", "reason": "rollback"})
    success, _, ack = state.submit_command_with_ack(command)
    assert not success and ack["reason"] == "load_superseded_before_dispatch"
    assert ack["delivery"] == "not_sent" and ack["retry_safe"] is True
    invalidation, = state.get_state()["restoration_invalidations"]
    assert invalidation["command_nonce"] == "load-1"
    assert invalidation["dispatch_started"] is False
    assert invalidation["applied"] is False
    assert invalidation["restore_id"] is None
    assert state.pending_commands == []


def test_requeued_already_consumed_load_is_not_falsely_cancelled_by_own_reset():
    state = GameState()
    command = load_command(state)
    assert state.submit_command_with_ack(command)[0]
    assert state.consume_command()["nonce"] == "load-1"
    # The shim may now be applying the original while transport retries put
    # another copy in the queue. Its load reset discards that copy only.
    assert state.submit_command_with_ack(command)[0]
    assert len(state.pending_commands) == 1
    assert state.reset()
    assert state.get_state()["restoration_invalidations"] == []
    assert state.submit_command_with_ack(command)[0]
    assert state.pending_commands == []
    applied(state)
    begin(state)
    state.push_event(ready())
    assert state.restoration["applied"] and state.restoration["ready"]
