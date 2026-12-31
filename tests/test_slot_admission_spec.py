"""Contract and property specifications for zero-callback slot admission decisions.

Covers deterministic operations in ``vnflight.slot_admission`` and their
integration seams in ``vnflight.bridge.GameState``:
- transaction event attribution, command supersession, and held-line / settle observation,
- generic command submission, replay windows, admission trimming, and read-only observation,
- act envelope preparation, decision bindings, currency checks, and three-stage admission,
- stale lease/queue expiry sweeps, FIFO queue consumption leases, and dispatch finalization.
"""
from __future__ import annotations

from collections import OrderedDict
import copy
import time
from types import SimpleNamespace
import typing
from typing import Any
from unittest.mock import patch

from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from vnflight.action_outcome import DELIVERY_NOT_SENT
from vnflight.action_surface import (
    CHOICE_CONTENT_LABEL_FIELDS, CHOICE_CONTENT_VOLATILE_FIELDS, action_request_signature,
    action_screen_signature, actionable_request_content_signature, choice_screen_content_signature,
    interaction_fingerprint, normalize_choice_content_label, project_choice_content_items,
)
from vnflight.admission_outcome import SlotLifecycle
from vnflight.bridge import GameState
from vnflight.decision import decision_interactions, decision_target_key
from vnflight.reservations import Busy, ReservationError
from vnflight.shim_schema import ACTIONABLE_ITEM_FIELDS, ACTIONABLE_REQUEST_TARGET_FIELDS
import vnflight.slot_admission as sa
from vnflight.slot_transactions import command_replay_signature, settle_transaction_record


def _slot(**overrides: Any) -> Any:
    """Lightweight in-memory GameState double with zero background threads or disk handles."""
    transport = SimpleNamespace(
        instance=overrides.pop("shim_instance", "shim-1"),
        positions={"story": overrides.pop("story_lane_position", 0)},
    )
    slot = SimpleNamespace(
        slot_id=1,
        instance_id="inst-1",
        reset_generation=2,
        lifecycle=SlotLifecycle.OPEN,
        _slot_phase=SlotLifecycle.OPEN,
        _generation_fence=None,
        status="running",
        _STREAM_CLOSED_MESSAGE="Stream closed.",
        event_counter=42,
        _next_action_id=1,
        pending_request=None,
        current_game_state=None,
        current_screen=None,
        current_context=None,
        restoration=None,
        pending_commands=[],
        _MAX_PENDING_COMMANDS=8,
        _MAX_COMMAND_NONCES=32,
        _MAX_COMMAND_RESULT_NONCES=64,
        _QUEUED_COMMAND_MAX_AGE=20.0,
        _ACTION_LEASE_TTL=15.0,
        _ACTION_LEASE_RESERVE_DELAY=2.0,
        _ACTION_POST_SETTLE_MAX_EVENTS=25,
        _ACTION_POST_SETTLE_GRACE=5.0,
        _ACTION_SETTLE_GRACE=1.0,
        _ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE=1.0,
        _ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE=1.0,
        _ACTIONABLE_ITEM_FIELDS=ACTIONABLE_ITEM_FIELDS,
        _ACTIONABLE_REQUEST_TARGET_FIELDS=ACTIONABLE_REQUEST_TARGET_FIELDS,
        _act_transactions=OrderedDict(),
        _offloaded_transaction_nonces=OrderedDict(),
        _recent_command_nonces=OrderedDict(),
        _delivered_command_result_nonces=OrderedDict(),
        _delivered_source_events=OrderedDict(),
        _restoration_invalidations=OrderedDict(),
        _load_applied_receipts=OrderedDict(),
        _rewind_landings=OrderedDict(),
        _target_occurrences={},
        _command_replay_floor=1,
        _command_timeline_floor=0,
        _command_settings_floor=0,
        _command_replay_epoch=5,
        _back_epoch=3,
        _back_dispatch_serial=0,
        _last_lease_stamp=0.0,
        _shim_transport=transport,
        _shim_timeline_serial=2,
        _shim_interaction_owner="story",
        _active_action_nonce=None,
        _last_settled_action_nonce=None,
        _last_settled_at=None,
        _post_settle_events=0,
        transcript=[],
    )
    retained_results = overrides.pop("retained_results", {})
    exit_error = overrides.pop("exit_error", None)
    explicit_interactions = overrides.pop("interactions", None)
    stream_closed_flag = overrides.pop("stream_closed", None)

    slot._stream_closed_locked = lambda: (
        stream_closed_flag if stream_closed_flag is not None else slot.status == "ended"
    )
    slot._command_nonce_conflict_locked = lambda name, nonce: (
        (nonce in slot._recent_command_nonces or nonce in retained_results)
        if name == "act"
        else (nonce in slot._act_transactions or nonce in slot._offloaded_transaction_nonces)
    )
    slot._retained_command_result_locked = lambda nonce, include_cancellation=True: (
        retained_results.get(nonce) or slot._delivered_command_result_nonces.get(nonce)
    )
    slot._command_result_view_locked = lambda rcpt: dict(rcpt)
    slot._decision_interactions_locked = lambda: (
        list(explicit_interactions)
        if explicit_interactions is not None
        else decision_interactions({
            "game_state": slot.current_game_state,
            "pending_request": slot.pending_request,
            "screen": dict(slot.current_screen or {}, interactions=[]),
            "context": slot.current_context,
        })
    )
    slot._action_screen_signature = action_screen_signature
    slot._action_request_signature = action_request_signature
    slot._actionable_request_content_signature = lambda req: actionable_request_content_signature(
        req, item_fields=ACTIONABLE_ITEM_FIELDS, target_fields=ACTIONABLE_REQUEST_TARGET_FIELDS,
        project_request=GameState._actionable_request_surface,
    )
    slot._choice_screen_content_signature = lambda scr: choice_screen_content_signature(
        scr, item_fields=ACTIONABLE_ITEM_FIELDS, volatile_fields=CHOICE_CONTENT_VOLATILE_FIELDS,
        label_fields=CHOICE_CONTENT_LABEL_FIELDS,
        project_items=lambda items: project_choice_content_items(
            items, item_fields=ACTIONABLE_ITEM_FIELDS, volatile_fields=CHOICE_CONTENT_VOLATILE_FIELDS,
            label_fields=CHOICE_CONTENT_LABEL_FIELDS, normalize_label=normalize_choice_content_label,
        ),
    )
    slot._dispatch_exit_error_locked = lambda: exit_error
    slot._evict_transactions_locked = lambda: None
    slot._mark_settled_locked = lambda nonce, settled_at=None: setattr(
        slot, "_last_settled_action_nonce", nonce
    )

    def _settle_tx(rec: dict[str, Any], settled_at: float | None = None) -> None:
        settle_transaction_record(rec)
        if slot._active_action_nonce == rec.get("action_nonce"):
            slot._active_action_nonce = None

    slot._settle_transaction_locked = _settle_tx

    def _apply_retired(retired: list[dict[str, Any]]) -> None:
        gone = {r["nonce"] for r in retired}
        for rcpt in retired:
            acc = slot._recent_command_nonces.get(rcpt["nonce"])
            if acc is not None:
                acc["cancelled_result"] = rcpt
            slot._delivered_command_result_nonces[rcpt["nonce"]] = dict(rcpt)
        slot.pending_commands[:] = [c for c in slot.pending_commands if c.get("nonce") not in gone]

    slot._apply_retired_queued_commands_locked = _apply_retired
    for key, val in overrides.items():
        setattr(slot, key, val)
    return slot


def test_blocked_mutation_error_distinguishes_terminal_and_transient_lifecycles() -> None:
    assert sa.blocked_mutation_error(SlotLifecycle.OPEN) is None
    closed_err = sa.blocked_mutation_error(SlotLifecycle.CLOSED)
    assert isinstance(closed_err, ReservationError)
    assert closed_err.status == 409
    faulted_err = sa.blocked_mutation_error(SlotLifecycle.FAULTED)
    assert isinstance(faulted_err, ReservationError)
    assert faulted_err.status == 409
    sealing_err = sa.blocked_mutation_error(SlotLifecycle.SEALING)
    assert isinstance(sealing_err, Busy)
    assert sealing_err.not_applied is True


def test_record_transaction_event_filters_and_receipt_guards() -> None:
    s = _slot(
        _active_action_nonce="n1",
        _act_transactions=OrderedDict([
            ("n1", {"action_id": 7, "transaction_state": "applied", "dispatched": True, "events": []})
        ]),
    )
    assert sa.record_transaction_event(s, {"type": "heartbeat"}, now_mono=10.0) == (None, False)
    assert sa.record_transaction_event(s, {"type": "narration", "late_delivery": True}, now_mono=10.0) == (None, False)
    assert sa.record_transaction_event(s, {"type": "screen_content"}, now_mono=10.0) == (None, False)
    assert sa.record_transaction_event(s, {"type": "command_result", "command": "save", "nonce": "n1"}, now_mono=10.0) == (None, False)

    ev_p = {"type": "screen_content", "passive_overlay_snapshot": True}
    assert sa.record_transaction_event(s, ev_p, now_mono=10.0) == ("n1", False)
    assert ev_p['action_id'] == 7
    assert s._act_transactions['n1']['events'][-1]['action_id'] == 7

    s_u = _slot(
        _active_action_nonce="n1",
        _act_transactions=OrderedDict([("n1", {"action_id": 1, "transaction_state": "accepted", "dispatched": False})]),
    )
    ev_u: dict[str, Any] = {"type": "command_result", "command": "act", "nonce": "n1", "success": True}
    assert sa.record_transaction_event(s_u, ev_u, now_mono=12.0) == (None, False)
    assert ev_u["ignored_reason"] == "act_not_dispatched"

    s_d = _slot(
        reset_generation=1,
        _active_action_nonce="n2",
        _act_transactions=OrderedDict([
            ("n2", {"action_id": 2, "transaction_state": "applied", "dispatched": True, "reset_generation": 1, "receipt_position": ["shim-a", 5]})
        ]),
    )
    dup_ev: dict[str, Any] = {
        "type": "command_result", "command": "act", "nonce": "n2", "success": True,
        "_shim_instance": "shim-a", "_source_id": "shim-a", "_source_seq": 5,
    }
    assert sa.record_transaction_event(s_d, dup_ev, now_mono=12.0) == (None, False)
    assert dup_ev["ignored_reason"] == "act_result_already_recorded"
    assert sa.record_transaction_event(s_d, dict(dup_ev), now_mono=12.0, receipt_mode="live")[0] == "n2"


