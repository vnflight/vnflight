"""Host edges: retired-instance act receipts, log rotation."""
import pytest

from test_bridge_http import provisioned_bridge, _assign_slot  # noqa: F401
from credential_helpers import shim_request
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def _claim(bridge, slot, instance, replaces=None):
    client = bridge.clients[slot]
    code, _ = shim_request(client, 'POST', client.bridge_url + '/slots/assign', dict(
        game_id=client.fixture_game_id, game_pid=client.fixture_game_pid,
        launch_id=client.credential.binding.game_launch_id,
        shim_protocol_version=SHIM_PROTOCOL_VERSION, shim_instance=instance, replaces=replaces))
    return code


def _send(bridge, slot, instance, seq, *, route='event', kind='narration', **extra):
    body = dict(type=kind, text='row-%s' % seq, _shim_instance=instance, _source_seq=seq, _source_lane='story')
    body.update(extra)
    return bridge.post('/%s/%s' % (slot, route), body)


def _fresh_instance(bridge, name):
    slot = _assign_slot(bridge)
    gs = bridge.manager.get(slot)
    assert _claim(bridge, slot, name, gs._shim_transport.instance) == 200
    assert _send(bridge, slot, name, 1, route='reset')[0] == 200
    return slot, bridge.manager.get(slot)


def test_a_replaced_instance_late_act_receipt_still_confirms_the_act(provisioned_bridge):
    slot, gs = _fresh_instance(provisioned_bridge, 'before-restart')
    ok, message, _ = gs.submit_command_with_ack({
        'name': 'act', 'args': {'index': 1, 'decision': gs.get_state()['decision']},
        'nonce': 'across-restart', 'reset_generation': gs.reset_generation})
    assert ok is True, message
    assert gs.consume_command()['nonce'] == 'across-restart'
    # The game restarts in place: a new shim instance claims the same
    # reservation and resets the stream before the old receipt arrives.
    assert _claim(provisioned_bridge, slot, 'after-restart', 'before-restart') == 200
    assert _send(provisioned_bridge, slot, 'after-restart', 1, route='reset')[0] == 200
    record = gs.get_action_transaction('across-restart')
    assert record['outcome_unconfirmed'] is True and record['transaction_state'] == 'failed', record
    before = len(gs.transcript)

    code, body, _ = _send(provisioned_bridge, slot, 'before-restart', 2, kind='command_result',
                          command='act', nonce='across-restart', success=True, resolved_as='choice')
    assert code == 200 and body.get('status') == 'ignored', body
    record = gs.get_action_transaction('across-restart')
    assert record['outcome_unconfirmed'] is False and record['late_outcome_confirmed'] is True, record
    assert record['transaction_state'] == 'settled'
    gs._durability.barrier(timeout=3)
    with open(gs._transaction_log_path, encoding='utf-8') as journal:
        assert '"late_outcome_confirmed": true' in journal.read()
    # Confirm-only: the retired instance's row adds nothing else to the stream.
    assert len(gs.transcript) == before
    assert gs.consume_command() is None


