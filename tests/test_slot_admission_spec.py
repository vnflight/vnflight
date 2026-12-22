"""Contract and property specifications for zero-callback slot admission decisions.

Covers pure value decisions in ``vnflight.slot_admission`` and their single-apply
integration seams in ``vnflight.bridge.GameState``:
- transaction event attribution, command supersession, and held-line / settle observation,
- generic command submission, replay windows, admission trimming, and read-only observation,
- act envelope preparation, decision bindings, currency checks, and three-stage admission,
- stale lease/queue expiry sweeps, FIFO queue consumption leases, and dispatch finalization.
"""
from __future__ import annotations

from collections import OrderedDict
import pytest
from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from vnflight.action_outcome import DELIVERY_NOT_SENT
from vnflight.action_surface import interaction_fingerprint
from vnflight.admission_outcome import SlotLifecycle
from vnflight.bridge import GameState
from vnflight.decision import decision_target_key
from vnflight.reservations import Busy, ReservationError
from vnflight.slot_admission import (
    ADMISSION_DEADLINE_UNSET,
    act_payload_signature,
    blocked_mutation_error,
    build_decision_binding,
    command_replay_window_matches,
    decide_act_admission_candidate,
    decide_act_admission_commit,
    decide_act_admission_preflight,
    decide_command_observation,
    decide_command_submission,
    decide_expired_queued_commands,
    decide_finalize_act_dispatch,
    decide_head_command_lease,
    decide_settle_observation,
    decide_stale_expiries,
    decide_stale_head_acts,
    decide_supersede_for_command,
    decide_transaction_event,
    held_line_successor,
    is_act_decision_current,
    prepare_act_envelope,
    trim_command_admissions,
    validate_command_observation_envelope,
    withdraw_held_line_record,
)
from vnflight.slot_transactions import command_replay_signature


# ---------------------------------------------------------------------------
# 1. Lifecycle mutation blocking & transaction event attribution
# ---------------------------------------------------------------------------


def test_blocked_mutation_error_distinguishes_terminal_and_transient_lifecycles() -> None:
    assert blocked_mutation_error(SlotLifecycle.OPEN) is None

    closed_err = blocked_mutation_error(SlotLifecycle.CLOSED)
    assert isinstance(closed_err, ReservationError)
    assert closed_err.status == 409

    faulted_err = blocked_mutation_error(SlotLifecycle.FAULTED)
    assert isinstance(faulted_err, ReservationError)
    assert faulted_err.status == 409

    sealing_err = blocked_mutation_error(SlotLifecycle.SEALING)
    assert isinstance(sealing_err, Busy)
    assert sealing_err.not_applied is True


def test_decide_transaction_event_filters_unrelated_and_late_events() -> None:
    rec = {"action_id": 7, "transaction_state": "applied", "dispatched": True, "events": []}
    txs = {"n1": rec}

    def run(ev: dict) -> object:
        return decide_transaction_event(
            ev,
            act_transactions=txs,
            active_action_nonce="n1",
            last_settled_nonce=None,
            last_settled_at=None,
            post_settle_events=0,
            post_settle_max_events=25,
            post_settle_grace=5.0,
            current_generation=1,
            now_mono=10.0,
        )

    assert run({"type": "heartbeat"}).attributed_nonce is None
    assert run({"type": "narration", "late_delivery": True}).attributed_nonce is None
    assert run({"type": "screen_content"}).attributed_nonce is None
    assert run({"type": "command_result", "command": "save", "nonce": "n1"}).attributed_nonce is None

    passive = run({"type": "screen_content", "passive_overlay_snapshot": True})
    assert passive.attributed_nonce == "n1"
    assert passive.stamped_action_id == 7
    assert passive.updated_record is not None
    assert passive.updated_record["events"][-1]["action_id"] == 7


def test_decide_transaction_event_receipt_dispatch_and_mode_guards() -> None:
    undispatched = {"action_id": 1, "transaction_state": "accepted", "dispatched": False}
    d_undisp = decide_transaction_event(
        {"type": "command_result", "command": "act", "nonce": "n1", "success": True},
        act_transactions={"n1": undispatched},
        active_action_nonce="n1",
        last_settled_nonce=None,
        last_settled_at=None,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=12.0,
    )
    assert d_undisp.attributed_nonce is None
    assert d_undisp.ignored_reason == "act_not_dispatched"

    dispatched = {
        "action_id": 2,
        "transaction_state": "applied",
        "dispatched": True,
        "reset_generation": 1,
        "receipt_position": ("shim-a", 5),
    }
    dup_event = {
        "type": "command_result",
        "command": "act",
        "nonce": "n2",
        "success": True,
        "_source_id": "shim-a",
        "_source_seq": 5,
    }
    d_dup = decide_transaction_event(
        dup_event,
        act_transactions={"n2": dispatched},
        active_action_nonce="n2",
        last_settled_nonce=None,
        last_settled_at=None,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=12.0,
    )
    assert d_dup.attributed_nonce is None
    assert d_dup.ignored_reason == "act_result_already_recorded"

    d_forced = decide_transaction_event(
        dup_event,
        act_transactions={"n2": dispatched},
        active_action_nonce="n2",
        last_settled_nonce=None,
        last_settled_at=None,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=12.0,
        receipt_mode="live",
    )
    assert d_forced.attributed_nonce == "n2"


def test_decide_transaction_event_outcome_stamping_and_post_settle_window() -> None:
    applied = {
        "action_id": 3,
        "transaction_state": "applied",
        "dispatched": True,
        "gate_released": True,
        "gate_released_at": 9.0,
    }
    d_out = decide_transaction_event(
        {"type": "narration", "text": "Hello"},
        act_transactions={"n3": applied},
        active_action_nonce="n3",
        last_settled_nonce=None,
        last_settled_at=None,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=15.0,
    )
    assert d_out.attributed_nonce == "n3"
    assert d_out.gate_revoked is True
    assert d_out.updated_record is not None
    assert d_out.updated_record["settle_observed"] is True
    assert d_out.updated_record["settle_observed_by"] == "attributed_state_change"
    assert d_out.updated_record["settle_observed_first_at"] == 15.0
    assert d_out.updated_record["settle_observed_at"] == 15.0

    settled = {"action_id": 4, "transaction_state": "settled", "dispatched": True, "events": []}
    d_trail = decide_transaction_event(
        {"type": "narration", "text": "Trailing"},
        act_transactions={"n4": settled},
        active_action_nonce=None,
        last_settled_nonce="n4",
        last_settled_at=18.0,
        post_settle_events=2,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=20.0,
    )
    assert d_trail.attributed_nonce == "n4"
    assert d_trail.post_settle_window == ("n4", 18.0, 3)

    d_expired = decide_transaction_event(
        {"type": "narration", "text": "Too late"},
        act_transactions={"n4": settled},
        active_action_nonce=None,
        last_settled_nonce="n4",
        last_settled_at=10.0,
        post_settle_events=2,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=20.0,
    )
    assert d_expired.attributed_nonce is None
    assert d_expired.post_settle_window == (None, None, 0)


def test_decide_transaction_event_skips_drag_settle_and_compacted_or_other_settled() -> None:
    drag_rec = {
        "action_id": 5,
        "transaction_state": "applied",
        "operation": "drag",
        "dispatched": True,
    }
    d_drag = decide_transaction_event(
        {"type": "narration", "text": "During drag"},
        act_transactions={"nd": drag_rec},
        active_action_nonce="nd",
        last_settled_nonce=None,
        last_settled_at=None,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=25.0,
    )
    assert d_drag.attributed_nonce == "nd"
    assert "settle_observed" not in (d_drag.updated_record or {})

    compacted = {"action_id": 6, "transaction_state": "applied", "compacted": True}
    assert decide_transaction_event(
        {"type": "narration", "text": "x"},
        act_transactions={"nc": compacted},
        active_action_nonce="nc",
        last_settled_nonce=None,
        last_settled_at=None,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=25.0,
    ).attributed_nonce is None

    other_settled = {"action_id": 7, "transaction_state": "settled"}
    assert decide_transaction_event(
        {"type": "narration", "text": "x"},
        act_transactions={"ns": other_settled},
        active_action_nonce="ns",
        last_settled_nonce="different",
        last_settled_at=24.0,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=25.0,
    ).attributed_nonce is None


def test_decide_supersede_for_command_boundaries() -> None:
    active = {"action_nonce": "a1", "transaction_state": "applied"}
    assert not decide_supersede_for_command({"type": "narration"}, active).clear_settled_window
    assert not decide_supersede_for_command(
        {"type": "command_result", "command": "act", "success": True}, active
    ).clear_settled_window
    assert not decide_supersede_for_command(
        {"type": "command_result", "command": "load", "success": False}, active
    ).clear_settled_window
    assert not decide_supersede_for_command(
        {"type": "command_result", "command": "save", "success": True}, active
    ).clear_settled_window

    causal = decide_supersede_for_command(
        {"type": "command_result", "command": "custom_nav", "success": True, "causal_boundary": True},
        active,
    )
    assert causal.clear_settled_window is True
    assert causal.settle_record is not None
    assert causal.settle_record["settled_by"] == "superseded_by_command"
    assert causal.settle_record["superseding_command"] == "custom_nav"

    no_active = decide_supersede_for_command(
        {"type": "command_result", "command": "rewind", "success": True},
        {"action_nonce": "a2", "transaction_state": "accepted"},
    )
    assert no_active.clear_settled_window is True
    assert no_active.settle_record is None


# ---------------------------------------------------------------------------
# 2. Held-line successor, withdrawal & settle observation
# ---------------------------------------------------------------------------


def test_held_line_successor_and_withdrawal_transitions() -> None:
    rec = {
        "transaction_state": "applied",
        "initial_interaction_serial": 10,
        "events": [{"type": "dialogue", "_source_seq": 4}],
    }
    good_screen = {
        "playback_status": {
            "auto_advance_requested": False,
            "native_afm_enabled": False,
            "pause_reason": None,
            "line_awaits_click": True,
        },
        "_auto_advancing": False,
        "interaction_serial": 11,
        "_source_id": "s1",
        "_source_seq": 5,
    }
    assert held_line_successor(rec, good_screen) is True
    assert held_line_successor(rec, None) is False
    assert held_line_successor(rec, {**good_screen, "_auto_advancing": True}) is False
    assert held_line_successor(rec, {**good_screen, "interaction_serial": 10}) is False
    assert held_line_successor(rec, {**good_screen, "interaction_serial": True}) is False
    assert held_line_successor(rec, {**good_screen, "choice_request_id": "c1"}) is False
    assert held_line_successor(rec, {**good_screen, "awaited_screens": ["map"]}) is False
    assert held_line_successor(rec, {**good_screen, "_source_seq": 4}) is False

    held_rec = {
        **rec,
        "settled_by": "held_line_successor",
        "held_line_frame": (11, 5),
        "settled_screen": {"_source_id": "s1"},
    }
    assert withdraw_held_line_record(held_rec, good_screen, now_mono=30.0) is None
    assert withdraw_held_line_record(
        held_rec,
        {**good_screen, "interaction_serial": 12, "_source_seq": 5, "playback_status": {}},
        now_mono=30.0,
    ) is None
    assert withdraw_held_line_record(
        held_rec,
        {**good_screen, "interaction_serial": 12, "_source_seq": 6, "_source_id": "other", "playback_status": {}},
        now_mono=30.0,
    ) is None

    moved = {
        "interaction_serial": 12,
        "_source_id": "s1",
        "_source_seq": 6,
        "playback_status": {"auto_advance_requested": True},
        "_auto_advancing": True,
    }
    withdrawn = withdraw_held_line_record(held_rec, moved, now_mono=30.0)
    assert withdrawn is not None
    assert "settled_by" not in withdrawn
    assert "held_line_frame" not in withdrawn
    assert "settled_screen" not in withdrawn
    assert withdrawn["settle_observed_by"] == "attributed_state_change"
    assert withdrawn["settle_observed_at"] == 30.0