def test_record_transaction_event_outcomes_post_settle_drag_and_supersession() -> None:
    s = _slot(
        _active_action_nonce="n3",
        _act_transactions=OrderedDict([
            ("n3", {"action_id": 3, "transaction_state": "applied", "dispatched": True, "gate_released": True, "gate_released_at": 9.0})
        ]),
    )
    assert sa.record_transaction_event(s, {"type": "narration", "text": "Hello"}, now_mono=15.0) == ("n3", True)
    rec3 = s._act_transactions["n3"]
    assert rec3['settle_observed'] is True
    assert rec3['settle_observed_by'] == 'attributed_state_change'

    s_tr = _slot(
        _active_action_nonce=None, _last_settled_action_nonce="n4", _last_settled_at=18.0, _post_settle_events=2,
        _act_transactions=OrderedDict([("n4", {"action_id": 4, "transaction_state": "settled", "dispatched": True, "events": []})]),
    )
    assert sa.record_transaction_event(s_tr, {"type": "narration", "text": "Trailing"}, now_mono=20.0)[0] == "n4"
    assert s_tr._post_settle_events == 3
    s_tr._last_settled_at = 10.0
    assert sa.record_transaction_event(s_tr, {"type": "narration", "text": "Too late"}, now_mono=20.0)[0] is None
    assert s_tr._last_settled_action_nonce is None

    s_dr = _slot(
        _active_action_nonce="nd",
        _act_transactions=OrderedDict([("nd", {"action_id": 5, "transaction_state": "applied", "operation": "drag", "dispatched": True})]),
    )
    assert sa.record_transaction_event(s_dr, {"type": "narration", "text": "During drag"}, now_mono=25.0)[0] == "nd"
    assert "settle_observed" not in s_dr._act_transactions["nd"]

    s_sup = _slot(
        _active_action_nonce="a1", _last_settled_action_nonce="old",
        _act_transactions=OrderedDict([("a1", {"action_nonce": "a1", "transaction_state": "applied"})]),
    )
    assert sa.supersede_for_command(s_sup, {"type": "command_result", "command": "save", "success": True}) is None
    settled_snap = sa.supersede_for_command(
        s_sup, {"type": "command_result", "command": "custom_nav", "success": True, "causal_boundary": True},
    )
    assert settled_snap is not None
    assert settled_snap['settled_by'] == 'superseded_by_command'
    assert s_sup._active_action_nonce is None
    assert s_sup._last_settled_action_nonce is None


def test_held_line_successor_withdrawal_and_settle_observation() -> None:
    rec: dict[str, Any] = {
        "action_nonce": "a1", "transaction_state": "applied", "initial_interaction_serial": 10,
        "events": [{"type": "dialogue", "_source_seq": 4}],
    }
    good_screen = {
        "playback_status": {"auto_advance_requested": False, "native_afm_enabled": False, "pause_reason": None, "line_awaits_click": True},
        "_auto_advancing": False, "interaction_serial": 11, "_source_id": "s1", "_source_seq": 5,
    }
    assert sa.held_line_successor(rec, good_screen) is True
    assert sa.held_line_successor(rec, {**good_screen, "_auto_advancing": True}) is False

    held_rec = {**rec, "settled_by": "held_line_successor", "held_line_frame": (11, 5), "settled_screen": {"_source_id": "s1"}}
    assert sa.withdraw_held_line_record(held_rec, good_screen, now_mono=30.0) is False
    moved = {"interaction_serial": 12, "_source_id": "s1", "_source_seq": 6, "playback_status": {"auto_advance_requested": True}, "_auto_advancing": True}
    assert sa.withdraw_held_line_record(held_rec, moved, now_mono=30.0) is True
    assert 'held_line_frame' not in held_rec
    assert held_rec['settle_observed_by'] == 'attributed_state_change'

    choice_rec = {
        "action_nonce": "c1", "transaction_state": "applied", "interaction_type": "choice",
        "resolved_as": "choice", "choice_render_floor": ("s1", 10, 1), "initial_request_id": "r1",
        "initial_request_signature": "rsig1", "initial_request_content_signature": "",
        "initial_screen_signature": "ssig1", "settle_observed": True,
        "settle_observed_by": "attributed_state_change", "revision": 2,
    }
    s_ch = _slot(
        _active_action_nonce="c1",
        pending_request={"id": "r2", "type": "choice_request"},
        _act_transactions=OrderedDict([("c1", dict(choice_rec))]),
    )
    matched = sa.observe_transaction_settle(
        s_ch, now_mono=15.0,
        screen={"_source_id": "s1", "_source_lane": "story", "timeline_serial": 1, "_source_seq": 12, "choice_request_id": "r2"},
    )
    assert matched is not None
    assert matched['settled_by'] == 'choice_request_successor'
    assert matched['settled_pending']['id'] == 'r2'


def test_settle_observation_title_custom_ui_and_ended_paths() -> None:
    choice_rec = {
        "action_nonce": "c1", "transaction_state": "applied", "interaction_type": "choice",
        "resolved_as": "choice", "choice_render_floor": ("s1", 10, 1),
        "initial_screen_signature": "ssig1", "revision": 1,
    }
    s_title = _slot(_active_action_nonce="c1", _act_transactions=OrderedDict([("c1", dict(choice_rec))]))
    title_screen = {
        "_source_id": "s1", "_source_lane": "story", "timeline_serial": 1, "_source_seq": 14,
        "title_showing": True,
        "interactions": [{"source": "button", "screen": "main_menu", "type": "button", "label": "Start", "enabled": True}],
    }
    res_t = sa.observe_transaction_settle(s_title, now_mono=16.0, screen=title_screen)
    assert res_t is not None
    assert res_t['settled_by'] == 'native_choice_screen_successor'

    ui_rec = {
        "action_nonce": "u1", "transaction_state": "applied", "interaction_type": "choice",
        "resolved_as": "button", "wait_after_action": False, "story_entry": False,
        "click_executed": True, "click_render_floor": ("s1", 5, 1), "initial_screen_signature": "ssig0",
        "initial_button_content_signature": "", "initial_interaction_serial": 1, "revision": 1,
    }
    s_ui = _slot(_active_action_nonce="u1", _act_transactions=OrderedDict([("u1", dict(ui_rec))]))
    next_ui = {
        "_source_id": "s1", "_source_lane": "story", "timeline_serial": 1, "_source_seq": 6,
        "interaction_serial": 2, "awaited_screens": ["inventory"],
        "interactions": [{"source": "button", "screen": "inventory", "type": "button", "display_label": "Close", "label": "Close", "enabled": True}],
    }
    res_u = sa.observe_transaction_settle(s_ui, now_mono=20.0, screen=next_ui)
    assert res_u is not None
    assert res_u['settled_by'] == 'interaction_successor'

    s_end = _slot(_active_action_nonce="e1", _act_transactions=OrderedDict([("e1", {"transaction_state": "accepted", "revision": 1})]))
    res_e = sa.observe_transaction_settle(s_end, now_mono=22.0, ended=True)
    assert res_e is not None
    assert res_e['ended'] is True


def test_command_replay_window_and_generic_submission_guards() -> None:
    s_win = _slot(instance_id="i1", reset_generation=2, _command_replay_floor=3, _command_replay_epoch=5)
    cmd = {"instance_id": "i1", "reset_generation": 2, "command_replay_epoch": 4}
    assert sa.command_replay_window_matches(s_win, cmd)
    assert not sa.command_replay_window_matches(s_win, {**cmd, "reset_generation": True})
    assert not sa.command_replay_window_matches(s_win, {**cmd, "command_replay_epoch": True})
    assert not sa.command_replay_window_matches(s_win, {**cmd, "command_replay_epoch": 2})
    assert not sa.command_replay_window_matches(s_win, {**cmd, "command_replay_epoch": 6})

    for bad_cmd, expected_reason in (
        ({"name": "save", "nonce": "   "}, "invalid_command_nonce"),
        ({"name": "load"}, "missing_nonce"),
        ({"name": "load", "nonce": "ln1"}, "missing_instance"),
        ({"name": "load", "nonce": "ln1", "instance_id": "inst-1", "reset_generation": True}, "missing_generation"),
    ):
        ack: dict[str, Any] = {}
        ok, _, _ = sa.submit_generic_command(_slot(), bad_cmd, now_mono=100.0, ack=ack)
        assert not ok
        assert ack['reason'] == expected_reason

    assert not sa.submit_generic_command(_slot(), {"name": "act", "nonce": "n1"}, now_mono=100.0)[0]
    assert not sa.submit_generic_command(_slot(), {}, now_mono=100.0)[0]
    assert not sa.submit_generic_command(_slot(), {"name": "back"}, now_mono=100.0)[0]


def test_submit_generic_command_conflicts_dedup_lifecycle_and_trimming() -> None:
    s_conf = _slot(_act_transactions=OrderedDict([("c1", {})]))
    ack_c: dict[str, Any] = {}
    assert not sa.submit_generic_command(s_conf, {"name": "save", "nonce": "c1"}, now_mono=10.0, ack=ack_c)[0]
    assert ack_c["reason"] == "nonce_family_mismatch"

    back_cmd = {"name": "back", "nonce": "b1"}
    s_bk = _slot(_recent_command_nonces=OrderedDict([("b1", {"back_identity": ("inst-1", 2, 1), "signature": command_replay_signature(back_cmd)})]))
    ack_b: dict[str, Any] = {}
    assert not sa.submit_generic_command(s_bk, back_cmd, now_mono=10.0, ack=ack_b)[0]
    assert ack_b["reason"] == "back_timeline_superseded"

    with pytest.raises(Busy):
        sa.submit_generic_command(_slot(lifecycle=SlotLifecycle.SEALING), {"name": "save", "nonce": "s1"}, now_mono=10.0)

    s_acc = _slot(pending_commands=[{"name": "save", "nonce": "prior"}])
    ack_l: dict[str, Any] = {}
    ok_l, _, eff_n = sa.submit_generic_command(
        s_acc, {"name": "load", "nonce": "l-ok", "instance_id": "inst-1", "reset_generation": 2, "args": {"slot": "quick-1"}},
        now_mono=100.0, ack=ack_l,
    )
    assert ok_l
    assert eff_n == 'l-ok'
    assert ack_l['start_seq'] == 42
    assert s_acc._recent_command_nonces["l-ok"]["queued_behind"] is True

    s_tr = _slot(
        _MAX_COMMAND_NONCES=3, _MAX_COMMAND_RESULT_NONCES=2, _command_replay_floor=0, _command_replay_epoch=5,
        pending_commands=[{"name": "save", "nonce": "n1"}],
        _delivered_command_result_nonces=OrderedDict([("n4", {})]),
        _recent_command_nonces=OrderedDict([
            ("n1", {"admission": 1}), ("n2", {"admission": 2}),
            ("n3", {"admission": 3, "execution_pending": True, "load_identity": {"slot": "1"}}),
            ("n4", {"admission": 4}), ("n5", {"admission": 5}),
        ]),
    )
    sa.trim_command_admissions(s_tr)
    assert list(s_tr._recent_command_nonces) == ['n1', 'n3', 'n4']
    assert s_tr._command_replay_floor == 5