def test_a_surface_queued_while_the_log_rotates_starts_the_new_file_in_full(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from threading import Thread
    from vnflight.bridge import GameState
    game = GameState(storage_dir=str(tmp_path))
    surface = dict(type="game_state", screen_buttons=[dict(label="Map")])
    game.push_event(dict(surface))
    old_path = game._log_path
    open_log = game._open_log

    def enqueue_next_surface():
        with game._lock:
            game._log_event(dict(surface, _seq=3))

    def open_log_during_next_event():
        open_log()
        # The flush has taken its batch; a new surface is queued before the
        # old file rotates.
        thread = Thread(target=enqueue_next_surface)
        thread.start()
        thread.join(timeout=3)
        assert not thread.is_alive()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(game, "_open_log", open_log_during_next_event)
            patch.setattr(game, "_MAX_LOG_BYTES", 0)
            game.push_event(dict(type="narration", text="A line."))
        game._flush_log()
        assert game._log_path != old_path
        rows = [json.loads(line) for line in Path(game._log_path).read_text(encoding="utf-8").splitlines()]
        assert rows[0].get("screen_buttons") == surface["screen_buttons"], rows
    finally:
        game._close_log()


def test_log_rotation_follows_the_written_size(tmp_path, monkeypatch):
    from vnflight.bridge import GameState
    game = GameState(storage_dir=str(tmp_path))
    try:
        monkeypatch.setattr(game, "_MAX_LOG_BYTES", 10 ** 6)
        game.push_event(dict(type="narration", text="Short."))
        first = game._log_path
        game.push_event(dict(type="narration", text="Still short."))
        assert game._log_path == first
        monkeypatch.setattr(game, "_MAX_LOG_BYTES", 1)
        game.push_event(dict(type="narration", text="Fills it."))
        assert game._log_file is None  # rotated after the batch that filled it
        game.push_event(dict(type="narration", text="Next file."))
        assert game._log_path not in (None, first)
    finally:
        game._close_log()


@pytest.mark.parametrize("receipt_first", [False, True])
def test_a_replaced_instance_receipt_settles_the_act_on_either_side_of_the_reset(
        provisioned_bridge, receipt_first):
    bridge = provisioned_bridge
    slot, gs = _fresh_instance(bridge, "old-shim")
    ok, message, _ = gs.submit_command_with_ack({
        "name": "act", "args": {"index": 1, "decision": gs.get_state()["decision"]},
        "nonce": "clicked-once", "reset_generation": gs.reset_generation})
    assert ok, message
    assert gs.consume_command()["nonce"] == "clicked-once"
    assert _claim(bridge, slot, "new-shim", "old-shim") == 200

    def receipt():
        return _send(bridge, slot, "old-shim", 2, kind="command_result", command="act",
                     nonce="clicked-once", success=True, resolved_as="choice")

    def reset():
        return _send(bridge, slot, "new-shim", 1, route="reset")

    for step in ((receipt, reset) if receipt_first else (reset, receipt)):
        assert step()[0] == 200
    record = gs.get_action_transaction("clicked-once")
    assert record["transaction_state"] == "settled", record
    assert not record.get("outcome_unconfirmed")
    # The old instance's receipt is not part of the new run's story.
    assert not any(row.get("nonce") == "clicked-once" and row.get("type") == "command_result"
                   for row in gs.transcript)


def _take_over(bridge):
    slot, gs = _fresh_instance(bridge, "previous")
    ok, message, _ = gs.submit_command_with_ack({
        "name": "act", "args": {"index": 1, "decision": gs.get_state()["decision"]},
        "nonce": "clicked-once", "reset_generation": gs.reset_generation})
    assert ok, message
    assert gs.consume_command()["nonce"] == "clicked-once"
    assert _claim(bridge, slot, "replacement", "previous") == 200
    return slot, gs


@pytest.mark.parametrize("receipt_first", [True, False])
def test_a_replaced_instance_uncertain_click_stays_unconfirmed(provisioned_bridge, receipt_first):
    bridge = provisioned_bridge
    slot, gs = _take_over(bridge)

    def receipt():
        return _send(bridge, slot, "previous", 2, kind="command_result", command="act",
                     nonce="clicked-once", success=False, execution_pending=False, execution_applied=True,
                     reason="click_outcome_unconfirmed", outcome_unconfirmed=True,
                     mutation_may_have_applied=True, retry_safe=False)

    def reset():
        return _send(bridge, slot, "replacement", 1, route="reset")

    for step in ((receipt, reset) if receipt_first else (reset, receipt)):
        assert step()[0] == 200
    record = gs.get_action_transaction("clicked-once")
    assert record["outcome_unconfirmed"] is True and not record.get("late_outcome_confirmed"), record
    assert record["transaction_state"] == "failed"


def test_a_replaced_instance_confirmed_success_survives_freeing_the_slot(provisioned_bridge):
    bridge = provisioned_bridge
    slot, gs = _take_over(bridge)
    assert _send(bridge, slot, "previous", 2, kind="command_result", command="act",
                 nonce="clicked-once", success=True, resolved_as="choice")[0] == 200
    assert gs.get_action_transaction("clicked-once")["transaction_state"] == "settled"
    assert gs.consume_command() is None  # The settled act is never served again.
    assert bridge.manager.free(slot)
    record = bridge.manager.get_transaction_archive(slot).get_action_transaction("clicked-once")
    assert (record["transaction_state"], record.get("success"), record.get("error")) == ("settled", True, None)


def _dispatched(bridge, instance="previous", nonce="open-menu"):
    slot, gs = _fresh_instance(bridge, instance)
    ok, detail, _ = gs.submit_command_with_ack({
        "name": "act", "args": {"index": 1, "decision": gs.get_state()["decision"]},
        "nonce": nonce, "reset_generation": gs.reset_generation})
    assert ok, detail
    assert gs.consume_command()["nonce"] == nonce
    return slot, gs


@pytest.mark.parametrize("replaced", [False, True])
def test_a_later_failure_corrects_a_provisional_menu_entry(provisioned_bridge, replaced):
    bridge = provisioned_bridge
    slot, gs = _dispatched(bridge)
    gs._durability.barrier(timeout=3)
    if replaced:
        assert _claim(bridge, slot, "replacement", "previous") == 200

    def receipt(seq, **fields):
        code, body, _ = _send(bridge, slot, "previous", seq, kind="command_result", command="act",
                              nonce="open-menu", execution_pending=False, **fields)
        assert code == 200, body

    receipt(2, success=True, navigation_entered=True, resolved_as="button", interaction_type="nav")
    gs._durability.barrier(timeout=3)
    provisional = gs.get_action_transaction("open-menu")
    assert provisional["receipt_position"] == ["previous", 2], provisional
    assert provisional.get("success") is True, provisional
    receipt(3, success=False, reason="native_exception", error="Native menu failed on return.")
    gs._durability.barrier(timeout=3)
    if replaced:
        assert _send(bridge, slot, "replacement", 1, route="reset")[0] == 200
    record = gs.get_action_transaction("open-menu")
    assert (record["transaction_state"], record.get("error")) == ("failed", "Native menu failed on return.")


def test_a_repeated_replaced_instance_receipt_is_recorded_once(provisioned_bridge):
    bridge = provisioned_bridge
    slot, gs = _dispatched(bridge)
    assert _claim(bridge, slot, "replacement", "previous") == 200
    assert _send(bridge, slot, "replacement", 1, route="reset")[0] == 200

    def receipt():
        return _send(bridge, slot, "previous", 2, kind="command_result", command="act",
                     nonce="open-menu", success=False, execution_pending=False, execution_applied=True,
                     reason="click_outcome_unconfirmed", outcome_unconfirmed=True,
                     mutation_may_have_applied=True, retry_safe=False)

    assert receipt()[0] == 200
    first = gs.get_action_transaction("open-menu")
    assert receipt()[0] == 200
    second = gs.get_action_transaction("open-menu")
    assert first["outcome_unconfirmed"] and second["outcome_unconfirmed"]
    assert second["delivery_end"] == first["delivery_end"]
    assert second["receipt_position"] == first["receipt_position"] == ["previous", 2]


@pytest.mark.parametrize("receipt_first", [True, False])
def test_a_replaced_instance_failed_click_after_its_hover_stays_unconfirmed(provisioned_bridge, receipt_first):
    from vnflight.action_outcome import action_outcome
    bridge = provisioned_bridge
    slot, gs = _dispatched(bridge)
    assert _claim(bridge, slot, "replacement", "previous") == 200

    def receipt():
        return _send(bridge, slot, "previous", 2, kind="command_result", command="act",
                     nonce="open-menu", success=False, execution_pending=False,
                     reason="click_failed", error="The click did not complete.",
                     mutation_may_have_applied=True, target_hovered=True, retry_safe=False)

    def reset():
        return _send(bridge, slot, "replacement", 1, route="reset")

    for step in ((receipt, reset) if receipt_first else (reset, receipt)):
        assert step()[0] == 200
    record = gs.get_action_transaction("open-menu")
    assert record["outcome_unconfirmed"] is True and not record.get("late_outcome_confirmed"), record
    assert action_outcome(record) == "unconfirmed"
    # A compacted tombstone still reads the same.
    with gs._lock:
        live = gs._act_transactions["open-menu"]
        live["drain_index"] = gs._transaction_event_total(live)
        assert gs._compact_transaction_locked(live)
        tombstone = dict(live)
    assert tombstone["mutation_may_have_applied"] is True and tombstone["target_hovered"] is True
    assert action_outcome(tombstone) == "unconfirmed"


_UNCERTAIN_CLICK = dict(success=False, execution_applied=True, reason="click_outcome_unconfirmed",
                        outcome_unconfirmed=True, mutation_may_have_applied=True, retry_safe=False)
# Each step: (outbox position, receipt fields). The same position twice is a resent receipt.
_RECEIPT_SEQUENCES = {
    "menu_opened_then_failed": [
        (2, dict(success=True, navigation_entered=True, resolved_as="button", interaction_type="nav")),
        (3, dict(success=False, reason="native_exception", error="Native menu failed on return."))],
    "uncertain_click_resent": [(2, _UNCERTAIN_CLICK), (2, _UNCERTAIN_CLICK)],
    "failed_after_hover": [
        (2, dict(success=False, reason="click_failed", error="The click did not complete.",
                 mutation_may_have_applied=True, target_hovered=True, retry_safe=False))],
    "frame_pending_then_lost": [
        (2, dict(success=True, interaction_type="other", resolved_as="button", execution_applied=True,
                 click_executed=True, click_render_pending=True)),
        (3, dict(success=False, execution_applied=True, click_executed=True, observation_unconfirmed=True,
                 retry_safe=False, click_render_pending=False, reason="click_render_unconfirmed",
                 observation_reason="click_scope_lost", error="Click ran; no confirming frame."))],
    # The reader acknowledges the first receipt before the correction arrives.
    "frame_pending_read_then_lost": [
        (2, dict(success=True, interaction_type="other", resolved_as="button", execution_applied=True,
                 click_executed=True, click_render_pending=True)),
        ("read", None),
        (3, dict(success=False, execution_applied=True, click_executed=True, observation_unconfirmed=True,
                 retry_safe=False, click_render_pending=False, reason="click_render_unconfirmed",
                 observation_reason="click_scope_lost", error="Click ran; no confirming frame."))],
    # No correction ever comes: the live bridge fails the observation when no
    # frame shows the click; a retired timeline can show none.
    "frame_pending_only": [
        (2, dict(success=True, execution_pending=True, interaction_type="other", resolved_as="button")),
        (3, dict(success=True, interaction_type="other", resolved_as="button", execution_applied=True,
                 click_executed=True, click_render_pending=True)),
        ("no_frame", None)],
}
# Rows that are not comparable: a retired instance's announcement
# (execution_pending) carries no outcome and is not recorded, and a read
# transaction that ended is compacted, its rows dropped (the live one is
# still open when read).
_RECEIPT_COUNT_DIFFERS = {"frame_pending_only", "frame_pending_read_then_lost"}


def _receipt_outcome(bridge, sequence, mode):
    """Deliver a receipt sequence from the shim that ran the act; mode says when
    a replacement instance claims the slot and resets it."""
    from vnflight.action_outcome import action_outcome
    slot, gs = _dispatched(bridge)

    def replace():
        assert _claim(bridge, slot, "replacement", "previous") == 200

    def reset():
        assert _send(bridge, slot, "replacement", 1, route="reset")[0] == 200

    if mode in ("before_reset", "after_reset"):
        replace()
    if mode == "after_reset":
        reset()
    receipts_sent = 0
    for position, fields in sequence:
        if position == "read":
            record = gs.get_action_transaction("open-menu")
            assert gs.acknowledge_action_events("open-menu", record["delivery_end"])
            continue
        if position == "no_frame":
            gs._CLICK_RENDER_OBSERVATION_TIMEOUT = 0
            continue
        if mode == "between" and receipts_sent == 1:
            replace()
        receipts_sent += 1
        assert _send(bridge, slot, "previous", position, kind="command_result", command="act",
                     nonce="open-menu", _source_id="previous", **dict(dict(execution_pending=False), **fields))[0] == 200
    if mode == "between" and receipts_sent == 1:
        replace()
    if mode in ("before_reset", "between"):
        reset()
    record = gs.get_action_transaction("open-menu")
    with gs._lock:
        receipts = sum(1 for row in gs._act_transactions["open-menu"].get("events", ())
                       if row.get("type") == "command_result")
    return dict(verdict=action_outcome(record), state=record["transaction_state"],
                error=record.get("error"), reason=record.get("reason"),
                click_render_pending=record.get("click_render_pending"), receipts=receipts)


@pytest.mark.parametrize("mode", ["before_reset", "after_reset", "between"])
@pytest.mark.parametrize("name", sorted(_RECEIPT_SEQUENCES))
def test_a_replaced_instance_receipt_reads_as_the_live_one(provisioned_bridge, name, mode):
    sequence = _RECEIPT_SEQUENCES[name]
    live = _receipt_outcome(provisioned_bridge, sequence, "live")
    replaced = _receipt_outcome(provisioned_bridge, sequence, mode)
    if name in _RECEIPT_COUNT_DIFFERS:
        live.pop("receipts")
        replaced.pop("receipts")
    assert replaced == live


@pytest.mark.parametrize("replaced", [False, True])
def test_receipt_fields_cannot_overwrite_the_bridge_receipt_bookkeeping(provisioned_bridge, replaced):
    bridge = provisioned_bridge
    slot, gs = _dispatched(bridge)
    if replaced:
        assert _claim(bridge, slot, "replacement", "previous") == 200
    assert _send(bridge, slot, "previous", 2, kind="command_result", command="act", nonce="open-menu",
                 execution_pending=False, success=True, resolved_as="button",
                 receipt_position=["previous", 99], retired_reason="from the receipt",
                 late_outcome_confirmed=False)[0] == 200
    record = gs.get_action_transaction("open-menu")
    assert record["receipt_position"] == ["previous", 2]
    assert record.get("retired_reason") != "from the receipt"
    assert record.get("late_outcome_confirmed") is (True if replaced else None)
    # A repeat is still recognised by the bridge's own position.
    assert _send(bridge, slot, "previous", 3, kind="command_result", command="act", nonce="open-menu",
                 execution_pending=False, success=False, reason="native_exception",
                 error="Failed on return.")[0] == 200
    assert gs.get_action_transaction("open-menu")["transaction_state"] == "failed"


def test_a_single_late_receipt_with_its_frame_pending_is_not_confirmed(provisioned_bridge):
    from vnflight.action_outcome import action_outcome
    bridge = provisioned_bridge
    slot, gs = _dispatched(bridge)
    assert _claim(bridge, slot, "replacement", "previous") == 200
    assert _send(bridge, slot, "previous", 2, kind="command_result", command="act", nonce="open-menu",
                 execution_pending=False, success=True, interaction_type="other", resolved_as="button",
                 execution_applied=True, click_executed=True, click_render_pending=True)[0] == 200
    record = gs.get_action_transaction("open-menu")
    assert action_outcome(record) == "unconfirmed" and record["reason"] == "click_render_unconfirmed"
    assert record["late_outcome_confirmed"] is False and record["click_executed"] is True


def test_a_replaced_instance_receipt_rows_are_journalled_and_reload_in_order(provisioned_bridge):
    import json
    bridge = provisioned_bridge
    slot, gs = _dispatched(bridge)
    assert _claim(bridge, slot, "replacement", "previous") == 200
    for position, fields in _RECEIPT_SEQUENCES["frame_pending_then_lost"]:
        assert _send(bridge, slot, "previous", position, kind="command_result", command="act",
                     nonce="open-menu", execution_pending=False, **fields)[0] == 200
    gs._durability.barrier(timeout=3)
    with open(gs._transaction_log_path, encoding="utf-8") as journal:
        rows = [json.loads(line) for line in journal if line.strip()]
    receipts = [row["event"] for row in rows if row.get("journal_type") == "act_transaction_event"
                and row["event"].get("type") == "command_result"]
    assert [row["_source_seq"] for row in receipts] == [2, 3]
    story = dict(type="dialogue", text="Before.", action_id=receipts[0]["action_id"], _seq=5)
    reloaded = gs._deduplicate_journal_events([story] + receipts + receipts)
    assert [row.get("_source_seq") for row in reloaded] == [None, 2, 3]


def test_a_live_receipt_the_rule_ignores_is_not_recorded():
    from vnflight.bridge import GameState
    gs = GameState()
    gs.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "once", "reset_generation": 0})
    gs.consume_command()
    source = dict(_shim_instance="shim", _source_id="shim", _source_lane="story")
    gs.push_event(dict(source, _source_seq=4, type="command_result", command="act", nonce="once",
                       success=True, execution_pending=False, resolved_as="button"))
    with gs._lock:
        gs._settle_transaction_locked(gs._act_transactions["once"])
    # A settled act whose frame is not pending keeps its outcome: a later
    # observation failure is not applied, so it is not the act's row either.
    late = dict(source, _source_seq=5, type="command_result", command="act", nonce="once", success=False,
                execution_pending=False, observation_unconfirmed=True, reason="click_render_unconfirmed")
    gs.push_event(late)
    record = gs.get_action_transaction("once")
    assert record["transaction_state"] == "settled"
    with gs._lock:
        rows = [row for row in gs._act_transactions["once"].get("events", ())
                if row.get("type") == "command_result"]
    assert len(rows) == 1, rows