def test_decide_settle_observation_render_floor_and_auto_advancing_withdrawal() -> None:
    base = {
        "transaction_state": "applied",
        "click_render_floor": ("s1", 10, 2),
        "initial_screen_signature": "sig-0",
        "initial_request_id": "req-0",
        "revision": 1,
    }
    assert not decide_settle_observation(None, now_mono=5.0).matched
    assert not decide_settle_observation({**base, "operation": "drag"}, now_mono=5.0).matched
    assert not decide_settle_observation(
        {**base, "transaction_state": "accepted"}, ended=False, now_mono=5.0
    ).matched

    stale_frames = [
        {"_source_id": "s2", "_source_lane": "story", "timeline_serial": 2, "_source_seq": 11},
        {"_source_id": "s1", "_source_lane": "overlay", "timeline_serial": 2, "_source_seq": 11},
        {"_source_id": "s1", "_source_lane": "story", "timeline_serial": 1, "_source_seq": 11},
        {"_source_id": "s1", "_source_lane": "story", "timeline_serial": 2, "_source_seq": 10},
    ]
    for frame in stale_frames:
        res = decide_settle_observation(base, screen=frame, screen_signature="sig-1", now_mono=5.0)
        assert res.matched is False
        assert res.record_updated is False

    held = {
        **base,
        "initial_interaction_serial": 3,
        "events": [{"type": "narration", "_source_seq": 11}],
        "settled_by": "held_line_successor",
        "held_line_frame": (4, 12),
        "settled_screen": {"_source_id": "s1"},
    }
    auto_frame = {
        "_source_id": "s1",
        "_source_lane": "story",
        "timeline_serial": 2,
        "_source_seq": 13,
        "interaction_serial": 5,
        "_auto_advancing": True,
    }
    auto_res = decide_settle_observation(held, screen=auto_frame, screen_signature="sig-2", now_mono=9.0)
    assert auto_res.matched is False
    assert auto_res.record_updated is True
    assert auto_res.record is not None
    assert "held_line_frame" not in auto_res.record


def test_decide_settle_observation_choice_and_interaction_successors() -> None:
    choice_rec = {
        "transaction_state": "applied",
        "interaction_type": "choice",
        "resolved_as": "choice",
        "choice_render_floor": ("s1", 10, 1),
        "initial_request_id": "r1",
        "initial_request_signature": "rsig1",
        "initial_request_content_signature": "rcsig1",
        "initial_screen_signature": "ssig1",
        "settle_observed": True,
        "settle_observed_by": "attributed_state_change",
        "revision": 2,
    }
    reissued = decide_settle_observation(
        choice_rec,
        pending={"id": "r2", "type": "choice_request"},
        pending_content_signature="rcsig1",
        now_mono=14.0,
    )
    assert reissued.matched is False

    slot_req = {"id": "r2", "type": "choice_request"}
    rendered_screen = {
        "_source_id": "s1",
        "_source_lane": "story",
        "timeline_serial": 1,
        "_source_seq": 12,
        "choice_request_id": "r2",
    }
    succ = decide_settle_observation(
        choice_rec,
        slot_pending_request=slot_req,
        screen=rendered_screen,
        screen_signature="ssig2",
        now_mono=15.0,
    )
    assert succ.matched is True
    assert succ.record is not None
    assert succ.record["settled_by"] == "choice_request_successor"
    assert succ.record["settled_pending"]["id"] == "r2"
    assert "settle_observed_by" not in succ.record
    assert succ.record["revision"] == 3

    title_screen = {
        "_source_id": "s1",
        "_source_lane": "story",
        "timeline_serial": 1,
        "_source_seq": 14,
        "title_showing": True,
        "interactions": [
            {"source": "button", "screen": "main_menu", "type": "button", "label": "Start", "enabled": True}
        ],
    }
    title_succ = decide_settle_observation(
        choice_rec,
        screen=title_screen,
        screen_signature="ssig-title",
        now_mono=16.0,
    )
    assert title_succ.matched is True
    assert title_succ.record is not None
    assert title_succ.record["settled_by"] == "native_choice_screen_successor"


def test_decide_settle_observation_custom_choice_and_ended_paths() -> None:
    ui_rec = {
        "transaction_state": "applied",
        "interaction_type": "choice",
        "resolved_as": "button",
        "wait_after_action": False,
        "story_entry": False,
        "click_executed": True,
        "click_render_floor": ("s1", 5, 1),
        "initial_screen_signature": "ssig0",
        "initial_button_content_signature": "",
        "initial_interaction_serial": 1,
        "revision": 1,
    }
    next_ui = {
        "_source_id": "s1",
        "_source_lane": "story",
        "timeline_serial": 1,
        "_source_seq": 6,
        "interaction_serial": 2,
        "awaited_screens": ["inventory"],
        "interactions": [
            {
                "source": "button",
                "screen": "inventory",
                "type": "button",
                "display_label": "Close",
                "label": "Close",
                "enabled": True,
            }
        ],
    }
    res_ui = decide_settle_observation(
        ui_rec,
        screen=next_ui,
        screen_signature="ssig1",
        now_mono=20.0,
    )
    assert res_ui.matched is True
    assert res_ui.record is not None
    assert res_ui.record["settled_by"] == "interaction_successor"

    ended_res = decide_settle_observation(
        {"transaction_state": "accepted", "revision": 1},
        ended=True,
        now_mono=22.0,
    )
    assert ended_res.matched is True
    assert ended_res.record is not None
    assert ended_res.record["ended"] is True


# ---------------------------------------------------------------------------
# 3. Generic command submission, replay window, trimming & observation
# ---------------------------------------------------------------------------


def _base_command_kwargs(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "nonce_conflict": False,
        "prior_record": None,
        "has_retained_result": False,
        "instance_id": "inst-1",
        "reset_generation": 2,
        "back_epoch": 3,
        "replay_floor": 1,
        "replay_epoch": 5,
        "slot_lifecycle": SlotLifecycle.OPEN,
        "slot_phase": SlotLifecycle.OPEN,
        "has_generation_fence": False,
        "stream_closed": False,
        "stream_closed_message": "Stream closed.",
        "restoration_pending": False,
        "active_restoration_nonce": None,
        "restoration_invalidations": (),
        "load_applied_nonces": frozenset(),
        "pending_command_names": (),
        "max_pending_commands": 8,
        "event_counter": 42,
        "now_mono": 100.0,
        "generated_nonce": "gen-nonce-1",
    }
    base.update(overrides)
    return base


def test_command_replay_window_rejects_booleans_and_out_of_bounds_epochs() -> None:
    cmd = {"instance_id": "i1", "reset_generation": 2, "command_replay_epoch": 4}
    assert command_replay_window_matches(
        cmd, instance_id="i1", reset_generation=2, replay_floor=3, replay_epoch=5
    )
    assert not command_replay_window_matches(
        {**cmd, "reset_generation": True},
        instance_id="i1",
        reset_generation=1,
        replay_floor=0,
        replay_epoch=5,
    )
    assert not command_replay_window_matches(
        {**cmd, "command_replay_epoch": True},
        instance_id="i1",
        reset_generation=2,
        replay_floor=0,
        replay_epoch=5,
    )
    assert not command_replay_window_matches(
        {**cmd, "command_replay_epoch": 2},
        instance_id="i1",
        reset_generation=2,
        replay_floor=3,
        replay_epoch=5,
    )
    assert not command_replay_window_matches(
        {**cmd, "command_replay_epoch": 6},
        instance_id="i1",
        reset_generation=2,
        replay_floor=3,
        replay_epoch=5,
    )


def test_decide_command_submission_envelope_and_load_back_guards() -> None:
    bad_nonce = decide_command_submission({"name": "save", "nonce": "   "}, **_base_command_kwargs())
    assert not bad_nonce.ok and bad_nonce.ack_updates["reason"] == "invalid_command_nonce"

    act_cmd = decide_command_submission({"name": "act", "nonce": "n1"}, **_base_command_kwargs())
    assert not act_cmd.ok and "transactional" in act_cmd.message

    no_name = decide_command_submission({}, **_base_command_kwargs())
    assert not no_name.ok and "Missing 'name'" in no_name.message

    back_no_nonce = decide_command_submission({"name": "back"}, **_base_command_kwargs())
    assert not back_no_nonce.ok and "Back requires" in back_no_nonce.message

    load_no_nonce = decide_command_submission({"name": "load"}, **_base_command_kwargs())
    assert not load_no_nonce.ok and load_no_nonce.ack_updates["reason"] == "missing_nonce"

    load_no_inst = decide_command_submission({"name": "load", "nonce": "ln1"}, **_base_command_kwargs())
    assert not load_no_inst.ok and load_no_inst.ack_updates["reason"] == "missing_instance"

    load_bool_gen = decide_command_submission(
        {"name": "load", "nonce": "ln1", "instance_id": "inst-1", "reset_generation": True},
        **_base_command_kwargs(),
    )
    assert not load_bool_gen.ok and load_bool_gen.ack_updates["reason"] == "missing_generation"


def test_decide_command_submission_conflicts_dedup_and_load_cancellation() -> None:
    conflict = decide_command_submission(
        {"name": "save", "nonce": "c1"}, **_base_command_kwargs(nonce_conflict=True)
    )
    assert not conflict.ok and conflict.ack_updates["reason"] == "nonce_family_mismatch"

    back_cmd = {"name": "back", "nonce": "b1"}
    stale_back = decide_command_submission(
        back_cmd,
        **_base_command_kwargs(
            prior_record={"back_identity": ("inst-1", 2, 1), "signature": command_replay_signature(back_cmd)}
        ),
    )
    assert not stale_back.ok and stale_back.ack_updates["reason"] == "back_timeline_superseded"
    assert stale_back.touch_prior_nonce == "b1"

    load_cmd = {
        "name": "load",
        "nonce": "l1",
        "instance_id": "inst-1",
        "reset_generation": 2,
        "args": {"slot": "1-1"},
    }
    mismatch = decide_command_submission(
        load_cmd,
        **_base_command_kwargs(prior_record={"signature": "{\"different\":1}", "result": (True, "ok")}),
    )
    assert not mismatch.ok and mismatch.ack_updates["reason"] == "load_retry_payload_mismatch"

    cancelled_prior = {
        "signature": command_replay_signature(load_cmd),
        "result": (True, "Command 'load' submitted."),
        "cancelled_result": {
            "error": "Superseded before dispatch.",
            "delivery": DELIVERY_NOT_SENT,
            "retry_safe": False,
            "execution_applied": False,
        },
    }
    canc_res = decide_command_submission(
        load_cmd, **_base_command_kwargs(prior_record=cancelled_prior)
    )
    assert not canc_res.ok
    assert canc_res.ack_updates["reason"] == "load_superseded_before_dispatch"