def test_command_observation_validation_and_outcomes() -> None:
    assert sa.validate_command_observation_envelope({"name": "save", "nonce": "n1", "args": {"slot": "1"}})
    assert not sa.validate_command_observation_envelope({"name": "act", "nonce": "n1"})
    assert not sa.validate_command_observation_envelope({"name": "save", "nonce": "  "})
    assert not sa.validate_command_observation_envelope({"name": "save", "nonce": "n1", "extra": 1})
    assert not sa.validate_command_observation_envelope({"name": "save", "nonce": "n1", "args": []})

    s_obs = _slot(_command_replay_floor=2, _command_replay_epoch=5)
    ok_nr, _, ack_nr = sa.observe_generic_command(
        s_obs, {"name": "save", "nonce": "s-miss", "instance_id": "inst-1", "reset_generation": 2, "command_replay_epoch": 4},
    )
    assert not ok_nr
    assert ack_nr['reason'] == 'command_not_received'
    assert ack_nr['retry_safe'] is True

    landing_src = {"cursor": 12, "held": True}
    s_rw = _slot(
        _delivered_command_result_nonces=OrderedDict([("rw-1", {"command": "rewind", "nonce": "rw-1", "success": True})]),
        _rewind_landings=OrderedDict([("rw-1", landing_src)]),
    )
    ok_rw, _, ack_rw = sa.observe_generic_command(s_rw, {"name": "rewind", "nonce": "rw-1"})
    assert ok_rw
    assert ack_rw['rewind_landing'] == {'cursor': 12, 'held': True}
    assert ack_rw['rewind_landing'] is not landing_src


def test_act_envelope_binding_currency_and_three_phase_admission() -> None:
    err_fp, _ = sa.prepare_act_envelope({"name": "act", "request_fingerprint": "not-hex"}, "n1")
    assert err_fp is not None
    assert err_fp[2]['reason'] == 'invalid_payload'

    good_fp = "a" * 64
    cmd_a = {
        "name": "act", "nonce": "n-a", "reset_generation": 1, "request_fingerprint": good_fp,
        "decision_expires_at": 100.0, "_invocation": {"tool": "act", "target": 1}, "args": {"index": 0},
    }
    _, prep_a = sa.prepare_act_envelope(cmd_a, "n-a")
    _, prep_b = sa.prepare_act_envelope({**cmd_a, "nonce": "n-b", "decision_expires_at": 200.0}, "n-b")
    assert prep_a is not None
    assert prep_b is not None
    assert prep_a[3] == prep_b[3]

    s = _slot(
        reset_generation=1,
        pending_request={"id": "req-1", "type": "choice_request", "choices": [{"text": "Go", "enabled": True}]},
        current_game_state={"interaction_serial": 4, "interactions": []},
        _delivered_source_events=OrderedDict([(("shim-1", 9), None)]),
    )
    binding = sa.build_decision_binding(s)
    cmd = {"name": "act", "nonce": "act-1", "instance_id": "inst-1", "reset_generation": 1, "args": {"index": 0, "decision": binding}}
    assert sa.is_act_decision_current(s, cmd, stored_record_deadline=50.0, now_mono=40.0, now_wall=1000.0)
    assert not sa.is_act_decision_current(s, cmd, stored_record_deadline=40.0, now_mono=40.0, now_wall=1000.0)

    _, prep = sa.prepare_act_envelope(cmd, "act-1")
    assert prep is not None
    fp, inv, shim_cmd, sig = prep
    early, deadline = sa.preflight_act_admission(
        s, cmd, nonce="act-1", payload_signature=sig, supplied_generation=1, now_mono=10.0, now_wall=1000.0,
    )
    assert early is None
    assert deadline == 30.0
    c_err, c_ready = sa.prepare_act_candidate(
        s, cmd, shim_command=shim_cmd, nonce="act-1", fingerprint=fp, invocation=inv,
        payload_signature=sig, supplied_generation=1, decision_deadline=deadline, now_wall=1000.0, now_mono=10.0,
    )
    assert c_err is None
    assert c_ready is not None
    record, final_cmd, admitted_over = c_ready
    assert (record["_source_id"], record["_source_seq"]) == ("shim-1", 9)

    ok_c, _, _, rej = sa.commit_act_admission(
        s, record, shim_command=final_cmd, nonce="act-1", admitted_over=admitted_over,
        decision_deadline=deadline, now_mono=11.0, now_wall=1001.0,
    )
    assert ok_c is True
    assert rej is None
    assert len(s.pending_commands) == 1

    s.pending_request = {"id": "req-2", "type": "choice_request", "choices": [{"text": "Other", "enabled": True}]}
    ok_r, _, _, rej_r = sa.commit_act_admission(
        s, record, shim_command=final_cmd, nonce="act-1", admitted_over=admitted_over,
        decision_deadline=deadline, now_mono=11.0, now_wall=1001.0,
    )
    assert ok_r is False
    assert rej_r is not None
    assert rej_r['reason'] == 'stale_surface'


def test_stale_sweeps_head_leases_and_finalize_dispatch() -> None:
    s = _slot(
        _act_transactions=OrderedDict([
            ("disp-old", {"action_nonce": "disp-old", "transaction_state": "accepted", "dispatched": True, "dispatched_at": 10.0, "revision": 1}),
            ("queued-exp", {"action_nonce": "queued-exp", "transaction_state": "accepted", "dispatched": False, "decision_deadline": 25.0, "revision": 1}),
        ]),
        pending_commands=[
            {"name": "act", "nonce": "disp-old"},
            {"name": "act", "nonce": "queued-exp"},
            {"name": "save", "nonce": "s-exp"},
        ],
        _recent_command_nonces=OrderedDict([("s-exp", {"queued_at": 5.0, "queued_behind": True, "dispatched": False})]),
    )
    snaps = sa.expire_stale_transactions(s, now_mono=30.0)
    assert len(snaps) == 2
    assert s._act_transactions["disp-old"]["reason"] == "shim_result_unconfirmed"
    assert s._act_transactions["queued-exp"]["reason"] == "decision_expired_before_dispatch"
    assert s._delivered_command_result_nonces["s-exp"]["reason"] == "queue_expired_before_dispatch"

    s_lease = _slot(
        _back_epoch=0, _back_dispatch_serial=4, _last_lease_stamp=50.0,
        pending_commands=[{"name": "back", "nonce": "b1"}],
        _recent_command_nonces=OrderedDict([("b1", {"back_identity": ("inst-1", 2, 0), "dispatched": False})]),
    )
    served, _, _ = sa.lease_head_command(s_lease, now_mono=50.0)
    assert served is not None
    assert served['instance_id'] == 'inst-1'
    assert s_lease._back_dispatch_serial == 5

    s_fin = _slot(_back_epoch=0)
    bnd = sa.build_decision_binding(s_fin)
    s_fin._act_transactions = OrderedDict([
        ("a-old", {"action_nonce": "a-old", "action_id": 2, "transaction_state": "applied", "gate_released": True}),
        ("a-live", {"action_nonce": "a-live", "action_id": 3, "transaction_state": "accepted", "reset_generation": 2, "dispatched": True, "reserved_at": 60.0, "_dispatch_previously_possible": False}),
    ])
    s_fin.pending_commands = [{"name": "act", "nonce": "a-live", "args": {"decision": bnd}}]
    ok_f, fin_snaps = sa.finalize_act_dispatch_locked(s_fin, "a-live", 60.0, now_mono=61.0, now_wall=200.0)
    assert ok_f is True
    assert fin_snaps[0]['settled_by'] == 'superseded_after_idle'
    assert s_fin._active_action_nonce == 'a-live'


class SlotAdmissionStateMachine(RuleBasedStateMachine):
    """Verify GameState command replay, queue leases, and act admission invariants."""

    def __init__(self) -> None:
        super().__init__()
        self.gs = GameState()
        self.gs.instance_id = "inst-prop"
        self.gs.reset_generation = 1
        self.gs.set_pending_request({
            "type": "choice_request", "id": "req-init",
            "choices": [{"text": "Alpha", "enabled": True}, {"text": "Beta", "enabled": True}],
        })
        self.seq = 0

    @rule(cmd_name=st.sampled_from(["save", "rewind", "skip"]))
    def submit_and_deduplicate_command(self, cmd_name: str) -> None:
        self.seq += 1
        nonce = f"cmd-{self.seq}"
        ok1, msg1, _ = self.gs.submit_command_with_ack({"name": cmd_name, "nonce": nonce})
        if ok1:
            ok2, msg2, _ = self.gs.submit_command_with_ack({"name": cmd_name, "nonce": nonce})
            assert ok2 is True and msg2 == msg1
            ok_bad, _, ack_bad = self.gs.submit_command_with_ack({"name": "quit", "nonce": nonce})
            assert ok_bad is False and ack_bad.get("reason") == "command_retry_payload_mismatch"

    @rule()
    def consume_and_complete_head_command(self) -> None:
        served = self.gs.consume_command()
        if served is None:
            return
        nonce = served.get("nonce")
        if served.get("name") != "act" and nonce:
            self.gs.push_event({"type": "command_result", "command": served["name"], "nonce": nonce, "success": True})
            ok_obs, _, ack_obs = self.gs.observe_command_result({"name": served["name"], "nonce": nonce})
            assert ok_obs is True and ack_obs.get("command_result", {}).get("nonce") == nonce

    @rule(choice_idx=st.integers(min_value=0, max_value=1))
    def submit_and_settle_act(self, choice_idx: int) -> None:
        if self.gs.pending_request is None:
            return
        self.seq += 1
        nonce = f"act-{self.seq}"
        with self.gs._lock:
            binding = self.gs._decision_binding_locked()
        ok, _, view = self.gs.submit_command_with_ack({
            "name": "act", "nonce": nonce, "instance_id": self.gs.instance_id,
            "reset_generation": self.gs.reset_generation,
            "args": {"index": choice_idx, "decision": binding},
        })
        if not ok:
            return
        assert view["transaction_state"] == "accepted"
        ok_conf, _, conflict_ack = self.gs.submit_command_with_ack({"name": "save", "nonce": nonce})
        assert ok_conf is False and conflict_ack.get("reason") == "nonce_family_mismatch"

    @invariant()
    def replay_floor_never_exceeds_epoch(self) -> None:
        assert 0 <= self.gs._command_replay_floor <= self.gs._command_replay_epoch

    def teardown(self) -> None:
        self.gs._durability.close()