@pytest.mark.parametrize("ran_before_replacement", [False, True])
@pytest.mark.parametrize("ending", ["reset", "free"])
def test_an_unobserved_click_ends_unconfirmed_however_its_timeline_ends(
        provisioned_bridge, ran_before_replacement, ending):
    from vnflight.action_outcome import action_outcome
    bridge = provisioned_bridge
    slot, gs = _dispatched(bridge)

    def receipt(position, **fields):
        assert _send(bridge, slot, "previous", position, _source_id="previous", timeline_serial=0,
                     kind="command_result", command="act", nonce="open-menu", **fields)[0] == 200

    receipt(2, success=True, execution_pending=True, resolved_as="button", interaction_type="other")

    def click_ran():
        receipt(3, success=True, execution_pending=False, resolved_as="button", interaction_type="other",
                click_executed=True, execution_applied=True, click_render_pending=True)

    if ran_before_replacement:
        click_ran()
    assert _claim(bridge, slot, "replacement", "previous") == 200
    if not ran_before_replacement:
        click_ran()
    if ending == "reset":
        assert _send(bridge, slot, "replacement", 1, route="reset")[0] == 200
        record = gs.get_action_transaction("open-menu")
    else:
        assert bridge.manager.free(slot)
        record = bridge.manager.get_transaction_archive(slot).get_action_transaction("open-menu")
    assert record["click_executed"] is True
    assert (action_outcome(record), record.get("click_render_pending")) == ("unconfirmed", False), record