def test_decide_command_submission_lifecycle_queue_and_acceptance_records() -> None:
    expired_win = decide_command_submission(
        {"name": "save", "nonce": "s1", "command_replay_epoch": 0, "instance_id": "inst-1", "reset_generation": 2},
        **_base_command_kwargs(),
    )
    assert not expired_win.ok and expired_win.ack_updates["reason"] == "command_replay_window_expired"

    closed = decide_command_submission(
        {"name": "save", "nonce": "s1"}, **_base_command_kwargs(slot_lifecycle=SlotLifecycle.CLOSED)
    )
    assert not closed.ok and closed.ack_updates["reason"] == "slot_closed"

    busy = decide_command_submission(
        {"name": "save", "nonce": "s1"}, **_base_command_kwargs(slot_lifecycle=SlotLifecycle.SEALING)
    )
    assert isinstance(busy.raise_error, Busy)

    rest_pending = decide_command_submission(
        {"name": "advance", "nonce": "a1"}, **_base_command_kwargs(restoration_pending=True)
    )
    assert not rest_pending.ok
    assert rest_pending.ack_updates["reason"] == "load_presentation_pending"
    assert rest_pending.ack_updates["retry_safe"] is True

    full = decide_command_submission(
        {"name": "save", "nonce": "s2"},
        **_base_command_kwargs(pending_command_names=("save", "rewind"), max_pending_commands=2),
    )
    assert not full.ok and full.ack_updates["reason"] == "queue_full"

    accepted_load = decide_command_submission(
        {
            "name": "load",
            "nonce": "l-ok",
            "instance_id": "inst-1",
            "reset_generation": 2,
            "args": {"slot": "quick-1"},
        },
        **_base_command_kwargs(pending_command_names=("save",)),
    )
    assert accepted_load.ok is True
    assert accepted_load.next_replay_epoch == 6
    assert accepted_load.ack_updates["start_seq"] == 42
    assert accepted_load.new_nonce_record is not None
    rec_nonce, rec_body = accepted_load.new_nonce_record
    assert rec_nonce == "l-ok"
    assert rec_body["queued_behind"] is True
    assert rec_body["load_identity"]["requested_slot"] == "quick-1"


def test_trim_command_admissions_pins_pending_delivered_and_recent_loads() -> None:
    recent: OrderedDict[str, dict] = OrderedDict(
        [
            ("n1", {"admission": 1}),
            ("n2", {"admission": 2}),
            ("n3", {"admission": 3, "execution_pending": True, "load_identity": {"slot": "1"}}),
            ("n4", {"admission": 4}),
            ("n5", {"admission": 5}),
        ]
    )
    assert trim_command_admissions(
        recent,
        max_nonces=5,
        max_result_nonces=2,
        pending_nonces=set(),
        delivered_nonces=set(),
        replay_floor=0,
        replay_epoch=5,
    ) == ([], 0)

    evicted, new_floor = trim_command_admissions(
        recent,
        max_nonces=3,
        max_result_nonces=2,
        pending_nonces={"n1"},
        delivered_nonces={"n4"},
        replay_floor=0,
        replay_epoch=5,
    )
    assert evicted == ["n2", "n5"]
    assert new_floor == 5


def test_command_observation_validation_and_outcomes() -> None:
    assert validate_command_observation_envelope({"name": "save", "nonce": "n1", "args": {"slot": "1"}})
    assert not validate_command_observation_envelope({"name": "act", "nonce": "n1"})
    assert not validate_command_observation_envelope({"name": "save", "nonce": "  "})
    assert not validate_command_observation_envelope({"name": "save", "nonce": "n1", "extra": 1})
    assert not validate_command_observation_envelope({"name": "save", "nonce": "n1", "args": []})

    not_recv = decide_command_observation(
        {
            "name": "save",
            "nonce": "s-miss",
            "instance_id": "inst-1",
            "reset_generation": 2,
            "command_replay_epoch": 4,
        },
        nonce_conflict=False,
        prior=None,
        receipt=None,
        rewind_landing=None,
        restoration=None,
        load_applied_nonces=frozenset(),
        pending_command_nonces=frozenset(),
        instance_id="inst-1",
        reset_generation=2,
        replay_floor=2,
        replay_epoch=5,
    )
    assert not not_recv.ok
    assert not_recv.ack["reason"] == "command_not_received"
    assert not_recv.ack["retry_safe"] is True

    landing_src = {"cursor": 12, "held": True}
    rew_obs = decide_command_observation(
        {"name": "rewind", "nonce": "rw-1"},
        nonce_conflict=False,
        prior=None,
        receipt={"command": "rewind", "nonce": "rw-1", "success": True},
        rewind_landing=landing_src,
        restoration=None,
        load_applied_nonces=frozenset(),
        pending_command_nonces=frozenset(),
        instance_id="inst-1",
        reset_generation=2,
        replay_floor=0,
        replay_epoch=5,
    )
    assert rew_obs.ok is True
    assert rew_obs.attach_receipt_view is True
    assert rew_obs.ack["rewind_landing"] == {"cursor": 12, "held": True}
    assert rew_obs.ack["rewind_landing"] is not landing_src


# ---------------------------------------------------------------------------
# 4. Act envelope, decision binding, 3-phase admission & queue leases
# ---------------------------------------------------------------------------


def test_prepare_act_envelope_and_payload_signature_invariance() -> None:
    bad_fp = prepare_act_envelope({"name": "act", "request_fingerprint": "not-hex"}, "n1")
    assert bad_fp.valid is False
    assert bad_fp.rejection_ack is not None
    assert bad_fp.rejection_ack["reason"] == "invalid_payload"

    good_fp = "a" * 64
    cmd_a = {
        "name": "act",
        "nonce": "n-a",
        "reset_generation": 1,
        "request_fingerprint": good_fp,
        "decision_expires_at": 100.0,
        "_invocation": {"tool": "act", "target": 1},
        "args": {"index": 0},
    }
    cmd_b = {**cmd_a, "nonce": "n-b", "decision_expires_at": 200.0}
    prep_a = prepare_act_envelope(cmd_a, "n-a")
    prep_b = prepare_act_envelope(cmd_b, "n-b")
    assert prep_a.valid and prep_b.valid
    assert prep_a.payload_signature == prep_b.payload_signature
    assert "_invocation" not in (prep_a.shim_command or {})
    assert act_payload_signature({**cmd_a, "args": {"index": 1}}) != prep_a.payload_signature


def _sample_decision_binding() -> tuple[dict, dict, dict]:
    req = {"id": "req-1", "type": "choice_request", "choices": [{"text": "Go", "enabled": True}]}
    gs_dict = {"interaction_serial": 4, "interactions": []}
    binding = build_decision_binding(
        current_game_state=gs_dict,
        pending_request=req,
        instance_id="inst-1",
        reset_generation=1,
        back_epoch=0,
        shim_timeline_serial=2,
        shim_instance="shim-1",
        shim_interaction_owner="story",
        target_occurrences={},
        actionable_item_fields=frozenset({"label", "type", "enabled", "screen"}),
        request_target_fields=frozenset({"choices"}),
    )
    return req, gs_dict, binding


def test_decision_binding_currency_and_preflight_deadline() -> None:
    req, gs_dict, binding = _sample_decision_binding()
    cmd = {"name": "act", "nonce": "act-1", "instance_id": "inst-1", "reset_generation": 1, "args": {"index": 0, "decision": binding}}
    assert is_act_decision_current(
        cmd,
        deadline=ADMISSION_DEADLINE_UNSET,
        stored_record_deadline=50.0,
        now_mono=40.0,
        now_wall=1000.0,
        current_game_state=gs_dict,
        pending_request=req,
        interactions=(),
        current_binding=binding,
    )
    assert not is_act_decision_current(
        cmd,
        deadline=ADMISSION_DEADLINE_UNSET,
        stored_record_deadline=40.0,
        now_mono=40.0,
        now_wall=1000.0,
        current_game_state=gs_dict,
        pending_request=req,
        interactions=(),
        current_binding=binding,
    )
    prep = prepare_act_envelope(cmd, "act-1")
    pre = decide_act_admission_preflight(
        cmd,
        nonce="act-1",
        payload_signature=prep.payload_signature,
        supplied_generation=1,
        prior=None,
        slot_lifecycle=SlotLifecycle.OPEN,
        stream_closed=False,
        stream_closed_message="Closed",
        instance_id="inst-1",
        reset_generation=1,
        restoration_pending=False,
        queued_max_age=30.0,
        now_mono=10.0,
        now_wall=1000.0,
        current_game_state=gs_dict,
        pending_request=req,
        interactions=(),
        current_binding=binding,
    )
    assert pre.outcome == "proceed" and pre.decision_deadline == 40.0


def test_act_admission_candidate_and_commit_transitions() -> None:
    req, gs_dict, binding = _sample_decision_binding()
    cmd = {"name": "act", "nonce": "act-1", "instance_id": "inst-1", "reset_generation": 1, "args": {"index": 0, "decision": binding}}
    prep = prepare_act_envelope(cmd, "act-1")
    cand = decide_act_admission_candidate(
        cmd,
        shim_command=prep.shim_command or cmd,
        nonce="act-1",
        slot_id=1,
        fingerprint=None,
        invocation=None,
        payload_signature=prep.payload_signature,
        supplied_generation=1,
        decision_deadline=40.0,
        act_transactions={},
        slot_lifecycle=SlotLifecycle.OPEN,
        reset_generation=1,
        pending_commands_count=0,
        max_pending_commands=8,
        pending_request=req,
        current_game_state=gs_dict,
        interactions=(),
        current_binding=binding,
        initial_request_signature="rsig",
        initial_request_content_signature="rcsig",
        initial_screen_signature="ssig",
        initial_screen_choice_content_signature="scsig",
        delivered_source_positions=(("shim-1", 9),),
        shim_instance="shim-1",
        story_lane_position=7,
        next_action_id=1,
        event_counter=5,
        now_wall=1000.0,
        now_mono=10.0,
        structural_grace=0.5,
        choice_attributed_grace=1.0,
        attributed_grace=1.0,
    )
    assert cand.outcome == "candidate" and cand.record is not None
    assert (cand.record["_source_id"], cand.record["_source_seq"]) == ("shim-1", 9)

    commit_kw = dict(
        shim_command=cand.shim_command or cmd,
        nonce="act-1",
        admitted_over=cand.admitted_over,
        decision_deadline=40.0,
        act_transactions={"act-1": cand.record},
        slot_lifecycle=SlotLifecycle.OPEN,
        current_request_signature="rsig",
        current_screen_signature="ssig",
        exit_error=None,
        now_mono=11.0,
        now_wall=1001.0,
        current_game_state=gs_dict,
        pending_request=req,
        interactions=(),
        current_binding=binding,
        structural_grace=0.5,
        choice_attributed_grace=1.0,
        attributed_grace=1.0,
    )
    committed = decide_act_admission_commit(cand.record, current_request_id="req-1", **commit_kw)
    assert committed.outcome == "committed" and committed.ok is True
    revoked = decide_act_admission_commit(cand.record, current_request_id="req-2", **commit_kw)
    assert revoked.outcome == "retired_before_dispatch" and revoked.ok is False
    assert revoked.record is not None and revoked.record["reason"] == "stale_surface"


def test_decide_stale_expiries_and_expired_queued_commands() -> None:
    txs = {
        "disp-old": {
            "action_nonce": "disp-old",
            "transaction_state": "accepted",
            "dispatched": True,
            "dispatched_at": 10.0,
            "revision": 1,
        },
        "queued-exp": {
            "action_nonce": "queued-exp",
            "transaction_state": "accepted",
            "dispatched": False,
            "decision_deadline": 25.0,
            "revision": 1,
        },
    }
    pending = [
        {"name": "act", "nonce": "disp-old"},
        {"name": "save", "nonce": "s-exp"},
    ]
    recent = {
        "s-exp": {"queued_at": 5.0, "queued_behind": True, "dispatched": False},
    }
    exp = decide_stale_expiries(
        txs,
        pending,
        recent,
        now_mono=30.0,
        lease_ttl=15.0,
        queued_max_age=20.0,
    )
    assert len(exp.unconfirmed_act_updates) == 1
    assert exp.unconfirmed_act_updates[0][0] == "disp-old"
    assert exp.unconfirmed_act_updates[0][1]["reason"] == "shim_result_unconfirmed"
    assert exp.overdue_act_nonces == frozenset({"queued-exp"})
    assert exp.overdue_act_retirements[0][1]["reason"] == "decision_expired_before_dispatch"
    assert len(exp.retired_command_receipts) == 1
    assert exp.retired_command_receipts[0]["nonce"] == "s-exp"
    assert exp.retired_command_receipts[0]["reason"] == "queue_expired_before_dispatch"
    assert decide_expired_queued_commands(
        [{"name": "save", "nonce": "head-only"}],
        {"head-only": {"queued_at": 1.0, "queued_behind": False, "dispatched": False}},
        now_mono=50.0,
        queued_max_age=10.0,
    ) == []