TestSlotAdmissionStateMachine = SlotAdmissionStateMachine.TestCase
TestSlotAdmissionStateMachine.settings = settings(max_examples=30, stateful_step_count=15, deadline=None)


@given(
    floor=st.integers(min_value=0, max_value=50),
    span=st.integers(min_value=0, max_value=50),
    probe=st.integers(min_value=-10, max_value=120),
)
@settings(max_examples=50, deadline=None)
def test_property_command_replay_window_bounds(floor: int, span: int, probe: int) -> None:
    epoch = floor + span
    s = _slot(instance_id="i1", reset_generation=3, _command_replay_floor=floor, _command_replay_epoch=epoch)
    matched = sa.command_replay_window_matches(
        s, {"instance_id": "i1", "reset_generation": 3, "command_replay_epoch": probe},
    )
    assert matched is (floor <= probe <= epoch)


def test_gamestate_admission_caller_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    gs = GameState()
    try:
        gs.instance_id = "seam-inst"
        gs.reset_generation = 1
        assert gs.submit_command_with_ack({"name": "act", "nonce": "x"}, observe_only=True)[0] is False
        ok_bad_fp, _, ack_fp = gs.submit_command_with_ack(
            {"name": "act", "nonce": "fp1", "reset_generation": 1, "request_fingerprint": "bad", "args": {}}
        )
        assert ok_bad_fp is False
        assert ack_fp['reason'] == 'invalid_payload'

        assert gs.submit_command_with_ack({"name": "save", "nonce": "cmd-epoch-1"})[0] is True
        assert gs._command_replay_epoch == 1
        ok_probe, _, ack_probe = gs.observe_command_result(
            {"name": "save", "nonce": "missing-1", "instance_id": "seam-inst", "reset_generation": 1, "command_replay_epoch": 1}
        )
        assert ok_probe is False
        assert ack_probe['reason'] == 'command_not_received'

        gs._act_transactions["settled-1"] = {"action_id": 1, "transaction_state": "settled", "dispatched": True}
        gs._active_action_nonce = None
        gs._last_settled_action_nonce = "settled-1"
        gs._last_settled_at = -100.0
        gs._post_settle_events = 0
        with gs._lock:
            attr, revoked = gs._record_transaction_event_locked({"type": "narration", "text": "late"})
        assert (attr, revoked) == (None, False)
        assert gs._last_settled_action_nonce is None

        assert gs.finalize_act_dispatch("nonexistent", 1.0) is False
        monkeypatch.setattr(gs, "_persist_transaction", lambda snap: False)
        gs.set_pending_request({"type": "choice_request", "id": "r1", "choices": ["A"]})
        ok_p, _, ack_p = gs.submit_command_with_ack(
            {"name": "act", "nonce": "p-fail", "reset_generation": 1, "args": {"index": 0}}
        )
        assert ok_p is False
        assert ack_p['pending'] is True
        assert ack_p['reason'] == 'persistence_error'
    finally:
        gs._durability.close()


def test_is_act_decision_current_ended_choice_and_drag_endpoints() -> None:
    src_row = {
        "id": "src", "type": "drag", "control_id": "input:src", "operations": ["drag_source"],
        "binding_revision": 1, "binding_support": "snapshot", "enabled": True,
    }
    dst_row = {
        "id": "dst", "type": "drag", "control_id": "input:dst", "operations": ["drop_target"],
        "binding_revision": 1, "binding_support": "snapshot", "enabled": True,
    }
    s = _slot(
        instance_id="i1", reset_generation=2, _back_epoch=0, shim_instance="sh1",
        _shim_timeline_serial=1, current_game_state={"ended_choice_request_id": "r1"},
        _target_occurrences={decision_target_key(src_row): 1, decision_target_key(dst_row): 1},
    )
    binding = sa.build_decision_binding(s)
    idx_cmd = {"name": "act", "args": {"index": 0, "decision": binding}}
    assert not sa.is_act_decision_current(s, idx_cmd, dispatched=False, now_mono=5.0, now_wall=5.0)
    assert sa.is_act_decision_current(s, idx_cmd, dispatched=True, now_mono=5.0, now_wall=5.0)

    s_drag = _slot(
        instance_id="i1", reset_generation=2, _back_epoch=0, shim_instance="sh1",
        _shim_timeline_serial=1, interactions=(src_row, dst_row),
        _target_occurrences={decision_target_key(src_row): 1, decision_target_key(dst_row): 1},
    )
    drag_bnd = sa.build_decision_binding(s_drag)
    drag_cmd = {
        "name": "act", "nonce": "d1", "reset_generation": 2,
        "args": {
            "operation": "drag", "id": "src", "target_id": "dst",
            "expected_interaction": interaction_fingerprint(src_row),
            "expected_target_interaction": interaction_fingerprint(dst_row),
            "decision": drag_bnd,
        },
    }
    assert not sa.is_act_decision_current(s_drag, drag_cmd, dispatched=False, now_mono=5.0, now_wall=5.0, interactions=())
    assert sa.is_act_decision_current(s_drag, drag_cmd, dispatched=False, now_mono=5.0, now_wall=5.0)


def test_sa41_generated_command_nonce_deduplicates_before_enqueue_while_preserving_refusals() -> None:
    gs = GameState()
    try:
        fixed_nonce = "2" * 32
        ok1, _, _ = gs.submit_command_with_ack({"name": "advance", "nonce": fixed_nonce})
        assert ok1
        assert sum((c.get('nonce') == fixed_nonce for c in gs.pending_commands)) == 1
        with patch("secrets.token_hex", return_value=fixed_nonce):
            ok2, _, _ = gs.submit_command_with_ack({"name": "advance"})
        assert ok2
        assert len(gs.pending_commands) == 1

        with patch("secrets.token_hex", return_value=fixed_nonce):
            ok_conflict, msg_conflict, ack_conflict = gs.submit_command_with_ack({"name": "resync"})
        assert not ok_conflict
        assert ack_conflict.get('reason') == 'command_retry_payload_mismatch'
        assert "different command" in msg_conflict.lower()

        for bad_nonce in ("", "   ", None, 7):
            ok_bad, msg_bad, ack_bad = gs.submit_command_with_ack({"name": "advance", "nonce": bad_nonce})
            assert not ok_bad
            assert ack_bad.get('reason') == 'invalid_command_nonce' or 'nonce' in msg_bad.lower()

        assert not gs.submit_command_with_ack({"name": "back"})[0]
        ok_load, msg_load, ack_load = gs.submit_command_with_ack({"name": "load"})
        assert not ok_load
        assert ack_load.get('reason') == 'missing_nonce' or 'nonce' in msg_load.lower()
    finally:
        gs._durability.close()


def test_sa_generated_nonce_result_retention_unavailable_and_untracked_back_drop() -> None:
    assert "retired" in typing.get_type_hints(GameState._apply_retired_queued_commands_locked)
    assert sa.build_decision_binding(_slot(reset_generation=1))["reset_generation"] == 1

    gs = GameState()
    try:
        n_ret = "3" * 32
        assert gs.submit_command_with_ack({"name": "advance", "nonce": n_ret})[0]
        assert gs.consume_command() is not None
        gs.push_event({"type": "command_result", "command": "advance", "nonce": n_ret, "success": True})
        with patch("secrets.token_hex", return_value=n_ret):
            ok_r, _, ack_r = gs.submit_command_with_ack({"name": "advance"})
        assert ok_r
        assert ack_r['command_result']['nonce'] == n_ret

        n_lost = "4" * 32
        assert gs.submit_command_with_ack({"name": "advance", "nonce": n_lost})[0]
        gs.consume_command()
        gs.pending_commands.clear()
        with patch("secrets.token_hex", return_value=n_lost):
            ok_u, _, ack_u = gs.submit_command_with_ack({"name": "advance"})
        assert not ok_u
        assert ack_u['reason'] == 'command_result_unavailable'
        assert ack_u['command_nonce'] == n_lost
        assert ack_u['outcome_unconfirmed'] is True
        assert ack_u['retry_safe'] is False

        with patch("secrets.token_hex", side_effect=AssertionError("must not read entropy")):
            ok_bad_nm, msg_bad_nm = gs.submit_command({"name": 123})
        assert not ok_bad_nm
        assert 'name' in msg_bad_nm.lower()

        gs.pending_commands.append({"name": "back", "nonce": "orphan-back"})
        assert gs.consume_command() is None
        assert gs.pending_commands == []
    finally:
        gs._durability.close()
        gs._close_log()


def test_sa42_act_nonce_payload_mismatch_and_request_retry_idempotence() -> None:
    for chg in (
        {"args": {"index": 2}},
        {"args": {"index": 1, "request_id": "different"}},
        {"instance_id": "different"},
    ):
        gs = GameState()
        try:
            cmd = {"name": "act", "args": {"index": 1}, "nonce": "same", "reset_generation": 0}
            assert gs.submit_command_with_ack(cmd)[0]
            orig = copy.deepcopy(gs._act_transactions["same"])
            ok, err, ack = gs.submit_command_with_ack(dict(cmd, **chg))
            assert not ok
            assert 'different action' in err
            assert ack['reason'] == 'act_retry_payload_mismatch'
            assert gs._act_transactions['same'] == orig
            assert len(gs.pending_commands) == 1
            assert gs.submit_command_with_ack(dict(cmd, _invocation={"tool": "act"}))[0]
            assert len(gs.pending_commands) == 1
        finally:
            gs._durability.close()

    gs_req = GameState()
    try:
        req = {"type": "choice_request", "id": "r1", "choices": ["Left", "Right"], "_source_id": "shim1", "_source_seq": 1}
        gs_req.set_pending_request(dict(req))
        seq0 = gs_req.pending_request["_seq"]
        gs_req.push_event({"type": "dialogue", "text": "Later"})
        gs_req.set_pending_request(dict(req))
        assert gs_req.pending_request["_seq"] == seq0
        assert len([e for e in gs_req.transcript if e["type"] == "choice_request"]) == 1
        gs_req.set_pending_request(dict(req, _source_seq=2, prompt="Choose"))
        assert gs_req.pending_request["_seq"] == seq0
        gs_req.requests_by_id["r1"]["resolution"] = {"value": 1}
        gs_req.pending_request = None
        gs_req.set_pending_request(dict(req))
        gs_req.set_pending_request(dict(req, _source_seq=3))
        assert gs_req.pending_request is None
    finally:
        gs_req._durability.close()