def test_decide_stale_head_acts_lease_stamping_and_finalize_dispatch() -> None:
    txs = {
        "stale-head": {
            "action_nonce": "stale-head",
            "action_id": 1,
            "transaction_state": "accepted",
            "reset_generation": 1,
            "dispatched": False,
        }
    }
    pop_count, retired = decide_stale_head_acts(
        [{"name": "act", "nonce": "stale-head"}, {"name": "save", "nonce": "s1"}],
        txs,
        reset_generation=2,
        now_mono=10.0,
        now_wall=100.0,
        current_game_state=None,
        pending_request=None,
        interactions=(),
        current_binding={},
    )
    assert pop_count == 1
    assert retired[0][1]["reason"] == "timeline_superseded"

    back_lease = decide_head_command_lease(
        {"name": "back", "nonce": "b1"},
        act_record=None,
        accepted_command_record={"back_identity": ("inst-1", 2, 0), "dispatched": False},
        now_mono=50.0,
        last_lease_stamp=50.0,
        reserve_delay=2.0,
        instance_id="inst-1",
        reset_generation=2,
        back_epoch=0,
        back_dispatch_serial=4,
    )
    assert back_lease.served_command is not None
    assert back_lease.served_command["instance_id"] == "inst-1"
    assert back_lease.next_back_dispatch_serial == 5
    assert back_lease.next_last_lease_stamp > 50.0

    act_rec = {
        "action_nonce": "a-live",
        "action_id": 3,
        "transaction_state": "accepted",
        "reset_generation": 2,
        "dispatched": True,
        "reserved_at": 60.0,
        "_dispatch_previously_possible": False,
    }
    binding = {"instance_id": "inst-1", "reset_generation": 2, "epoch": 0, "target_occurrences": {}}
    prior_applied = {
        "action_nonce": "a-old",
        "action_id": 2,
        "transaction_state": "applied",
        "gate_released": True,
    }
    ok, priors = decide_finalize_act_dispatch(
        "a-live",
        60.0,
        slot_phase=SlotLifecycle.OPEN,
        has_generation_fence=False,
        act_transactions={"a-old": prior_applied, "a-live": act_rec},
        pending_commands=[{"name": "act", "nonce": "a-live", "args": {"decision": binding}}],
        reset_generation=2,
        now_mono=61.0,
        now_wall=200.0,
        current_game_state=None,
        pending_request=None,
        interactions=(),
        current_binding=binding,
    )
    assert ok is True
    assert priors == [("a-old", "superseded_after_idle")]


# ---------------------------------------------------------------------------
# 5. Stateful GameState queue, replay & act-admission model
# ---------------------------------------------------------------------------


class SlotAdmissionStateMachine(RuleBasedStateMachine):
    """Verify GameState command replay, queue leases, and act admission invariants."""

    def __init__(self) -> None:
        super().__init__()
        self.gs = GameState()
        self.gs.instance_id = "inst-prop"
        self.gs.reset_generation = 1
        self.gs.set_pending_request(
            {
                "type": "choice_request",
                "id": "req-init",
                "choices": [{"text": "Alpha", "enabled": True}, {"text": "Beta", "enabled": True}],
            }
        )
        self.submitted_cmds: dict[str, str] = {}
        self.seq = 0

    @rule(cmd_name=st.sampled_from(["save", "rewind", "skip"]))
    def submit_and_deduplicate_command(self, cmd_name: str) -> None:
        self.seq += 1
        nonce = f"cmd-{self.seq}"
        ok1, msg1, _ = self.gs.submit_command_with_ack({"name": cmd_name, "nonce": nonce})
        if ok1:
            self.submitted_cmds[nonce] = cmd_name
            ok2, msg2, _ = self.gs.submit_command_with_ack({"name": cmd_name, "nonce": nonce})
            assert ok2 is True and msg2 == msg1
            ok_bad, _, ack_bad = self.gs.submit_command_with_ack({"name": "quit", "nonce": nonce})
            assert ok_bad is False
            assert ack_bad.get("reason") == "command_retry_payload_mismatch"

    @rule()
    def consume_and_complete_head_command(self) -> None:
        served = self.gs.consume_command()
        if served is None:
            return
        nonce = served.get("nonce")
        if served.get("name") != "act" and nonce:
            self.gs.push_event(
                {
                    "type": "command_result",
                    "command": served["name"],
                    "nonce": nonce,
                    "success": True,
                }
            )
            ok_obs, _, ack_obs = self.gs.observe_command_result({"name": served["name"], "nonce": nonce})
            assert ok_obs is True
            assert ack_obs.get("command_result", {}).get("nonce") == nonce

    @rule(choice_idx=st.integers(min_value=0, max_value=1))
    def submit_and_settle_act(self, choice_idx: int) -> None:
        if self.gs.pending_request is None:
            return
        self.seq += 1
        nonce = f"act-{self.seq}"
        with self.gs._lock:
            binding = self.gs._decision_binding_locked()
        ok, _, view = self.gs.submit_command_with_ack(
            {
                "name": "act",
                "nonce": nonce,
                "instance_id": self.gs.instance_id,
                "reset_generation": self.gs.reset_generation,
                "args": {"index": choice_idx, "decision": binding},
            }
        )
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
    matched = command_replay_window_matches(
        {"instance_id": "i1", "reset_generation": 3, "command_replay_epoch": probe},
        instance_id="i1",
        reset_generation=3,
        replay_floor=floor,
        replay_epoch=epoch,
    )
    assert matched is (floor <= probe <= epoch)


# ---------------------------------------------------------------------------
# 6. Branch-precision & GameState caller-seam contracts
# ---------------------------------------------------------------------------


def test_settle_observation_ui_return_story_choice_title_chrome_and_held_line() -> None:
    btn_sig = '[{"label":"open","screen":"hud","type":"button"}]'
    custom_base = {
        "transaction_state": "applied",
        "interaction_type": "choice",
        "resolved_as": "button",
        "wait_after_action": False,
        "story_entry": False,
        "click_executed": True,
        "click_render_floor": ("s1", 5, 1),
        "initial_screen_signature": "ssig0",
        "initial_button_content_signature": btn_sig,
        "initial_screen_choice_content_signature": "csig0",
        "revision": 1,
    }
    ui_screen = {
        "_source_id": "s1",
        "_source_lane": "story",
        "timeline_serial": 1,
        "_source_seq": 6,
        "interactions": [{"source": "button", "screen": "bag", "type": "button", "label": "Use", "enabled": True}],
    }
    assert decide_settle_observation(custom_base, screen=ui_screen, screen_signature="ssig1", now_mono=5.0).matched
    assert not decide_settle_observation(
        {**custom_base, "wait_after_action": True}, screen=ui_screen, screen_signature="ssig1", now_mono=5.0
    ).matched
    assert not decide_settle_observation(
        {**custom_base, "story_entry": True}, screen=ui_screen, screen_signature="ssig1", now_mono=5.0
    ).matched
    assert not decide_settle_observation(
        {**custom_base, "click_executed": False}, screen=ui_screen, screen_signature="ssig1", now_mono=5.0
    ).matched
    assert not decide_settle_observation(
        {**custom_base, "click_render_floor": None}, screen=ui_screen, screen_signature="ssig1", now_mono=5.0
    ).matched
    assert decide_settle_observation(
        {**custom_base, "story_entry": True},
        screen=ui_screen,
        screen_signature="ssig1",
        choice_content_signature="csig1",
        now_mono=5.0,
    ).matched

    fallback_choice = {
        "transaction_state": "applied",
        "resolved_as": "choice",
        "choice_render_floor": ("s1", 1, 1),
        "initial_screen_signature": "ssig0",
        "revision": 1,
    }
    chrome_only = {
        "_source_id": "s1",
        "_source_lane": "story",
        "timeline_serial": 1,
        "_source_seq": 2,
        "title_showing": True,
        "interactions": [
            {"source": "button", "screen": "quick_menu", "type": "button", "label": "Save", "enabled": True},
            {"source": "button", "screen": "hud", "type": "info", "label": "Day 1", "enabled": True},
        ],
    }
    assert not decide_settle_observation(
        fallback_choice, screen=chrome_only, screen_signature="ssig-c", now_mono=6.0
    ).matched
    assert not decide_settle_observation(
        {**fallback_choice, "initial_request_id": "r0", "initial_request_content_signature": "same"},
        pending={"id": "r1"},
        pending_content_signature="same",
        ended=False,
        now_mono=6.0,
    ).matched

    held_rec = {
        "transaction_state": "applied",
        "resolved_as": "button",
        "interaction_type": "other",
        "initial_interaction_serial": 1,
        "initial_screen_signature": "same-sig",
        "events": [{"type": "narration", "_source_seq": 3}, {"type": "narration", "_source_seq": "bad"}],
        "revision": 1,
    }
    held_screen = {
        "interaction_serial": 2,
        "_source_seq": 4,
        "_auto_advancing": False,
        "playback_status": {
            "auto_advance_requested": False,
            "native_afm_enabled": False,
            "pause_reason": None,
            "line_awaits_click": True,
        },
    }
    held_dec = decide_settle_observation(
        held_rec, screen=held_screen, screen_signature="same-sig", now_mono=7.0
    )
    assert held_dec.matched and held_dec.record is not None
    assert held_dec.record["settled_by"] == "held_line_successor"
    assert held_dec.record["held_line_frame"] == (2, 4)


def test_command_submission_ack_fields_and_prior_load_invalidation_edges() -> None:
    d_auto = decide_command_submission({"name": "save"}, **_base_command_kwargs(generated_nonce=None))
    assert d_auto.ok and d_auto.enqueue_command is not None
    assert len(d_auto.enqueue_command["nonce"]) == 32

    d_inv = decide_command_submission({"name": "save", "nonce": ""}, **_base_command_kwargs())
    assert d_inv.ack_updates == {
        "reason": "invalid_command_nonce",
        "accepted": False,
        "delivery": DELIVERY_NOT_SENT,
        "execution_applied": False,
    }

    d_conf = decide_command_submission(
        {"name": "save", "nonce": "n1"}, **_base_command_kwargs(nonce_conflict=True)
    )
    assert d_conf.ack_updates == {
        "reason": "nonce_family_mismatch",
        "command_nonce": "n1",
        "retry_safe": False,
        "delivery": DELIVERY_NOT_SENT,
        "execution_applied": False,
        "accepted": False,
    }

    back_cmd = {"name": "back", "nonce": "b1"}
    d_back = decide_command_submission(
        back_cmd, **_base_command_kwargs(prior_record={"back_identity": ("other", 2, 3)})
    )
    assert d_back.ack_updates == {
        "reason": "back_timeline_superseded",
        "command_nonce": "b1",
        "accepted": False,
        "retry_safe": False,
        "outcome_unconfirmed": True,
        "mutation_may_have_applied": True,
    }

    d_mis = decide_command_submission(
        {"name": "save", "nonce": "s1"},
        **_base_command_kwargs(prior_record={"signature": '{"name":"quit"}'}),
    )
    assert d_mis.ack_updates == {
        "reason": "command_retry_payload_mismatch",
        "command_nonce": "s1",
        "accepted": False,
        "retry_safe": False,
        "outcome_unconfirmed": True,
        "mutation_may_have_applied": True,
    }

    load_cmd = {"name": "load", "nonce": "l1", "instance_id": "inst-1", "reset_generation": 2}
    load_prior = {"signature": command_replay_signature(load_cmd), "result": (True, "ok"), "start_seq": 9}
    inv_rec = ({"command_nonce": "l1", "restore_id": "r1", "superseded_by": "reset", "dispatched": False},)
    d_fenced = decide_command_submission(
        load_cmd,
        **_base_command_kwargs(prior_record=load_prior, has_generation_fence=True, restoration_invalidations=inv_rec),
    )
    assert d_fenced.ok is True and d_fenced.ack_updates == {"start_seq": 9}

    d_inv_load = decide_command_submission(
        load_cmd,
        **_base_command_kwargs(prior_record=load_prior, restoration_invalidations=inv_rec),
    )
    assert d_inv_load.ok is False and d_inv_load.ack_updates["start_seq"] == 9