def test_gamestate_busy_admission_and_locked_queue_expiry_helper() -> None:
    gs = GameState()
    try:
        gs._slot_phase = SlotLifecycle.SEALING
        with pytest.raises(Busy) as busy_exc:
            gs.admit_request("/event", {"type": "dialogue", "text": "Blocked"})
        assert busy_exc.value.not_applied is True

        gs._slot_phase = SlotLifecycle.OPEN
        assert gs.submit_command({"name": "save", "nonce": "head-cmd", "args": {"slot": "s-head"}})[0]
        assert gs.submit_command({"name": "save", "nonce": "aged-cmd", "args": {"slot": "s-aged"}})[0]
        now_mono = time.monotonic()
        gs._recent_command_nonces["aged-cmd"]["queued_at"] = now_mono - (gs._QUEUED_COMMAND_MAX_AGE + 1.0)
        with gs._lock:
            gs._expire_queued_commands_locked(now_mono)
        ok_obs, _, ack_obs = gs.observe_command_result({"name": "save", "nonce": "aged-cmd"})
        assert ok_obs is True
        assert ack_obs["command_result"]["reason"] == "queue_expired_before_dispatch"
        assert ack_obs["command_result"]["delivery"] == DELIVERY_NOT_SENT
    finally:
        gs._durability.close()


@pytest.mark.parametrize("serial", [2, 1, None])
def test_same_screen_recalled_interaction_serial_settles_answering_act(
    monkeypatch: pytest.MonkeyPatch,
    serial: int | None,
) -> None:
    from host_spec_helpers import fake_clock
    from host_spec_helpers import target_activation_scenario as scenario

    now = fake_clock(monkeypatch)
    sc = scenario()
    try:
        rows = [
            {"id": "owned_q:" + label, "display_label": label, "screen": "owned_q", "source": "button", "type": "choice"}
            for label in ("Owned left", "Owned right")
        ]
        sc.event("game_state", interactions=rows, interaction_serial=1, awaited_screens=["owned_q"])
        sc.admit()
        sc.final(interaction_type="choice")
        successor: dict[str, Any] = {"interactions": rows, "awaited_screens": ["owned_q"]}
        if serial is not None:
            successor["interaction_serial"] = serial
        sc.event("game_state", **successor)
        now[0] += 2
        result = sc.game.get_action_transaction("one")
        if serial == 2:
            assert result['transaction_state'] == 'settled'
            assert result['settled_by'] == 'interaction_successor'
        else:
            assert result["transaction_state"] == "applied"
    finally:
        sc.game._durability.close()


# ---- Restored boundary precision contracts for transaction attribution, held-line withdrawal, and queue leases ----

def test_record_transaction_event_compacted_settled_and_nonlist_events_guards() -> None:
    s_comp = _slot(
        _active_action_nonce="nc",
        _act_transactions=OrderedDict([
            ("nc", {"action_id": 10, "transaction_state": "applied", "dispatched": True, "compacted": True, "events": []})
        ]),
    )
    ev_comp: dict[str, Any] = {"type": "narration", "text": "After archive compaction"}
    assert sa.record_transaction_event(s_comp, ev_comp, now_mono=10.0) == (None, False)
    assert 'action_id' not in ev_comp
    assert s_comp._act_transactions['nc']['events'] == []

    rcpt_comp: dict[str, Any] = {"type": "command_result", "command": "act", "nonce": "nc", "success": True}
    assert sa.record_transaction_event(s_comp, rcpt_comp, now_mono=10.0, receipt_mode="live") == (None, False)
    assert s_comp._act_transactions["nc"]["events"] == []

    s_other_settled = _slot(
        _active_action_nonce="ns",
        _last_settled_action_nonce="different",
        _act_transactions=OrderedDict([
            ("ns", {"action_id": 11, "transaction_state": "settled", "dispatched": True, "events": []})
        ]),
    )
    assert sa.record_transaction_event(s_other_settled, {"type": "narration", "text": "Stale"}, now_mono=11.0) == (None, False)
    assert s_other_settled._act_transactions["ns"]["events"] == []

    s_tuple = _slot(
        _active_action_nonce="nt",
        _act_transactions=OrderedDict([
            ("nt", {"action_id": 12, "transaction_state": "applied", "dispatched": True, "events": ({"type": "say"},)})
        ]),
    )
    assert sa.record_transaction_event(s_tuple, {"type": "narration", "text": "Appended"}, now_mono=12.0) == ("nt", False)
    assert isinstance(s_tuple._act_transactions['nt']['events'], list)
    assert len(s_tuple._act_transactions['nt']['events']) == 2


def test_withdraw_held_line_seq_boundary_and_stale_screen_clearing() -> None:
    base_rec: dict[str, Any] = {
        "action_nonce": "h1",
        "transaction_state": "applied",
        "initial_interaction_serial": 10,
        "events": [{"type": "dialogue", "_source_seq": 4}],
        "settled_by": "held_line_successor",
        "held_line_frame": (11, 5),
        "settled_screen": {"_source_id": "s1", "_source_seq": 5, "stale_marker": True},
    }
    # Same _source_seq (5 <= 5) or older _source_seq (4 <= 5) or different _source_id must NEVER withdraw
    for non_newer in (
        {"interaction_serial": 12, "_source_id": "s1", "_source_seq": 5, "_auto_advancing": True},
        {"interaction_serial": 12, "_source_id": "s1", "_source_seq": 4, "_auto_advancing": True},
        {"interaction_serial": 12, "_source_id": "other", "_source_seq": 6, "_auto_advancing": True},
        {"interaction_serial": 11, "_source_id": "s1", "_source_seq": 6, "_auto_advancing": True},
    ):
        probe = copy.deepcopy(base_rec)
        assert sa.withdraw_held_line_record(probe, non_newer, now_mono=25.0) is False
        assert probe['settled_by'] == 'held_line_successor'
        assert 'settled_screen' in probe
        assert probe['held_line_frame'] == (11, 5)

    # Newer non-held frame withdraws AND removes settled_by, settled_screen, and held_line_frame
    live_rec = copy.deepcopy(base_rec)
    newer = {"interaction_serial": 12, "_source_id": "s1", "_source_seq": 6, "_auto_advancing": True}
    assert sa.withdraw_held_line_record(live_rec, newer, now_mono=30.0) is True
    assert "settled_by" not in live_rec
    assert "settled_screen" not in live_rec
    assert "held_line_frame" not in live_rec
    assert live_rec['settle_observed_by'] == 'attributed_state_change'
    assert live_rec['settle_observed_at'] == 30.0


def test_lease_head_command_exact_reserve_delay_boundary_for_generic_and_act() -> None:
    # 1. Generic command lease reserve_delay exact boundary (< blocks, == re-leases)
    s_gen = _slot(
        _ACTION_LEASE_RESERVE_DELAY=2.0,
        _last_lease_stamp=10.0,
        pending_commands=[{"name": "save", "nonce": "sv-1", "args": {"slot": "1-1"}}],
        _recent_command_nonces=OrderedDict([("sv-1", {"dispatched": False})]),
    )
    cmd1, _, _ = sa.lease_head_command(s_gen, now_mono=10.0)
    assert cmd1 is not None
    assert cmd1['nonce'] == 'sv-1'
    first_reserved = s_gen._recent_command_nonces["sv-1"]["reserved_at"]
    assert s_gen._recent_command_nonces["sv-1"]["_dispatch_previously_possible"] is False

    # Just below reserve_delay: blocked
    assert sa.lease_head_command(s_gen, now_mono=first_reserved + 2.0 - 1e-4) == (None, None, None)
    # Exact reserve_delay boundary (next_stamp - reserved == 2.0): MUST re-lease!
    cmd2, _, _ = sa.lease_head_command(s_gen, now_mono=first_reserved + 2.0)
    assert cmd2 is not None
    assert cmd2['nonce'] == 'sv-1'
    assert s_gen._recent_command_nonces["sv-1"]["_dispatch_previously_possible"] is True

    # 2. Act command lease reserve_delay exact boundary (< blocks, == re-leases)
    s_act = _slot(
        _ACTION_LEASE_RESERVE_DELAY=2.0,
        _last_lease_stamp=20.0,
        pending_commands=[{"name": "act", "nonce": "ac-1", "args": {"index": 1}}],
        _act_transactions=OrderedDict([("ac-1", {"action_nonce": "ac-1", "transaction_state": "accepted", "dispatched": False, "revision": 1})]),
    )
    ac1, res1, snap1 = sa.lease_head_command(s_act, now_mono=20.0)
    assert ac1 is not None
    assert res1 is not None
    assert snap1 is not None
    assert s_act._act_transactions["ac-1"]["_dispatch_previously_possible"] is False
    assert sa.lease_head_command(s_act, now_mono=res1 + 2.0 - 1e-4) == (None, None, None)
    ac2, res2, snap2 = sa.lease_head_command(s_act, now_mono=res1 + 2.0)
    assert ac2 is not None
    assert res2 == res1 + 2.0
    assert snap2 is None
    assert s_act._act_transactions["ac-1"]["_dispatch_previously_possible"] is True


def test_settle_observation_custom_button_conjuncts_and_submission_refusal_acks() -> None:
    btn_sig = '[{"label":"open","screen":"hud","type":"button"}]'
    custom_base = {
        "action_nonce": "cb1", "transaction_state": "applied", "interaction_type": "choice",
        "resolved_as": "button", "wait_after_action": False, "story_entry": False,
        "click_executed": True, "click_render_floor": ("s1", 5, 1),
        "initial_screen_signature": "ssig0", "initial_button_content_signature": btn_sig,
        "initial_screen_choice_content_signature": "csig0", "revision": 1,
    }
    ui_screen = {
        "_source_id": "s1", "_source_lane": "story", "timeline_serial": 1, "_source_seq": 6,
        "interactions": [{"source": "button", "screen": "bag", "type": "button", "label": "Use", "enabled": True}],
    }
    s_ok = _slot(_active_action_nonce="cb1", _act_transactions=OrderedDict([("cb1", dict(custom_base))]))
    assert sa.observe_transaction_settle(s_ok, now_mono=5.0, screen=ui_screen) is not None
    for override in (
        {"wait_after_action": True},
        {"story_entry": True},
        {"click_executed": False},
        {"click_render_floor": None},
    ):
        s_no = _slot(_active_action_nonce="cb1", _act_transactions=OrderedDict([("cb1", {**custom_base, **override})]))
        assert sa.observe_transaction_settle(s_no, now_mono=5.0, screen=ui_screen) is None

    ack_c: dict[str, Any] = {}
    ok_c, _, _ = sa.submit_generic_command(_slot(lifecycle=SlotLifecycle.CLOSED), {"name": "save", "nonce": "s1"}, ack=ack_c, now_mono=1.0)
    assert not ok_c
    assert ack_c['reason'] == 'slot_closed'
    assert ack_c['execution_applied'] is False
    with pytest.raises(Busy):
        sa.submit_generic_command(_slot(lifecycle=SlotLifecycle.SEALING), {"name": "save", "nonce": "s1b"}, ack={}, now_mono=1.0)
    ack_st: dict[str, Any] = {}
    ok_st, _, _ = sa.submit_generic_command(_slot(status="ended"), {"name": "save", "nonce": "s2"}, ack=ack_st, now_mono=1.0)
    assert not ok_st
    assert ack_st['reason'] == 'stream_closed'
    assert ack_st['mutation_may_have_applied'] is False
    ack_rp: dict[str, Any] = {}
    ok_rp, _, _ = sa.submit_generic_command(
        _slot(restoration={"restore_id": "r1", "ready": False}), {"name": "input", "nonce": "i1"}, ack=ack_rp, now_mono=1.0
    )
    assert not ok_rp
    assert ack_rp['reason'] == 'load_presentation_pending'
    assert ack_rp['retry_safe'] is True

def test_sa_command_submission_ack_fields_load_invalidations_and_trim_floor() -> None:
    s_back = _slot(_recent_command_nonces=OrderedDict([("b1", {"back_identity": ("other", 2, 3)})]))
    ack_b: dict[str, Any] = {}
    ok_b, _, _ = sa.submit_generic_command(s_back, {"name": "back", "nonce": "b1"}, ack=ack_b, now_mono=1.0)
    assert not ok_b
    assert ack_b['reason'] == 'back_timeline_superseded'
    assert ack_b['command_nonce'] == 'b1'
    assert ack_b['accepted'] is False
    assert ack_b['retry_safe'] is False
    assert ack_b['outcome_unconfirmed'] is True
    assert ack_b['mutation_may_have_applied'] is True

    s_mis = _slot(_recent_command_nonces=OrderedDict([("s1", {"signature": '{"name":"quit"}'})]))
    ack_m: dict[str, Any] = {}
    ok_m, _, _ = sa.submit_generic_command(s_mis, {"name": "save", "nonce": "s1"}, ack=ack_m, now_mono=1.0)
    assert not ok_m
    assert ack_m['reason'] == 'command_retry_payload_mismatch'
    assert ack_m['accepted'] is False
    assert ack_m['retry_safe'] is False
    assert ack_m['outcome_unconfirmed'] is True
    assert ack_m['mutation_may_have_applied'] is True

    load_cmd = {"name": "load", "nonce": "l1", "instance_id": "inst-1", "reset_generation": 2}
    load_prior = {"signature": command_replay_signature(load_cmd), "result": (True, "ok"), "start_seq": 9}
    inv_map = OrderedDict([("r1", {"command_nonce": "l1", "restore_id": "r1", "superseded_by": "reset", "dispatched": False})])
    ack_fenced: dict[str, Any] = {}
    ok_f, _, _ = sa.submit_generic_command(
        _slot(_recent_command_nonces=OrderedDict([("l1", dict(load_prior))]), _generation_fence=object(), _restoration_invalidations=inv_map),
        load_cmd, ack=ack_fenced, now_mono=1.0,
    )
    assert ok_f is True
    assert ack_fenced == {'start_seq': 9}

    ack_inv: dict[str, Any] = {}
    ok_i, _, _ = sa.submit_generic_command(
        _slot(_recent_command_nonces=OrderedDict([("l1", dict(load_prior))]), _restoration_invalidations=inv_map),
        load_cmd, ack=ack_inv, now_mono=1.0,
    )
    assert ok_i is False
    assert ack_inv['start_seq'] == 9

    s_trim = _slot(
        _MAX_COMMAND_NONCES=2, _MAX_COMMAND_RESULT_NONCES=2, _command_replay_floor=0, _command_replay_epoch=3,
        _recent_command_nonces=OrderedDict([("a", {"admission": 1, "execution_pending": True}), ("b", {"admission": 2}), ("c", {"admission": 3})]),
    )
    sa.trim_command_admissions(s_trim)
    assert list(s_trim._recent_command_nonces) == ['b', 'c']
    assert s_trim._command_replay_floor == 1


def test_sa_command_submission_window_queue_full_and_load_identity_edges() -> None:
    ack_exp: dict[str, Any] = {}
    ok_e, _, _ = sa.submit_generic_command(
        _slot(), {"name": "save", "nonce": "s1", "command_replay_epoch": 99, "instance_id": "inst-1", "reset_generation": 2},
        ack=ack_exp, now_mono=1.0,
    )
    assert not ok_e
    assert ack_exp['reason'] == 'command_replay_window_expired'
    assert ack_exp['confirmed'] is False
    assert ack_exp['pending'] is False
    assert ack_exp['retry_safe'] is False
    assert ack_exp['outcome_unconfirmed'] is True

    ack_ap: dict[str, Any] = {}
    ok_ap, _, _ = sa.submit_generic_command(
        _slot(_load_applied_receipts=OrderedDict([("r1", {"command_nonce": "la"})])),
        {"name": "load", "nonce": "la", "instance_id": "inst-1", "reset_generation": 2},
        ack=ack_ap, now_mono=1.0,
    )
    assert not ok_ap
    assert ack_ap['reason'] == 'load_already_applied'
    assert 'execution_applied' not in ack_ap

    ack_sl: dict[str, Any] = {}
    ok_sl, _, _ = sa.submit_generic_command(
        _slot(), {"name": "load", "nonce": "ls", "instance_id": "other", "reset_generation": 2},
        ack=ack_sl, now_mono=1.0,
    )
    assert not ok_sl
    assert ack_sl['reason'] == 'stale_game_instance'
    assert ack_sl['execution_applied'] is False

    ack_qf: dict[str, Any] = {}
    ok_qf, _, _ = sa.submit_generic_command(
        _slot(pending_commands=[{"name": "a"}], _MAX_PENDING_COMMANDS=1),
        {"name": "save", "nonce": "sf"}, ack=ack_qf, now_mono=1.0,
    )
    assert not ok_qf
    assert ack_qf['reason'] == 'queue_full'
    assert ack_qf['retry_safe'] is True
    assert ack_qf['execution_applied'] is False

    s_lat = _slot(_restoration_invalidations=OrderedDict([("r1", {"command_nonce": "other", "restore_id": "r1", "superseded_by": "reset"})]))
    ok_ll, _, _ = sa.submit_generic_command(
        s_lat, {"name": "load", "nonce": "l-lat", "instance_id": "inst-1", "reset_generation": 2, "args": {"other": True}},
        ack={}, now_mono=1.0,
    )
    assert ok_ll is True
    assert s_lat._recent_command_nonces['l-lat']['load_identity']['load_latest'] is True
    assert "back_identity" not in s_lat._recent_command_nonces["l-lat"]

    s_bok = _slot()
    assert sa.submit_generic_command(s_bok, {"name": "back", "nonce": "b-ok"}, ack={}, now_mono=1.0)[0] is True
    assert s_bok._recent_command_nonces["b-ok"]["back_identity"] == ("inst-1", 2, 3)


def test_sa_command_observation_branch_precision_and_load_inflight_edges() -> None:
    s_conf = _slot(_act_transactions=OrderedDict([("n1", {})]))
    ok_c, _, ack_c = sa.observe_generic_command(s_conf, {"name": "save", "nonce": "n1"})
    assert not ok_c
    assert ack_c == {'reason': 'nonce_family_mismatch', 'command_nonce': 'n1', 'retry_safe': False}

    load_sig = command_replay_signature({"name": "load", "nonce": "l1", "instance_id": "i1", "reset_generation": 1, "args": {"a": 1, "b": 2}})
    s_lp = _slot(
        instance_id="i1", reset_generation=1,
        _recent_command_nonces=OrderedDict([("l1", {"signature": load_sig, "start_seq": 11, "execution_pending": True})]),
    )
    ok_lp, _, ack_lp = sa.observe_generic_command(
        s_lp, {"name": "load", "nonce": "l1", "instance_id": "i1", "reset_generation": 1, "args": {"b": 2, "a": 1}},
    )
    assert ok_lp is True
    assert ack_lp['pending'] is True
    assert ack_lp['start_seq'] == 11
    assert ack_lp['instance_id'] == 'i1'

    assert sa.observe_generic_command(_slot(restoration={"command_nonce": "l2", "ready": False, "applied": False}), {"name": "load", "nonce": "l2"})[0] is True
    assert sa.observe_generic_command(_slot(restoration={"command_nonce": "other", "ready": False, "applied": False}), {"name": "load", "nonce": "l2"})[0] is False
    assert sa.observe_generic_command(_slot(restoration={"command_nonce": "lr", "ready": True, "applied": False}), {"name": "load", "nonce": "lr"})[0] is True
    assert sa.observe_generic_command(_slot(restoration={"command_nonce": "lr", "ready": True, "applied": True}), {"name": "load", "nonce": "lr"})[0] is False
    assert sa.observe_generic_command(_slot(_load_applied_receipts=OrderedDict([("r", {"command_nonce": "sn"})])), {"name": "save", "nonce": "sn"})[0] is False

    ok_nr, _, ack_nr = sa.observe_generic_command(
        _slot(instance_id="i1", reset_generation=1, _command_replay_floor=1, _command_replay_epoch=5),
        {"name": "save", "nonce": "s0", "instance_id": "i1", "reset_generation": 1, "command_replay_epoch": 3},
    )
    assert not ok_nr
    assert ack_nr['reason'] == 'command_not_received'
    assert ack_nr['confirmed'] is True
    assert ack_nr['retry_safe'] is True
    assert ack_nr['mutation_may_have_applied'] is False
    assert ack_nr['outcome_unconfirmed'] is False
    assert ack_nr['submission_attempted'] is False

    _, _, ack_sa = sa.observe_generic_command(_slot(), {"name": "save", "nonce": "sa", "args": {"slot": "1"}})
    assert ack_sa['reason'] == 'save_retry_identity_unavailable'
    assert ack_sa['outcome_unconfirmed'] is True
    assert ack_sa['confirmed'] is False
    assert ack_sa['pending'] is False
    assert ack_sa['submission_attempted'] is False