def test_command_submission_refusal_acks_and_trim_boundaries() -> None:
    d_exp = decide_command_submission(
        {"name": "save", "nonce": "s1", "command_replay_epoch": 99, "instance_id": "inst-1", "reset_generation": 2},
        **_base_command_kwargs(),
    )
    assert d_exp.ack_updates == {
        "reason": "command_replay_window_expired",
        "command_nonce": "s1",
        "outcome_unconfirmed": True,
        "mutation_may_have_applied": True,
        "confirmed": False,
        "pending": False,
        "retry_safe": False,
    }

    d_closed = decide_command_submission(
        {"name": "save", "nonce": "s1"}, **_base_command_kwargs(slot_lifecycle=SlotLifecycle.CLOSED)
    )
    assert d_closed.ack_updates == {
        "reason": "slot_closed",
        "accepted": False,
        "retry_safe": False,
        "delivery": DELIVERY_NOT_SENT,
        "execution_applied": False,
    }
    d_busy = decide_command_submission(
        {"name": "save", "nonce": "s1"}, **_base_command_kwargs(slot_lifecycle=SlotLifecycle.SEALING)
    )
    assert d_busy.ok is False

    d_stream = decide_command_submission(
        {"name": "save", "nonce": "s1"}, **_base_command_kwargs(stream_closed=True)
    )
    assert d_stream.ack_updates == {
        "reason": "stream_closed",
        "accepted": False,
        "retry_safe": False,
        "delivery": DELIVERY_NOT_SENT,
        "execution_applied": False,
        "mutation_may_have_applied": False,
    }

    d_rest = decide_command_submission(
        {"name": "input", "nonce": "i1"}, **_base_command_kwargs(restoration_pending=True)
    )
    assert d_rest.ack_updates == {
        "reason": "load_presentation_pending",
        "accepted": False,
        "retry_safe": True,
        "delivery": DELIVERY_NOT_SENT,
        "execution_applied": False,
    }

    d_applied_load = decide_command_submission(
        {"name": "load", "nonce": "la", "instance_id": "inst-1", "reset_generation": 2},
        **_base_command_kwargs(load_applied_nonces=frozenset({"la"})),
    )
    assert "execution_applied" not in d_applied_load.ack_updates


def test_command_submission_queue_retained_and_trim_boundaries() -> None:
    d_stale_load = decide_command_submission(
        {"name": "load", "nonce": "ls", "instance_id": "other", "reset_generation": 2},
        **_base_command_kwargs(),
    )
    assert d_stale_load.ack_updates["execution_applied"] is False

    d_ret = decide_command_submission(
        {"name": "save", "nonce": "sr"}, **_base_command_kwargs(has_retained_result=True)
    )
    assert d_ret.ack_updates == {
        "reason": "command_retry_identity_unavailable",
        "command_nonce": "sr",
        "retry_safe": False,
        "outcome_unconfirmed": True,
        "mutation_may_have_applied": True,
    }

    d_full = decide_command_submission(
        {"name": "save", "nonce": "sf"},
        **_base_command_kwargs(pending_command_names=("a",), max_pending_commands=1),
    )
    assert d_full.ack_updates == {
        "reason": "queue_full",
        "accepted": False,
        "retry_safe": True,
        "delivery": DELIVERY_NOT_SENT,
        "execution_applied": False,
    }

    recent: OrderedDict[str, dict] = OrderedDict(
        [("a", {"admission": 1, "execution_pending": True}), ("b", {"admission": 2}), ("c", {"admission": 3})]
    )
    evicted, floor = trim_command_admissions(
        recent,
        max_nonces=2,
        max_result_nonces=2,
        pending_nonces=set(),
        delivered_nonces=set(),
        replay_floor=0,
        replay_epoch=3,
    )
    assert evicted == ["a"] and floor == 1


def test_command_observation_branch_precision() -> None:
    def obs(cmd: dict, **kw: object) -> object:
        defaults: dict[str, object] = {
            "nonce_conflict": False,
            "prior": None,
            "receipt": None,
            "rewind_landing": None,
            "restoration": None,
            "load_applied_nonces": frozenset(),
            "pending_command_nonces": frozenset(),
            "instance_id": "i1",
            "reset_generation": 1,
            "replay_floor": 1,
            "replay_epoch": 5,
        }
        defaults.update(kw)
        return decide_command_observation(cmd, **defaults)

    c_conf = obs({"name": "save", "nonce": "n1"}, nonce_conflict=True)
    assert c_conf.ack == {"reason": "nonce_family_mismatch", "command_nonce": "n1", "retry_safe": False}

    load_cmd = {"name": "load", "nonce": "l1", "instance_id": "i1", "reset_generation": 1, "args": {"b": 2, "a": 1}}
    load_sig = command_replay_signature(
        {"name": "load", "nonce": "l1", "instance_id": "i1", "reset_generation": 1, "args": {"a": 1, "b": 2}}
    )
    load_prior = {"signature": load_sig, "start_seq": 11, "execution_pending": True}
    c_load_pend = obs(load_cmd, prior=load_prior)
    assert c_load_pend.ok is True and c_load_pend.ack["pending"] is True
    assert c_load_pend.ack["start_seq"] == 11 and c_load_pend.ack["instance_id"] == "i1"

    c_rest = obs(
        {"name": "load", "nonce": "l2"},
        restoration={"command_nonce": "l2", "ready": False, "applied": False},
    )
    assert c_rest.ok is True and c_rest.ack["pending"] is True
    assert not obs(
        {"name": "load", "nonce": "l2"},
        restoration={"command_nonce": "other", "ready": False, "applied": False},
    ).ok
    assert not obs(
        {"name": "save", "nonce": "s-not-load"},
        load_applied_nonces=frozenset({"s-not-load"}),
    ).ok

    c_not_recv = obs(
        {"name": "save", "nonce": "s0", "instance_id": "i1", "reset_generation": 1, "command_replay_epoch": 3}
    )
    assert c_not_recv.ack == {
        "reason": "command_not_received",
        "command_nonce": "s0",
        "accepted": False,
        "mutation_may_have_applied": False,
        "outcome_unconfirmed": False,
        "confirmed": True,
        "pending": False,
        "retry_safe": True,
        "submission_attempted": False,
    }

    c_save_args = obs({"name": "save", "nonce": "sa", "args": {"slot": "1"}})
    assert c_save_args.ack["reason"] == "save_retry_identity_unavailable"
    assert c_save_args.ack["outcome_unconfirmed"] is True
    assert c_save_args.ack["confirmed"] is False
    assert c_save_args.ack["pending"] is False
    assert c_save_args.ack["submission_attempted"] is False

    c_with_rcpt = obs(
        {"name": "save", "nonce": "sr", "command_replay_epoch": 0},
        receipt={"command": "save", "nonce": "sr", "success": True},
    )
    assert c_with_rcpt.ok is True and c_with_rcpt.attach_receipt_view is True

    save_prior = {"signature": command_replay_signature({"name": "save", "nonce": "sp"})}
    assert obs({"name": "save", "nonce": "sp"}, prior=save_prior, pending_command_nonces=frozenset({"sp"})).ok
    assert obs({"name": "save", "nonce": "sp"}, prior=save_prior).ack["reason"] == "command_result_unavailable"
    assert obs({"name": "save", "nonce": "unknown"}).ack["reason"] == "command_retry_identity_unavailable"


def test_act_currency_and_prior_dedup_edge_precision() -> None:
    for op, expected in ((None, True), ("drag", False)):
        args = {"operation": op} if op else {}
        assert (
            is_act_decision_current(
                {"name": "act", "args": args},
                require_binding=False,
                now_mono=1.0,
                now_wall=1.0,
                current_game_state=None,
                pending_request=None,
                interactions=(),
                current_binding=None,
            )
            is expected
        )
    bad_prep = prepare_act_envelope({"name": "act", "request_fingerprint": "z"}, "n1")
    assert bad_prep.rejection_ack is not None and bad_prep.rejection_ack["pending"] is False

    cmd = {"name": "act", "nonce": "n1", "reset_generation": 2, "args": {"index": 0}}
    prep = prepare_act_envelope(cmd, "n1")
    failed_prior = {"transaction_state": "failed", "payload_signature": prep.payload_signature, "error": ""}
    pre_kw = dict(
        nonce="n1",
        supplied_generation=2,
        slot_lifecycle=SlotLifecycle.OPEN,
        stream_closed=False,
        stream_closed_message="closed",
        instance_id="i1",
        reset_generation=2,
        restoration_pending=False,
        queued_max_age=10.0,
        now_mono=1.0,
        now_wall=1.0,
        current_game_state=None,
        pending_request=None,
        interactions=(),
        current_binding={},
    )
    d_fail = decide_act_admission_preflight(cmd, payload_signature=prep.payload_signature, prior=failed_prior, **pre_kw)
    assert d_fail.ok is False and d_fail.message == "Action was not accepted."
    d_mis = decide_act_admission_preflight(cmd, payload_signature="other", prior=failed_prior, **pre_kw)
    assert d_mis.ok is False and d_mis.ack["pending"] is False


def test_act_preflight_refusal_reasons_and_pending_flags() -> None:
    cmd = {"name": "act", "nonce": "n1", "reset_generation": 2, "args": {"index": 0}}
    prep = prepare_act_envelope(cmd, "n1")
    for kw, expected_reason in (
        ({"stream_closed": True}, "stream_closed"),
        ({"supplied_generation": 1}, "stale_generation"),
        ({"now_mono": 50.0, "now_wall": 50.0, "command_extra": {"decision_expires_at": 10.0}}, "timeline_superseded"),
    ):
        kw_copy = dict(kw)
        extra = kw_copy.pop("command_extra", {})
        base_pre = dict(
            nonce="n1",
            payload_signature=prep.payload_signature,
            supplied_generation=2,
            prior=None,
            slot_lifecycle=SlotLifecycle.OPEN,
            stream_closed=False,
            stream_closed_message="closed",
            instance_id="i1",
            reset_generation=2,
            restoration_pending=False,
            queued_max_age=10.0,
            now_mono=1.0,
            now_wall=1.0,
            current_game_state=None,
            pending_request=None,
            interactions=(),
            current_binding={},
        )
        base_pre.update(kw_copy)
        res = decide_act_admission_preflight({**cmd, **extra}, **base_pre)
        assert res.ok is False and res.ack["pending"] is False and res.ack["reason"] == expected_reason