def test_sa_command_observation_mismatch_and_act_preflight_dedup_refusals() -> None:
    prior_save = {"signature": command_replay_signature({"name": "save", "nonce": "s1", "args": {"z": 1, "a": "x"}})}
    s_mn = _slot(_recent_command_nonces=OrderedDict([("s1", prior_save)]))
    assert sa.observe_generic_command(s_mn, {"name": "quit", "nonce": "s1"})[2]["retry_safe"] is False
    s_mr = _slot(_delivered_command_result_nonces=OrderedDict([("s2", {"command": "quit", "nonce": "s2"})]))
    assert sa.observe_generic_command(s_mr, {"name": "save", "nonce": "s2"})[2]["retry_safe"] is False

    save_p = {"signature": command_replay_signature({"name": "save", "nonce": "sp"})}
    assert sa.observe_generic_command(_slot(_recent_command_nonces=OrderedDict([("sp", save_p)]), pending_commands=[{"nonce": "sp"}]), {"name": "save", "nonce": "sp"})[0] is True
    assert sa.observe_generic_command(_slot(_recent_command_nonces=OrderedDict([("sp", save_p)])), {"name": "save", "nonce": "sp"})[2]["reason"] == "command_result_unavailable"
    assert sa.observe_generic_command(_slot(), {"name": "save", "nonce": "unknown"})[2]["reason"] == "command_retry_identity_unavailable"

    assert sa.is_act_decision_current(_slot(), {"name": "act", "args": {}}, require_binding=False, now_mono=1.0, now_wall=1.0) is True
    assert sa.is_act_decision_current(_slot(), {"name": "act", "args": {"operation": "drag"}}, require_binding=False, now_mono=1.0, now_wall=1.0) is False
    err_fp, prep_fp = sa.prepare_act_envelope({"name": "act", "request_fingerprint": "z"}, "n1")
    assert prep_fp is None
    assert err_fp is not None
    assert err_fp[2]['pending'] is False

    cmd = {"name": "act", "nonce": "n1", "instance_id": "inst-1", "reset_generation": 2, "args": {"index": 0}}
    sig = sa.act_payload_signature(cmd)
    s_fprior = _slot(_act_transactions=OrderedDict([("n1", {"transaction_state": "failed", "payload_signature": sig, "error": ""})]))
    r_fail, _ = sa.preflight_act_admission(s_fprior, cmd, nonce="n1", payload_signature=sig, supplied_generation=2, now_mono=1.0, now_wall=1.0)
    assert r_fail[0] is False
    assert r_fail[1] == 'Action was not accepted.'
    r_mis, _ = sa.preflight_act_admission(s_fprior, cmd, nonce="n1", payload_signature="other", supplied_generation=2, now_mono=1.0, now_wall=1.0)
    assert r_mis[0] is False
    assert r_mis[2]['pending'] is False
    assert r_mis[2]['reason'] == 'act_retry_payload_mismatch'

    s_leg = _slot(_act_transactions=OrderedDict([("n1", {"transaction_state": "accepted", "command": cmd})]))
    r_ded, _ = sa.preflight_act_admission(s_leg, cmd, nonce="n1", payload_signature=sig, supplied_generation=2, now_mono=1.0, now_wall=1.0)
    assert r_ded[0] is True
    assert r_ded[2]['deduplicated'] is True


def test_sa_preflight_candidate_and_commit_refusal_matrix() -> None:
    cmd = {"name": "act", "nonce": "n1", "instance_id": "inst-1", "reset_generation": 2, "args": {"index": 0}}
    sig = sa.act_payload_signature(cmd)
    for slot_ov, cmd_ov, gen, mono, wall, expected_reason in (
        ({"lifecycle": SlotLifecycle.CLOSED}, {}, 2, 1.0, 1.0, "slot_closed"),
        ({"status": "ended"}, {}, 2, 1.0, 1.0, "stream_closed"),
        ({}, {}, 1, 1.0, 1.0, "stale_generation"),
        ({}, {"instance_id": "other"}, 2, 1.0, 1.0, "stale_game_instance"),
        ({}, {"args": {"decision": {"bad": 1}}}, 2, 1.0, 1.0, "invalid_decision"),
        ({}, {"decision_expires_at": 10.0}, 2, 50.0, 50.0, "timeline_superseded"),
        ({"restoration": {"restore_id": "r1", "ready": False}}, {}, 2, 1.0, 1.0, "load_not_ready"),
    ):
        rep, _ = sa.preflight_act_admission(
            _slot(**slot_ov), {**cmd, **cmd_ov}, nonce="n1", payload_signature=sig,
            supplied_generation=gen, now_mono=mono, now_wall=wall,
        )
        assert rep is not None and rep[0] is False and rep[2]["pending"] is False and rep[2]["reason"] == expected_reason

    s_rec = _slot(
        _act_transactions=OrderedDict([
            ("old-gen", {"action_nonce": "old-gen", "reset_generation": 1, "transaction_state": "accepted"}),
            ("live-unconf", {"action_nonce": "live-unconf", "action_id": 4, "reset_generation": 2, "transaction_state": "accepted", "reason": "shim_result_unconfirmed"}),
        ])
    )
    rep_u, _ = sa.prepare_act_candidate(
        s_rec, cmd, shim_command=cmd, nonce="n-new", fingerprint=None, invocation=None,
        payload_signature=sig, supplied_generation=2, decision_deadline=50.0, now_wall=100.0, now_mono=10.0,
    )
    assert rep_u[0] is False
    assert rep_u[2]['reason'] == 'action_recovery_required'
    assert rep_u[2]["recovery_required"] is True and rep_u[2]["retry_safe"] is False

    s_rel = _slot(
        _act_transactions=OrderedDict([
            ("old-gen-app", {"action_nonce": "old-gen-app", "reset_generation": 1, "transaction_state": "applied", "gate_released": True}),
            ("same-gen-app", {"action_nonce": "same-gen-app", "reset_generation": 2, "transaction_state": "applied", "gate_released": True}),
            ("same-gen-set", {"action_nonce": "same-gen-set", "reset_generation": 2, "transaction_state": "settled"}),
        ])
    )
    err_rel, cand_rel = sa.prepare_act_candidate(
        s_rel, cmd, shim_command=cmd, nonce="n-new", fingerprint=None, invocation=None,
        payload_signature=sig, supplied_generation=2, decision_deadline=50.0, now_wall=100.0, now_mono=10.0,
    )
    assert err_rel is None and cand_rel[2] == ("same-gen-app",)


def test_sa_candidate_retry_after_drag_endpoints_and_commit_revocation() -> None:
    cmd = {"name": "act", "nonce": "n1", "instance_id": "inst-1", "reset_generation": 2}
    sig = sa.act_payload_signature(cmd)
    for slot_ov, gen, dl, expected in (
        ({"lifecycle": SlotLifecycle.CLOSED}, 2, 50.0, "slot_closed"),
        ({}, 1, 50.0, "stale_generation"),
        ({}, 2, 5.0, "timeline_superseded"),
        ({"pending_commands": [{"name": "a"}, {"name": "b"}], "_MAX_PENDING_COMMANDS": 2}, 2, 50.0, "queue_full"),
        (
            {
                "_ACTION_SETTLE_GRACE": 2.0, "_ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE": 2.0, "_ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE": 2.0,
                "_act_transactions": OrderedDict([("ap", {"action_nonce": "ap", "reset_generation": 2, "transaction_state": "applied", "settle_observed": True, "settle_observed_at": 9.5})]),
            },
            2, 50.0, "action_in_flight",
        ),
    ):
        rep_c, _ = sa.prepare_act_candidate(
            _slot(**slot_ov), cmd, shim_command=cmd, nonce="n1", fingerprint=None, invocation=None,
            payload_signature=sig, supplied_generation=gen, decision_deadline=dl, now_wall=10.0, now_mono=10.0,
        )
        assert rep_c[0] is False and rep_c[2]["pending"] is False and rep_c[2]["reason"] == expected
        if expected == "action_in_flight":
            assert rep_c[2]["admission_retry_after"] == 1.5

    src_row = {"id": "src", "type": "drag", "control_id": "input:src", "operations": ["drag_source"], "binding_revision": 1, "binding_support": "snapshot", "enabled": True}
    dst_row = {"id": "dst", "type": "drag", "control_id": "input:dst", "operations": ["drop_target"], "binding_revision": 1, "binding_support": "snapshot", "enabled": True}
    s_drag = _slot(interactions=(src_row, dst_row), _target_occurrences={decision_target_key(src_row): 1, decision_target_key(dst_row): 1}, shim_instance=None, _delivered_source_events=OrderedDict([(("sh-fb", 3), None)]))
    b_drag = sa.build_decision_binding(s_drag)
    drag_cmd = {"name": "act", "nonce": "d1", "reset_generation": 2, "args": {"operation": "drag", "id": "src", "target_id": "dst", "expected_interaction": interaction_fingerprint(src_row), "expected_target_interaction": interaction_fingerprint(dst_row), "decision": b_drag}}
    err_d, cand_d = sa.prepare_act_candidate(
        s_drag, drag_cmd, shim_command=drag_cmd, nonce="d1", fingerprint=None, invocation=None,
        payload_signature="s", supplied_generation=2, decision_deadline=50.0, now_wall=10.0, now_mono=10.0,
    )
    assert err_d is None and cand_d[0]["execution_pending"] is True and cand_d[0]["retry_safe"] is False
    assert (cand_d[0]["_source_id"], cand_d[0]["_source_seq"]) == ("sh-fb", 3)

    ok_cl, _, ack_cl, snap_cl = sa.commit_act_admission(
        _slot(lifecycle=SlotLifecycle.CLOSED), cand_d[0], shim_command=drag_cmd, nonce="d1",
        admitted_over=(), decision_deadline=50.0, now_mono=11.0, now_wall=11.0,
    )
    assert not ok_cl and ack_cl["reason"] == "slot_closed" and snap_cl is None

    ok_ex, msg_ex, ack_ex, snap_ex = sa.commit_act_admission(
        _slot(interactions=(src_row, dst_row), _target_occurrences={decision_target_key(src_row): 1, decision_target_key(dst_row): 1}, shim_instance=None, exit_error="Game exited."), cand_d[0],
        shim_command=drag_cmd, nonce="d1", admitted_over=(), decision_deadline=50.0, now_mono=11.0, now_wall=11.0,
    )
    assert not ok_ex and msg_ex == "Game exited." and ack_ex["reason"] == "admission_revoked_before_dispatch" and snap_ex is not None