def test_candidate_inflight_and_admitted_over_boundaries() -> None:
    binding = {"instance_id": "i1", "reset_generation": 2, "epoch": 0, "target_occurrences": {}}
    cmd = {"name": "act", "nonce": "n-new", "reset_generation": 2, "args": {"index": 0, "decision": binding}}
    cand_kw = dict(
        shim_command=cmd,
        nonce="n-new",
        slot_id=1,
        fingerprint=None,
        invocation=None,
        payload_signature="sig",
        supplied_generation=2,
        decision_deadline=50.0,
        slot_lifecycle=SlotLifecycle.OPEN,
        reset_generation=2,
        pending_commands_count=0,
        max_pending_commands=8,
        pending_request=None,
        current_game_state=None,
        interactions=(),
        current_binding=binding,
        initial_request_signature="",
        initial_request_content_signature="",
        initial_screen_signature="",
        initial_screen_choice_content_signature="",
        delivered_source_positions=(),
        shim_instance=None,
        story_lane_position=0,
        next_action_id=5,
        event_counter=1,
        now_wall=100.0,
        now_mono=10.0,
        structural_grace=1.0,
        choice_attributed_grace=1.0,
        attributed_grace=1.0,
    )
    txs_inflight = {
        "old-gen": {"action_nonce": "old-gen", "reset_generation": 1, "transaction_state": "accepted"},
        "live-unconf": {
            "action_nonce": "live-unconf",
            "action_id": 4,
            "reset_generation": 2,
            "transaction_state": "accepted",
            "reason": "shim_result_unconfirmed",
        },
    }
    d_unconf = decide_act_admission_candidate(cmd, act_transactions=txs_inflight, **cand_kw)
    assert d_unconf.ok is False and d_unconf.ack["pending"] is False
    assert d_unconf.ack["reason"] == "action_recovery_required"
    assert d_unconf.ack["recovery_required"] is True and d_unconf.ack["retry_safe"] is False

    txs_released = {
        "old-gen-app": {"action_nonce": "old-gen-app", "reset_generation": 1, "transaction_state": "applied", "gate_released": True},
        "same-gen-app": {"action_nonce": "same-gen-app", "reset_generation": 2, "transaction_state": "applied", "gate_released": True},
        "same-gen-settled": {"action_nonce": "same-gen-settled", "reset_generation": 2, "transaction_state": "settled"},
    }
    d_cand = decide_act_admission_candidate(cmd, act_transactions=txs_released, **cand_kw)
    assert d_cand.admitted_over == ("same-gen-app",)


def test_stale_sweep_and_lease_reserve_delay_boundaries() -> None:
    sweep = decide_stale_expiries(
        {
            "fresh": {"transaction_state": "accepted", "dispatched": True, "dispatched_at": 20.0},
            "stale": {"transaction_state": "accepted", "dispatched": True, "dispatched_at": 5.0},
        },
        [
            {"name": "act", "nonce": "fresh"},
            {"name": "save", "nonce": "c-boundary"},
            {"name": "save", "nonce": "c-expired"},
        ],
        {
            "c-boundary": {"queued_at": 11.0, "queued_behind": True, "dispatched": False},
            "c-expired": {"queued_at": 10.0, "queued_behind": True, "dispatched": False},
        },
        now_mono=30.0,
        lease_ttl=15.0,
        queued_max_age=20.0,
    )
    assert [n for n, _ in sweep.unconfirmed_act_updates] == ["stale"]
    assert len(sweep.retired_command_receipts) == 1
    rcpt = sweep.retired_command_receipts[0]
    assert rcpt["nonce"] == "c-expired"
    assert (rcpt["success"], rcpt["confirmed"], rcpt["pending"], rcpt["execution_pending"], rcpt["command_retired"]) == (
        False,
        True,
        False,
        False,
        True,
    )
    lease_kw = dict(
        accepted_command_record=None,
        reserve_delay=2.0,
        instance_id="i1",
        reset_generation=1,
        back_epoch=0,
        back_dispatch_serial=0,
    )
    l1 = decide_head_command_lease(
        {"name": "act", "nonce": "a1"},
        act_record={"transaction_state": "accepted", "dispatched": False},
        now_mono=10.0,
        last_lease_stamp=0.0,
        **lease_kw,
    )
    assert l1.persist_act_snapshot is True and l1.dispatch_reserved_at == 10.0
    l2 = decide_head_command_lease(
        {"name": "act", "nonce": "a1"},
        act_record={"transaction_state": "accepted", "dispatched": True, "reserved_at": 10.0},
        now_mono=11.5,
        last_lease_stamp=10.0,
        **lease_kw,
    )
    assert l2.served_command is None and l2.dispatch_reserved_at is None
    l3 = decide_head_command_lease(
        {"name": "act", "nonce": "a1"},
        act_record={"transaction_state": "accepted", "dispatched": True, "reserved_at": 10.0},
        now_mono=12.0,
        last_lease_stamp=10.0,
        **lease_kw,
    )
    assert l3.served_command is not None and l3.persist_act_snapshot is False


def test_gamestate_admission_caller_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_fin, _ = decide_finalize_act_dispatch(
        "a1",
        10.0,
        slot_phase=SlotLifecycle.OPEN,
        has_generation_fence=False,
        act_transactions={"a1": {"transaction_state": "accepted", "reset_generation": 1, "reserved_at": 10.0, "dispatched": True}},
        pending_commands=[{"name": "act", "nonce": "a1", "args": {}}],
        reset_generation=1,
        now_mono=11.0,
        now_wall=11.0,
        current_game_state=None,
        pending_request=None,
        interactions=(),
        current_binding={},
    )
    assert bad_fin is False

    gs = GameState()
    try:
        gs.instance_id = "seam-inst"
        gs.reset_generation = 1
        ok_bad_obs, _, _ = gs.submit_command_with_ack({"name": "act", "nonce": "x"}, observe_only=True)
        assert ok_bad_obs is False
        ok_bad_fp, _, ack_fp = gs.submit_command_with_ack(
            {"name": "act", "nonce": "fp1", "reset_generation": 1, "request_fingerprint": "bad", "args": {}}
        )
        assert ok_bad_fp is False and ack_fp["reason"] == "invalid_payload"

        ok_cmd, _, _ = gs.submit_command_with_ack({"name": "save", "nonce": "cmd-epoch-1"})
        assert ok_cmd is True and gs._command_replay_epoch == 1
        ok_probe, _, ack_probe = gs.observe_command_result(
            {"name": "save", "nonce": "missing-1", "instance_id": "seam-inst", "reset_generation": 1, "command_replay_epoch": 1}
        )
        assert ok_probe is False and ack_probe["reason"] == "command_not_received"

        gs._act_transactions["settled-1"] = {"action_id": 1, "transaction_state": "settled", "dispatched": True}
        gs._active_action_nonce = None
        gs._last_settled_action_nonce = "settled-1"
        gs._last_settled_at = -100.0
        gs._post_settle_events = 0
        with gs._lock:
            attr, revoked = gs._record_transaction_event_locked({"type": "narration", "text": "late"})
        assert (attr, revoked) == (None, False)
        assert gs._last_settled_action_nonce is None and gs._last_settled_at is None

        assert gs.finalize_act_dispatch("nonexistent", 1.0) is False
        monkeypatch.setattr(gs, "_persist_transaction", lambda snap: False)
        gs.set_pending_request({"type": "choice_request", "id": "r1", "choices": ["A"]})
        ok_p, _, ack_p = gs.submit_command_with_ack(
            {"name": "act", "nonce": "p-fail", "reset_generation": 1, "args": {"index": 0}}
        )
        assert ok_p is False and ack_p["pending"] is True and ack_p["reason"] == "persistence_error"
    finally:
        gs._durability.close()


def test_event_and_settle_observation_remaining_branch_contracts() -> None:
    undisp = {"action_id": 8, "transaction_state": "accepted", "dispatched": False}
    ev_narr = decide_transaction_event(
        {"type": "narration", "command": "act", "text": "not a receipt"},
        act_transactions={"n8": undisp},
        active_action_nonce="n8",
        last_settled_nonce=None,
        last_settled_at=None,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=1.0,
    )
    assert ev_narr.attributed_nonce == "n8"

    stale_gen_rcpt = decide_transaction_event(
        {"type": "command_result", "command": "act", "nonce": "n9", "success": True, "reset_generation": 1},
        act_transactions={"n9": {"action_id": 9, "transaction_state": "accepted", "dispatched": True, "reset_generation": 1}},
        active_action_nonce="n9",
        last_settled_nonce=None,
        last_settled_at=None,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=2,
        now_mono=1.0,
    )
    assert stale_gen_rcpt.ignored_reason == "act_result_already_recorded"

    ended_only = decide_settle_observation({"transaction_state": "applied", "revision": 1}, ended=True, now_mono=2.0)
    assert ended_only.matched and ended_only.record_updated is True
    assert ended_only.record is not None and "settled_screen" not in ended_only.record

    choice_rec = {
        "transaction_state": "applied",
        "interaction_type": "choice",
        "resolved_as": "choice",
        "choice_render_floor": ("s1", 1, 1),
        "click_render_floor": ("s1", 1, 1),
        "initial_interaction_serial": 1,
        "initial_request_id": "r1",
        "initial_request_content_signature": "rc1",
        "initial_screen_signature": "ss1",
        "revision": 1,
    }
    assert not decide_settle_observation(choice_rec, pending={"id": "r1"}, now_mono=3.0).matched
    assert decide_settle_observation(
        choice_rec, pending={"id": "r2"}, pending_content_signature="", now_mono=3.0
    ).matched

    other_btn = {
        "transaction_state": "applied",
        "interaction_type": "other",
        "resolved_as": "button",
        "wait_after_action": False,
        "story_entry": False,
        "click_executed": True,
        "initial_screen_signature": "ss0",
        "initial_button_content_signature": '[{"label":"a","screen":"s","type":"button"}]',
        "revision": 1,
    }
    assert decide_settle_observation(
        other_btn, screen={"_source_seq": 2}, screen_signature="ss1", now_mono=4.0
    ).matched

    title_and_inter = {
        "_source_id": "s1",
        "_source_lane": "story",
        "timeline_serial": 1,
        "_source_seq": 2,
        "interaction_serial": 2,
        "awaited_screens": ["main_menu"],
        "title_showing": True,
        "interactions": [
            {"source": "button", "screen": "main_menu", "type": "button", "display_label": "Start", "label": "Start", "enabled": True}
        ],
    }
    native_win = decide_settle_observation(
        choice_rec, screen=title_and_inter, screen_signature="ss-new", now_mono=4.0
    )
    assert native_win.record is not None and native_win.record["settled_by"] == "native_choice_screen_successor"


def test_command_submission_and_observation_remaining_edges() -> None:
    bad_load = decide_command_submission({"name": "load"}, **_base_command_kwargs())
    assert bad_load.ok is False
    assert bad_load.ack_updates["retry_safe"] is False and bad_load.ack_updates["accepted"] is False

    save_during_rest = decide_command_submission(
        {"name": "save", "nonce": "s-ok"}, **_base_command_kwargs(restoration_pending=True)
    )
    assert save_during_rest.ok is True

    inv_other = ({"command_nonce": "other", "restore_id": "r1", "superseded_by": "reset"},)
    latest_load = decide_command_submission(
        {"name": "load", "nonce": "l-lat", "instance_id": "inst-1", "reset_generation": 2, "args": {"other": True}},
        **_base_command_kwargs(restoration_invalidations=inv_other),
    )
    assert latest_load.ok is True and latest_load.new_nonce_record is not None
    assert latest_load.new_nonce_record[1]["load_identity"]["load_latest"] is True
    assert "back_identity" not in latest_load.new_nonce_record[1]

    back_ok = decide_command_submission({"name": "back", "nonce": "b-ok"}, **_base_command_kwargs())
    assert back_ok.ok is True and back_ok.new_nonce_record is not None
    assert back_ok.new_nonce_record[1]["back_identity"] == ("inst-1", 2, 3)

    nonceless = decide_command_submission(
        {"name": "save"}, **_base_command_kwargs(generated_nonce="")
    )
    assert nonceless.ok is True

    r2: OrderedDict[str, dict] = OrderedDict([("a", {"admission": 1}), ("b", {"admission": 2})])
    assert trim_command_admissions(
        r2, max_nonces=2, max_result_nonces=1, pending_nonces=set(), delivered_nonces=set(), replay_floor=0, replay_epoch=2
    ) == ([], 0)

    def obs(cmd: dict, **kw: object) -> object:
        base = dict(
            nonce_conflict=False,
            prior=None,
            receipt=None,
            rewind_landing=None,
            restoration=None,
            load_applied_nonces=frozenset(),
            pending_command_nonces=frozenset(),
            instance_id="i1",
            reset_generation=1,
            replay_floor=1,
            replay_epoch=5,
        )
        base.update(kw)
        return decide_command_observation(cmd, **base)

    unk = obs({"name": "save", "nonce": "u1"})
    assert unk.ok is False and unk.ack["mutation_may_have_applied"] is True and unk.ack["retry_safe"] is False

    prior_save = {"signature": command_replay_signature({"name": "save", "nonce": "s1", "args": {"z": 1, "a": "x"}})}
    mis_name = obs({"name": "quit", "nonce": "s1"}, prior=prior_save)
    assert mis_name.ok is False and mis_name.ack["retry_safe"] is False
    mis_rcpt = obs({"name": "save", "nonce": "s2"}, receipt={"command": "quit", "nonce": "s2"})
    assert mis_rcpt.ok is False and mis_rcpt.ack["retry_safe"] is False

    prior_load_no_args = {"signature": '{"name":"load","instance_id":"i1","reset_generation":1}', "execution_pending": True}
    lp = obs({"name": "load", "nonce": "l0"}, prior=prior_load_no_args)
    assert lp.ok is True and lp.ack["command_args"] == {}

    assert obs(
        {"name": "load", "nonce": "lr"},
        restoration={"command_nonce": "lr", "ready": True, "applied": False},
    ).ok is True
    assert obs(
        {"name": "load", "nonce": "lr"},
        restoration={"command_nonce": "lr", "ready": True, "applied": True},
    ).ok is False