def test_sa_stale_sweeps_settle_precedence_and_finalize_dispatch_edges() -> None:
    s_sw = _slot(
        _ACTION_LEASE_TTL=15.0, _QUEUED_COMMAND_MAX_AGE=20.0,
        _act_transactions=OrderedDict([
            ("fresh", {"action_nonce": "fresh", "transaction_state": "accepted", "dispatched": True, "dispatched_at": 20.0, "revision": 1}),
            ("stale", {"action_nonce": "stale", "transaction_state": "accepted", "dispatched": True, "dispatched_at": 5.0, "revision": 1}),
            ("overdue-q", {"action_nonce": "overdue-q", "transaction_state": "accepted", "dispatched": False, "decision_deadline": 25.0, "revision": 1}),
        ]),
        pending_commands=[
            {"name": "act", "nonce": "fresh"},
            {"name": "act", "nonce": "overdue-q"},
            {"name": "save", "nonce": "c-boundary"},
            {"name": "save", "nonce": "c-expired"},
        ],
        _recent_command_nonces=OrderedDict([
            ("c-boundary", {"queued_at": 11.0, "queued_behind": True, "dispatched": False}),
            ("c-expired", {"queued_at": 10.0, "queued_behind": True, "dispatched": False}),
        ]),
    )
    snaps = sa.expire_stale_transactions(s_sw, now_mono=30.0)
    assert {r["action_nonce"] for r in snaps} == {"stale", "overdue-q"}
    assert s_sw._act_transactions["stale"]["reason"] == "shim_result_unconfirmed"
    assert s_sw._act_transactions["overdue-q"]["reason"] == "decision_expired_before_dispatch"
    assert [c["nonce"] for c in s_sw.pending_commands] == ["fresh", "c-boundary"]
    rcpt = s_sw._delivered_command_result_nonces["c-expired"]
    assert (rcpt["success"], rcpt["confirmed"], rcpt["pending"], rcpt["execution_pending"], rcpt["command_retired"]) == (False, True, False, False, True)

    s_end = _slot(_active_action_nonce="e1", _act_transactions=OrderedDict([("e1", {"action_nonce": "e1", "transaction_state": "applied", "revision": 1})]))
    res_end = sa.observe_transaction_settle(s_end, now_mono=2.0, ended=True)
    assert res_end is not None and res_end["ended"] is True and "settled_screen" not in res_end

    s_fin = _slot(
        _act_transactions=OrderedDict([
            ("p-idle", {"action_nonce": "p-idle", "action_id": 1, "transaction_state": "applied", "gate_released": True, "revision": 1}),
            ("p-live", {"action_nonce": "p-live", "action_id": 2, "transaction_state": "applied", "revision": 1}),
            ("cur", {"action_nonce": "cur", "action_id": 3, "transaction_state": "accepted", "reset_generation": 2, "reserved_at": 10.0, "dispatched": True, "revision": 1}),
        ]),
    )
    b_fin = sa.build_decision_binding(s_fin)
    s_fin.pending_commands = [{"name": "act", "nonce": "cur", "args": {"decision": b_fin}}]
    ok_f, f_snaps = sa.finalize_act_dispatch_locked(s_fin, "cur", 10.0, now_mono=11.0, now_wall=11.0)
    assert ok_f is True and len(f_snaps) == 2 and s_fin._active_action_nonce == "cur"
    assert s_fin._act_transactions["p-idle"]["settled_by"] == "superseded_after_idle"
    assert s_fin._act_transactions["p-live"]["settled_by"] == "superseded_by_next_act"
def test_sa_stale_expiries_exact_ttl_head_acts_and_untracked_leases() -> None:
    s_sw = _slot(
        _ACTION_LEASE_TTL=15.0, _QUEUED_COMMAND_MAX_AGE=20.0,
        _act_transactions=OrderedDict([
            ("applied", {"action_nonce": "applied", "transaction_state": "applied"}),
            ("not-due", {"action_nonce": "not-due", "transaction_state": "accepted", "dispatched": False, "decision_deadline": 31.0, "revision": 1}),
            ("due-now", {"action_nonce": "due-now", "transaction_state": "accepted", "dispatched": False, "decision_deadline": 30.0, "revision": 1}),
            ("already-u", {"action_nonce": "already-u", "transaction_state": "accepted", "dispatched": True, "dispatched_at": 5.0, "reason": "shim_result_unconfirmed", "revision": 1}),
            ("exact-ttl", {"action_nonce": "exact-ttl", "transaction_state": "accepted", "dispatched": True, "dispatched_at": 15.0, "revision": 1}),
        ]),
        pending_commands=[{"name": "save", "nonce": "head"}, {"name": "save", "nonce": "tail"}],
        _recent_command_nonces=OrderedDict([
            ("head", {"queued_at": 1.0, "queued_behind": False, "dispatched": False}),
            ("tail", {"queued_at": 1.0, "queued_behind": True, "dispatched": False}),
        ]),
    )
    snaps = sa.expire_stale_transactions(s_sw, now_mono=30.0)
    assert {r["action_nonce"] for r in snaps} == {"exact-ttl", "due-now"}
    assert s_sw._act_transactions["due-now"]["outcome_unconfirmed"] is False
    assert [c["nonce"] for c in s_sw.pending_commands] == ["head"]
    rcpt = s_sw._delivered_command_result_nonces["tail"]
    assert rcpt["execution_applied"] is False
    assert rcpt["outcome_unconfirmed"] is False
    assert rcpt["mutation_may_have_applied"] is False
    assert rcpt["retry_safe"] is True

    s_ha = _slot(
        reset_generation=2,
        pending_commands=[{"name": "act", "nonce": "settled-h"}, {"name": "act", "nonce": "unbound-h", "args": {}}],
        _act_transactions=OrderedDict([
            ("settled-h", {"action_nonce": "settled-h", "transaction_state": "settled", "reset_generation": 2, "revision": 1}),
            ("unbound-h", {"action_nonce": "unbound-h", "transaction_state": "accepted", "reset_generation": 2, "dispatched": False, "revision": 1}),
        ]),
    )
    ha_snaps = sa.expire_stale_head_acts(s_ha, now_mono=10.0, now_wall=10.0)
    assert s_ha.pending_commands == []
    assert [r["action_nonce"] for r in ha_snaps] == ["unbound-h"]
    assert ha_snaps[0]["outcome_unconfirmed"] is False

    s_untr = _slot(pending_commands=[{"name": "act", "nonce": "missing"}])
    assert sa.lease_head_command(s_untr, now_mono=10.0) == (None, None, None)
    assert s_untr.pending_commands == []


def test_sa_receipt_mode_sort_order_drag_target_and_commit_rehold() -> None:
    s_live = _slot(
        reset_generation=1, _active_action_nonce="nl",
        _act_transactions=OrderedDict([("nl", {"action_id": 10, "transaction_state": "accepted", "dispatched": True, "reset_generation": 1})]),
    )
    nonce_l, _ = sa.record_transaction_event(
        s_live, {"type": "command_result", "command": "act", "nonce": "nl", "success": True, "reset_generation": 1}, now_mono=1.0,
    )
    assert nonce_l == "nl"
    assert sa.act_payload_signature({"name": "act", "b": 1, "a": 2}) == sa.act_payload_signature({"a": 2, "b": 1, "name": "act"})

    s_obs = _slot(_recent_command_nonces=OrderedDict([("n1", {"signature": '{"name":"save","args":{"b":1,"a":2}}'})]))
    assert sa.observe_generic_command(s_obs, {"name": "save", "nonce": "n1", "args": {"a": 2, "b": 1}})[2]["reason"] == "command_result_unavailable"
    assert sa.observe_generic_command(s_obs, {"name": "save", "nonce": "n1", "args": {"a": 99}})[2]["reason"] == "command_retry_payload_mismatch"

    src_row = {"id": "src", "type": "drag", "control_id": "input:src", "operations": ["drag_source"], "binding_revision": 1, "binding_support": "snapshot", "enabled": True}
    dst_row = {"id": "dst", "type": "drag", "control_id": "input:dst", "operations": ["drop_target"], "binding_revision": 1, "binding_support": "snapshot", "enabled": True}
    occ = {decision_target_key(src_row): 1, decision_target_key(dst_row): 1}
    s_d = _slot(interactions=(src_row, dst_row), _target_occurrences=occ)
    b_d = sa.build_decision_binding(s_d)
    drag_cmd = {"name": "act", "nonce": "d1", "reset_generation": 2, "args": {"operation": "drag", "id": "src", "target_id": "dst", "expected_interaction": interaction_fingerprint(src_row), "expected_target_interaction": interaction_fingerprint(dst_row), "decision": b_d}}
    assert sa.is_act_decision_current(_slot(interactions=(), _target_occurrences=occ), drag_cmd, dispatched=True, now_mono=5.0, now_wall=5.0, current_binding=b_d) is True
    bad_occ = {**b_d, "target_occurrences": {decision_target_key(src_row): 1, decision_target_key(dst_row): 9}}
    assert sa.is_act_decision_current(s_d, drag_cmd, dispatched=False, now_mono=5.0, now_wall=5.0, current_binding=bad_occ) is False

    target_cmd = {"name": "act", "args": {"decision_kind": "target", "expected_interaction": interaction_fingerprint(src_row), "decision": {**b_d, "surface": "other"}}}
    assert sa.is_act_decision_current(s_d, target_cmd, now_mono=5.0, now_wall=5.0, current_binding=b_d) is True

    s_reheld = _slot(_act_transactions=OrderedDict([("p-hold", {"transaction_state": "accepted", "reset_generation": 2})]))
    b_rh = sa.build_decision_binding(s_reheld)
    rec_rh = {"action_nonce": "c1", "initial_request_id": None, "initial_request_signature": sa.actionable_request_signature(None, item_fields=ACTIONABLE_ITEM_FIELDS, target_fields=ACTIONABLE_REQUEST_TARGET_FIELDS, project_request=GameState._actionable_request_surface), "initial_screen_signature": action_screen_signature(None), "revision": 1}
    ok_rh, _, ack_rh, snap_rh = sa.commit_act_admission(
        s_reheld, rec_rh, shim_command={"name": "act", "args": {"decision": b_rh}}, nonce="c1",
        admitted_over=("p-hold",), decision_deadline=50.0, now_mono=11.0, now_wall=11.0,
    )
    assert ok_rh is False
    assert ack_rh["reason"] == "stale_surface"
    assert snap_rh is not None