def _sample_drag_fixture() -> tuple[tuple[dict, dict], dict, dict]:
    src_row = {
        "id": "src",
        "type": "drag",
        "control_id": "input:src",
        "operations": ["drag_source"],
        "binding_revision": 1,
        "binding_support": "snapshot",
        "enabled": True,
    }
    dst_row = {
        "id": "dst",
        "type": "drag",
        "control_id": "input:dst",
        "operations": ["drop_target"],
        "binding_revision": 1,
        "binding_support": "snapshot",
        "enabled": True,
    }
    binding = {
        "instance_id": "i1",
        "reset_generation": 2,
        "epoch": 0,
        "request_id": None,
        "timeline_serial": 1,
        "shim_instance": "sh1",
        "interaction_owner": "story",
        "target_occurrences": {decision_target_key(src_row): 1, decision_target_key(dst_row): 1},
        "surface": "surf-1",
        "surface_rows": [],
    }
    drag_cmd = {
        "name": "act",
        "nonce": "d1",
        "reset_generation": 2,
        "args": {
            "operation": "drag",
            "id": "src",
            "target_id": "dst",
            "expected_interaction": interaction_fingerprint(src_row),
            "expected_target_interaction": interaction_fingerprint(dst_row),
            "decision": binding,
        },
    }
    return (src_row, dst_row), binding, drag_cmd


def test_is_act_decision_current_ended_choice_and_drag_endpoints() -> None:
    drag_interactions, binding, drag_cmd = _sample_drag_fixture()
    base_kw = dict(
        now_mono=5.0,
        now_wall=5.0,
        current_game_state={"ended_choice_request_id": "r1"},
        pending_request=None,
        interactions=(),
        current_binding=binding,
    )
    idx_cmd = {"name": "act", "args": {"index": 0, "decision": binding}}
    assert not is_act_decision_current(idx_cmd, dispatched=False, **base_kw)
    assert is_act_decision_current(idx_cmd, dispatched=True, **base_kw)
    assert is_act_decision_current({"name": "act", "args": {"index": 0, "id": "b1", "decision": binding}}, **base_kw)
    assert is_act_decision_current(idx_cmd, **{**base_kw, "pending_request": {"id": "r2"}})
    assert is_act_decision_current(idx_cmd, **{**base_kw, "interactions": ({"id": "b1"},)})

    num_cmd = {"name": "act", "args": {"decision_kind": "numbered", "decision": {**binding, "surface": "other"}}}
    assert not is_act_decision_current(
        num_cmd,
        now_mono=5.0,
        now_wall=5.0,
        current_game_state=None,
        pending_request=None,
        interactions=(),
        current_binding=binding,
    )

    assert not is_act_decision_current(
        drag_cmd,
        dispatched=False,
        now_mono=5.0,
        now_wall=5.0,
        current_game_state=None,
        pending_request=None,
        interactions=(),
        current_binding=binding,
    )
    assert is_act_decision_current(
        drag_cmd,
        dispatched=False,
        now_mono=5.0,
        now_wall=5.0,
        current_game_state=None,
        pending_request=None,
        interactions=drag_interactions,
        current_binding=binding,
    )
    assert is_act_decision_current(
        drag_cmd,
        dispatched=True,
        now_mono=5.0,
        now_wall=5.0,
        current_game_state=None,
        pending_request=None,
        interactions=drag_interactions,
        current_binding=binding,
    )


def test_preflight_dedup_and_refusal_remaining_contracts() -> None:
    cmd = {"name": "act", "nonce": "n1", "instance_id": "i1", "reset_generation": 2}
    sig = act_payload_signature(cmd)
    legacy_prior = {"transaction_state": "accepted", "command": cmd}
    base_pre = dict(
        nonce="n1",
        payload_signature=sig,
        supplied_generation=2,
        prior=None,
        slot_lifecycle=SlotLifecycle.OPEN,
        stream_closed=False,
        stream_closed_message="c",
        instance_id="i1",
        reset_generation=2,
        restoration_pending=False,
        queued_max_age=10.0,
        now_mono=1.0,
        now_wall=1.0,
        current_game_state=None,
        pending_request=None,
        interactions=(),
        current_binding={},
    )
    dedup = decide_act_admission_preflight(cmd, **{**base_pre, "prior": legacy_prior})
    assert dedup.ok is True and dedup.ack["deduplicated"] is True

    for c_override, kw_override, reason in (
        (cmd, {"slot_lifecycle": SlotLifecycle.CLOSED}, "slot_closed"),
        ({**cmd, "instance_id": "other"}, {}, "stale_game_instance"),
        ({**cmd, "args": {"decision": {"bad": 1}}}, {}, "invalid_decision"),
        (cmd, {"restoration_pending": True}, "load_not_ready"),
    ):
        r = decide_act_admission_preflight(c_override, **{**base_pre, **kw_override})
        assert r.ok is False and r.ack["pending"] is False and r.ack["reason"] == reason


def test_candidate_refusals_and_retry_after_contracts() -> None:
    cmd = {"name": "act", "nonce": "n1", "instance_id": "i1", "reset_generation": 2}
    sig = act_payload_signature(cmd)
    binding = {"instance_id": "i1", "reset_generation": 2, "epoch": 0, "target_occurrences": {}}
    cand_base = dict(
        shim_command=cmd,
        nonce="n1",
        slot_id=1,
        fingerprint=None,
        invocation=None,
        payload_signature=sig,
        supplied_generation=2,
        decision_deadline=50.0,
        act_transactions={},
        slot_lifecycle=SlotLifecycle.OPEN,
        reset_generation=2,
        pending_commands_count=0,
        max_pending_commands=2,
        pending_request=None,
        current_game_state=None,
        interactions=(),
        current_binding=binding,
        initial_request_signature="",
        initial_request_content_signature="",
        initial_screen_signature="",
        initial_screen_choice_content_signature="",
        delivered_source_positions=(("sh-fb", 0),),
        shim_instance=None,
        story_lane_position=0,
        next_action_id=1,
        event_counter=1,
        now_wall=10.0,
        now_mono=10.0,
        structural_grace=2.0,
        choice_attributed_grace=2.0,
        attributed_grace=2.0,
    )
    c_ok = decide_act_admission_candidate(cmd, **cand_base)
    assert c_ok.outcome == "candidate" and c_ok.record is not None
    assert "_source_id" not in c_ok.record
    assert (c_ok.shim_command or {})["args"]["decision"] == binding

    for kw_c, reason_c in (
        ({"slot_lifecycle": SlotLifecycle.CLOSED}, "slot_closed"),
        ({"supplied_generation": 1}, "stale_generation"),
        ({"decision_deadline": 5.0}, "timeline_superseded"),
        ({"pending_commands_count": 2}, "queue_full"),
        (
            {
                "act_transactions": {
                    "ap": {
                        "action_nonce": "ap",
                        "reset_generation": 2,
                        "transaction_state": "applied",
                        "settle_observed": True,
                        "settle_observed_at": 9.5,
                    }
                }
            },
            "action_in_flight",
        ),
    ):
        rc = decide_act_admission_candidate(cmd, **{**cand_base, **kw_c})
        assert rc.ok is False and rc.ack["pending"] is False and rc.ack["reason"] == reason_c
        if reason_c == "action_in_flight":
            assert rc.ack["admission_retry_after"] == 1.5


def test_drag_candidate_and_closed_commit_contracts() -> None:
    drag_inter, binding, drag_cmd = _sample_drag_fixture()
    cand_kw = dict(
        shim_command=drag_cmd,
        nonce="d1",
        slot_id=1,
        fingerprint=None,
        invocation=None,
        payload_signature="s",
        supplied_generation=2,
        decision_deadline=50.0,
        act_transactions={},
        slot_lifecycle=SlotLifecycle.OPEN,
        reset_generation=2,
        pending_commands_count=1,
        max_pending_commands=2,
        pending_request=None,
        current_game_state=None,
        current_binding=binding,
        initial_request_signature="",
        initial_request_content_signature="",
        initial_screen_signature="",
        initial_screen_choice_content_signature="",
        delivered_source_positions=(("sh-fb", 3),),
        shim_instance=None,
        story_lane_position=0,
        next_action_id=1,
        event_counter=1,
        now_wall=10.0,
        now_mono=10.0,
        structural_grace=1.0,
        choice_attributed_grace=1.0,
        attributed_grace=1.0,
    )
    d_ok = decide_act_admission_candidate(drag_cmd, interactions=drag_inter, **cand_kw)
    assert d_ok.record is not None and d_ok.record["execution_pending"] is True and d_ok.record["retry_safe"] is False
    assert (d_ok.record["_source_id"], d_ok.record["_source_seq"]) == ("sh-fb", 3)
    d_bad_drag = decide_act_admission_candidate(drag_cmd, interactions=(), **cand_kw)
    assert d_bad_drag.ok is False and d_bad_drag.ack["pending"] is False

    c_closed = decide_act_admission_commit(
        d_ok.record,
        shim_command=drag_cmd,
        nonce="d1",
        admitted_over=("missing-prior",),
        decision_deadline=50.0,
        act_transactions={},
        slot_lifecycle=SlotLifecycle.CLOSED,
        current_request_id=None,
        current_request_signature="",
        current_screen_signature="",
        exit_error=None,
        now_mono=11.0,
        now_wall=11.0,
        current_game_state=None,
        pending_request=None,
        interactions=drag_inter,
        current_binding=binding,
        structural_grace=1.0,
        choice_attributed_grace=1.0,
        attributed_grace=1.0,
    )
    assert c_closed.ok is False and c_closed.ack["pending"] is False


def test_stale_expiries_and_head_command_lease_remaining_contracts() -> None:
    binding = {"instance_id": "i1", "reset_generation": 2, "epoch": 0, "target_occurrences": {}}
    sweep = decide_stale_expiries(
        {
            "applied": {"transaction_state": "applied"},
            "not-due": {"transaction_state": "accepted", "dispatched": False, "decision_deadline": 31.0},
            "due-now": {"transaction_state": "accepted", "dispatched": False, "decision_deadline": 30.0},
            "already-u": {"transaction_state": "accepted", "dispatched": True, "dispatched_at": 5.0, "reason": "shim_result_unconfirmed"},
            "exact-ttl": {"transaction_state": "accepted", "dispatched": True, "dispatched_at": 15.0},
        },
        [{"name": "save", "nonce": "head"}, {"name": "save", "nonce": "tail"}],
        {
            "head": {"queued_at": 1.0, "queued_behind": False, "dispatched": False},
            "tail": {"queued_at": 1.0, "queued_behind": True, "dispatched": False},
        },
        now_mono=30.0,
        lease_ttl=15.0,
        queued_max_age=20.0,
    )
    assert [n for n, _ in sweep.unconfirmed_act_updates] == ["exact-ttl"]
    assert sweep.overdue_act_retirements[0][1]["outcome_unconfirmed"] is False
    rcpt = sweep.retired_command_receipts[0]
    assert (rcpt["execution_applied"], rcpt["outcome_unconfirmed"], rcpt["mutation_may_have_applied"], rcpt["retry_safe"]) == (
        False,
        False,
        False,
        True,
    )

    pops, rets = decide_stale_head_acts(
        [{"name": "act", "nonce": "settled-h"}, {"name": "act", "nonce": "unbound-h", "args": {}}],
        {
            "settled-h": {"transaction_state": "settled", "reset_generation": 2},
            "unbound-h": {"transaction_state": "accepted", "reset_generation": 2, "dispatched": False},
        },
        reset_generation=2,
        now_mono=10.0,
        now_wall=10.0,
        current_game_state=None,
        pending_request=None,
        interactions=(),
        current_binding=binding,
    )
    assert pops == 2 and [n for n, _ in rets] == ["unbound-h"]

    lease_kw = dict(reserve_delay=2.0, instance_id="i1", reset_generation=1, back_epoch=0, back_dispatch_serial=0)
    untracked = decide_head_command_lease(
        {"name": "act", "nonce": "missing"}, act_record=None, accepted_command_record=None, now_mono=10.0, last_lease_stamp=10.0, **lease_kw
    )
    assert untracked.pop_untracked is True and untracked.served_command is None
    cmd_held = decide_head_command_lease(
        {"name": "save", "nonce": "s1"}, act_record=None, accepted_command_record={"dispatched": True, "reserved_at": 10.0}, now_mono=11.0, last_lease_stamp=10.0, **lease_kw
    )
    assert cmd_held.served_command is None
    cmd_re = decide_head_command_lease(
        {"name": "save", "nonce": "s1"}, act_record=None, accepted_command_record={"dispatched": True, "reserved_at": 10.0}, now_mono=12.0, last_lease_stamp=10.0, **lease_kw
    )
    assert cmd_re.served_command is not None


def test_final_receipt_mode_sort_order_drag_target_and_commit_hold_guards() -> None:
    live_rcpt = decide_transaction_event(
        {"type": "command_result", "command": "act", "nonce": "nl", "success": True, "reset_generation": 1},
        act_transactions={"nl": {"action_id": 10, "transaction_state": "accepted", "dispatched": True, "reset_generation": 1}},
        active_action_nonce="nl",
        last_settled_nonce=None,
        last_settled_at=None,
        post_settle_events=0,
        post_settle_max_events=25,
        post_settle_grace=5.0,
        current_generation=1,
        now_mono=1.0,
    )
    assert live_rcpt.attributed_nonce == "nl"

    assert decide_command_submission({"name": "save", "nonce": "s"}, **_base_command_kwargs(stream_closed=True)).ok is False
    assert decide_command_submission({"name": "save", "nonce": "s"}, **_base_command_kwargs(has_retained_result=True)).ok is False

    sig_a = act_payload_signature({"name": "act", "b": 1, "a": 2})
    sig_b = act_payload_signature({"a": 2, "b": 1, "name": "act"})
    assert sig_a == sig_b

    obs_kw = dict(
        receipt=None,
        rewind_landing=None,
        restoration=None,
        load_applied_nonces=frozenset(),
        pending_command_nonces=frozenset(),
        instance_id="i1",
        reset_generation=1,
        replay_floor=1,
        replay_epoch=5,
    )
    assert decide_command_observation({"name": "save", "nonce": "n1"}, nonce_conflict=True, prior=None, **obs_kw).ok is False
    prior_ab = {"signature": '{"name":"save","args":{"b":1,"a":2}}'}
    assert decide_command_observation(
        {"name": "save", "nonce": "n1", "args": {"a": 2, "b": 1}}, nonce_conflict=False, prior=prior_ab, **obs_kw
    ).ack["reason"] == "command_result_unavailable"
    assert decide_command_observation(
        {"name": "save", "nonce": "n1", "args": {"a": 99}}, nonce_conflict=False, prior=prior_ab, **obs_kw
    ).ack["reason"] == "command_retry_payload_mismatch"

    drag_inter, binding, drag_cmd = _sample_drag_fixture()
    assert is_act_decision_current(
        drag_cmd, dispatched=True, now_mono=5.0, now_wall=5.0, current_game_state=None, pending_request=None, interactions=(), current_binding=binding
    )
    bad_target_occ = {**binding, "target_occurrences": {decision_target_key(drag_inter[0]): 1, decision_target_key(drag_inter[1]): 9}}
    assert not is_act_decision_current(
        drag_cmd, dispatched=False, now_mono=5.0, now_wall=5.0, current_game_state=None, pending_request=None, interactions=drag_inter, current_binding=bad_target_occ
    )
    target_cmd = {
        "name": "act",
        "args": {
            "decision_kind": "target",
            "expected_interaction": interaction_fingerprint(drag_inter[0]),
            "decision": {**binding, "surface": "other"},
        },
    }
    assert is_act_decision_current(
        target_cmd, now_mono=5.0, now_wall=5.0, current_game_state=None, pending_request=None, interactions=drag_inter, current_binding=binding
    )

    reheld = decide_act_admission_commit(
        {"action_nonce": "c1", "initial_request_id": None, "initial_request_signature": "", "initial_screen_signature": ""},
        shim_command={"name": "act", "args": {"decision": binding}},
        nonce="c1",
        admitted_over=("p-hold",),
        decision_deadline=50.0,
        act_transactions={"p-hold": {"transaction_state": "accepted", "reset_generation": 2}},
        slot_lifecycle=SlotLifecycle.OPEN,
        current_request_id=None,
        current_request_signature="",
        current_screen_signature="",
        exit_error=None,
        now_mono=11.0,
        now_wall=11.0,
        current_game_state=None,
        pending_request=None,
        interactions=(),
        current_binding=binding,
        structural_grace=1.0,
        choice_attributed_grace=1.0,
        attributed_grace=1.0,
    )
    assert reheld.outcome == "retired_before_dispatch"

    lease_kw = dict(accepted_command_record=None, reserve_delay=2.0, instance_id="i1", reset_generation=1, back_epoch=0, back_dispatch_serial=0)
    la1 = decide_head_command_lease(
        {"name": "act", "nonce": "a1"}, act_record={"transaction_state": "accepted", "dispatched": False}, now_mono=10.0, last_lease_stamp=10.0, **lease_kw
    )
    assert la1.next_last_lease_stamp > 10.0 and la1.updated_act_record is not None
    assert la1.updated_act_record["_dispatch_previously_possible"] is False
    la2 = decide_head_command_lease(
        {"name": "act", "nonce": "a1"}, act_record={"transaction_state": "accepted", "dispatched": True, "reserved_at": 5.0}, now_mono=10.0, last_lease_stamp=10.0, **lease_kw
    )
    assert la2.updated_act_record is not None and la2.updated_act_record["_dispatch_previously_possible"] is True


def test_sa41_generated_command_nonce_deduplicates_before_enqueue_while_preserving_refusals() -> None:
    from unittest.mock import patch
    from vnflight.bridge import GameState

    gs = GameState()
    try:
        fixed_nonce = "2" * 32
        ok1, _, _ = gs.submit_command_with_ack({"name": "advance", "nonce": fixed_nonce})
        assert ok1 and sum(c.get("nonce") == fixed_nonce for c in gs.pending_commands) == 1
        with patch("secrets.token_hex", return_value=fixed_nonce):
            ok2, _, _ = gs.submit_command_with_ack({"name": "advance"})
        assert ok2 and len(gs.pending_commands) == 1
        assert sum(c.get("nonce") == fixed_nonce for c in gs.pending_commands) == 1

        with patch("secrets.token_hex", return_value=fixed_nonce):
            ok_conflict, msg_conflict, ack_conflict = gs.submit_command_with_ack({"name": "resync"})
        assert not ok_conflict and ack_conflict.get("reason") == "command_retry_payload_mismatch"
        assert "different command" in msg_conflict.lower()

        for bad_nonce in ("", "   ", None, 7):
            ok_bad, msg_bad, ack_bad = gs.submit_command_with_ack({"name": "advance", "nonce": bad_nonce})
            assert not ok_bad and (ack_bad.get("reason") == "invalid_command_nonce" or "nonce" in msg_bad.lower())

        ok_back, msg_back, _ = gs.submit_command_with_ack({"name": "back"})
        assert not ok_back and "nonce" in msg_back.lower()
        ok_load, msg_load, ack_load = gs.submit_command_with_ack({"name": "load"})
        assert not ok_load and (ack_load.get("reason") == "missing_nonce" or "nonce" in msg_load.lower())
    finally:
        gs._durability.close()


def test_sa_generated_nonce_result_retention_unavailable_and_untracked_back_drop() -> None:
    import typing
    from unittest.mock import patch
    from vnflight.bridge import GameState
    from vnflight.slot_admission import build_decision_binding

    assert "retired" in typing.get_type_hints(GameState._apply_retired_queued_commands_locked)
    bnd = build_decision_binding(
        current_game_state=None,
        pending_request=None,
        instance_id="i1",
        reset_generation=1,
        back_epoch=0,
        shim_timeline_serial=None,
        shim_instance=None,
        shim_interaction_owner=None,
        target_occurrences={},
        actionable_item_fields=frozenset(),
        request_target_fields=frozenset(),
    )
    assert bnd["reset_generation"] == 1

    gs = GameState()
    try:
        n_ret = "3" * 32
        assert gs.submit_command_with_ack({"name": "advance", "nonce": n_ret})[0]
        assert gs.consume_command() is not None
        gs.push_event({"type": "command_result", "command": "advance", "nonce": n_ret, "success": True})
        with patch("secrets.token_hex", return_value=n_ret):
            ok_r, _, ack_r = gs.submit_command_with_ack({"name": "advance"})
        assert ok_r and ack_r["command_result"]["nonce"] == n_ret

        n_lost = "4" * 32
        assert gs.submit_command_with_ack({"name": "advance", "nonce": n_lost})[0]
        gs.consume_command()
        gs.pending_commands.clear()
        with patch("secrets.token_hex", return_value=n_lost):
            ok_u, _, ack_u = gs.submit_command_with_ack({"name": "advance"})
        assert not ok_u and ack_u["reason"] == "command_result_unavailable" and ack_u["command_nonce"] == n_lost
        assert (
            ack_u["outcome_unconfirmed"] is True
            and ack_u["mutation_may_have_applied"] is True
            and ack_u["confirmed"] is False
            and ack_u["pending"] is False
            and ack_u["retry_safe"] is False
        )

        with patch("secrets.token_hex", side_effect=AssertionError("must not read entropy")):
            ok_bad_nm, msg_bad_nm = gs.submit_command({"name": 123})
        assert not ok_bad_nm and "name" in msg_bad_nm.lower()

        gs.pending_commands.append({"name": "back", "nonce": "orphan-back"})
        assert gs.consume_command() is None and gs.pending_commands == []
    finally:
        gs._durability.close()
        gs._close_log()

def test_sa42_act_nonce_payload_mismatch_and_request_retry_idempotence() -> None:
    import copy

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
            assert not ok and "different action" in err and ack["reason"] == "act_retry_payload_mismatch"
            assert gs._act_transactions["same"] == orig and len(gs.pending_commands) == 1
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
    import time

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
