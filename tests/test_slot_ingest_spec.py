"""Canonical specification for BridgeSlot event ingest, overlay delta, restoration, input, and state projections."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any

from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from in_memory_bridge_transport import InMemoryBridgeTransport, SimulatedTransportClock
from vnflight import bridge as bridge_mod, reservations as res_mod, shim_schema as ss_mod, slot_transactions
from vnflight.admission_outcome import SlotLifecycle
from vnflight.bridge import GameState
from vnflight.decision import interaction_fingerprint
from vnflight.reservations import ReservationError
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
import vnflight.slot_ingest as si


def _slot(**overrides: Any) -> Any:
    """Lightweight in-memory GameState double with zero background threads or disk handles."""
    transport = SimpleNamespace(
        instance=overrides.pop("shim_instance", "sh-1"),
        report=overrides.pop("transport", {"state": "healthy"}),
        check=overrides.pop("shim_check", lambda route, payload: None),
        positions={"story": 0},
    )
    durability = SimpleNamespace(
        status=overrides.pop("durability_status", lambda: {"pending": False, "error": None, "age": 0.0}),
    )
    slot = SimpleNamespace(
        instance_id="i1",
        reset_generation=1,
        _slot_phase=SlotLifecycle.OPEN,
        status="running",
        event_counter=5,
        transcript_floor=1,
        transcript=[],
        pending_request=None,
        pending_action=None,
        pending_commands=[],
        requests_by_id={},
        _input_results=OrderedDict(),
        _recent_command_nonces=OrderedDict(),
        _delivered_command_result_nonces=OrderedDict(),
        _act_transactions=OrderedDict(),
        _offloaded_transaction_nonces=OrderedDict(),
        _delivered_source_events=OrderedDict(),
        _source_high_water=OrderedDict(),
        _seen_restorations=OrderedDict(),
        _restoration_invalidations=OrderedDict(),
        _load_applied_receipts=OrderedDict(),
        _client_reset_receipts=OrderedDict(),
        _active_action_nonce=None,
        _back_epoch=0,
        _back_dispatch_serial=0,
        _shim_transport=transport,
        transport=transport.report,
        _shim_timeline_serial=3,
        _shim_interaction_owner=None,
        restoration=None,
        infer_endings=False,
        current_context=None,
        current_screen=None,
        current_game_state=None,
        current_inventory=[],
        inventory_version=0,
        _snapshot_texts=None,
        _title_hold=False,
        _progress_capture_suspended=False,
        _progress_positions={},
        _live_progress=None,
        _live_progress_current=False,
        _generation_fence=None,
        _journal_attempt={"ok": True, "at": None, "failure_since": None, "_failure_started": None},
        _transaction_event_backlog=[],
        _transaction_snapshot_backlog=OrderedDict(),
        _durability=durability,
        _MAX_COMMAND_RESULT_NONCES=64,
        _passive_overlay_signature=None,
        _passive_overlay_rows=(),
        _passive_overlay_rows_by_screen={},
        _passive_overlay_generations={},
        _passive_overlay_row_seqs=(),
        _passive_overlay_row_seqs_by_screen={},
        _passive_overlay_resume_pending=False,
        _passive_overlay_resume_first_snapshot=False,
        _passive_overlay_resume_rows=(),
        _passive_overlay_resume_rows_by_screen={},
        _passive_overlay_resume_generations={},
        _passive_overlay_resume_row_seqs=(),
        _passive_overlay_resume_row_seqs_by_screen={},
    )
    for key, val in overrides.items():
        setattr(slot, key, val)
    return slot


def _valid_load_ready(
    restore_id: str = "rest-1",
    command_nonce: str | None = "ln-1",
    pending_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "type": "load_ready",
        "restore_id": restore_id,
        "command_nonce": command_nonce,
        "screen_content": {"type": "screen_content", "screens": ["say"]},
        "game_state": {"type": "game_state", "interactions": [], "stats": {}},
        "pending_request": pending_request,
    }


def test_si01_sample_ordering_timer_key_menu_stripping_and_gameplay_evidence() -> None:
    assert si.older_sample(None, {"_source_id": "s1", "_source_seq": 2}) is False
    assert si.older_sample({"_source_id": "s1", "_source_seq": 1}, None) is False
    assert si.older_sample({"_source_id": "s1", "_source_seq": 1}, {"_source_id": "s1", "_source_seq": 2}) is True
    assert si.older_sample({"_source_id": "s1", "_source_seq": 2}, {"_source_id": "s1", "_source_seq": 2}) is False
    assert si.older_sample({"_source_id": "s1", "_source_seq": True}, {"_source_id": "s1", "_source_seq": 2}) is False
    assert si.older_sample({"_source_id": "s1", "_source_seq": 1}, {"_source_id": "s2", "_source_seq": 2}) is False
    assert si.older_sample({"_source_id": "s1", "_source_seq": 1}, {"_source_id": "s1", "_source_seq": True}) is False

    assert si.early_timer_key(None) is None
    assert si.early_timer_key({"interaction_owner": "", "timeline_serial": 1}) is None
    assert si.early_timer_key({"interaction_owner": "ow", "timeline_serial": None}) is None
    t_row = {"screen": "_timed_choice", "id": "tm-1", "label": "Wait"}
    assert si.early_timer_key({"interaction_owner": "ow", "timeline_serial": 0, "interactions": [t_row]}) is not None
    assert si.early_timer_key(
        {"interaction_owner": "ow", "timeline_serial": 0, "interactions": [t_row, dict(t_row, id="tm-2")]}
    ) is None

    stripped = si.without_menu_controls(
        {
            "choices": ["A"],
            "full_items": [{"caption": "A"}],
            "choice_request_id": "c1",
            "timed_choice": {"seconds": 3},
            "interactions": [
                {"source": "choice", "id": "ch1"},
                {"source": "button", "screen": "_timed_choice", "id": "tb1"},
                {"source": "button", "screen": "hud", "id": "hb1"},
            ],
            "screen_buttons": [{"screen": "_timed_choice", "id": "tb1"}, {"screen": "hud", "id": "hb1"}],
        },
        "c1",
    )
    assert stripped['choices'] == []
    assert stripped['full_items'] == []
    assert stripped['choice_request_id'] is None
    assert stripped['ended_choice_request_id'] == 'c1'
    assert 'timed_choice' not in stripped
    assert [r['id'] for r in stripped['interactions']] == ['hb1']
    assert [r['id'] for r in stripped['screen_buttons']] == ['hb1']
    assert "screen_buttons" not in si.without_menu_controls({"choice_request_id": "c1"}, "c1")


def test_si02_menu_screen_endings_gameplay_evidence_and_predecessor_frames() -> None:
    assert si.at_menu_screen({"context": "main_menu"}, None) is True
    assert si.at_menu_screen({"context": "in_game"}, {"main_menu": True}) is True
    assert si.at_menu_screen({"context": "in_game"}, {"main_menu": 1}) is False
    assert si.at_menu_screen(None, None) is False

    assert si.infer_endings_allowed(True, {"adapter_declared": True}) is True
    assert si.infer_endings_allowed(False, {"adapter_declared": False}) is False
    assert si.infer_endings_allowed(None, {"adapter_declared": True}) is False
    assert si.infer_endings_allowed(None, {"adapter_declared": False}) is True

    for valid_type in ("narration", "dialogue", "say", "nvl"):
        assert si.story_is_gameplay_evidence({"type": valid_type}, None) is True
    assert si.story_is_gameplay_evidence({"type": "screen_text"}, None) is False
    for flag in (
        {"startup": True}, {"replay": True}, {"late_delivery": "connection"},
        {"restored_snapshot": True}, {"source": "adapter"}, {"source": "vnflight"},
        {"main_menu_context": True},
    ):
        assert si.story_is_gameplay_evidence({"type": "dialogue", **flag}, None) is False
    assert si.story_is_gameplay_evidence(
        {"type": "dialogue", "main_menu_context": False},
        {"context": "main_menu", "title_context": "nested"},
    ) is True
    assert si.story_is_gameplay_evidence(
        {"type": "dialogue"}, {"context": "main_menu", "title_context": "nested"},
    ) is False
    assert si.story_is_gameplay_evidence(
        {"type": "dialogue"}, {"context": "main_menu", "title_context": "top"},
    ) is True

    assert si.request_is_gameplay_evidence({"type": "choice_request"}) is True
    for rflag in ({"startup": True}, {"replay": True}, {"main_menu_context": True}):
        assert si.request_is_gameplay_evidence(rflag) is False

    reqs = {
        "alias-w": {
            "request": {"id": "alias-w", "type": "choice_request", "logical_request_id": "c-old"},
            "resolution": {"type": "choice_resolved"},
        }
    }
    assert si.choice_resolution_for_logical_id("", reqs) is None
    assert si.choice_resolution_for_logical_id("c-old", reqs) == {"type": "choice_resolved"}
    assert si.is_predecessor_frame(
        {"choice_request_id": "c-old"}, pending_request={"id": "c-new"},
        current_game_state={"choice_request_id": "c-new"}, requests_by_id=reqs,
    ) is True
    assert si.is_predecessor_frame(
        {"choice_request_id": "c-old", "_source_id": "s1", "_source_seq": 3},
        pending_request={"id": "c-new", "_source_id": "s1", "_source_seq": 4},
        current_game_state={"_source_id": "s1", "_source_seq": 2}, requests_by_id={},
    ) is True
    assert si.is_predecessor_frame(
        {"choice_request_id": "c-new", "_source_id": "s1", "_source_seq": 3},
        pending_request={"id": "c-new", "_source_id": "s1", "_source_seq": 4},
        current_game_state={"_source_id": "s1", "_source_seq": 2}, requests_by_id={},
    ) is False


def test_si03_passive_overlay_contributor_and_legacy_delta_transitions() -> None:
    s = _slot()
    e1: dict[str, Any] = {"_seq": 10, "overlay_texts": ["  line 1 ", ""], "overlay_active": False}
    si.prepare_screen_content(s, e1)
    assert e1['passive_overlay_snapshot'] is True
    assert e1['passive_overlay_delta'] == ['line 1']
    assert e1['passive_overlay_row_seqs'] == [10]
    assert s._passive_overlay_rows == ('line 1',)

    e_rep: dict[str, Any] = {"_seq": 10, "overlay_texts": ["  line 1 ", ""], "overlay_active": False}
    si.prepare_screen_content(s, e_rep)
    assert 'passive_overlay_snapshot' not in e_rep
    assert e_rep['passive_overlay_delta'] == []
    assert e_rep['passive_overlay_row_seqs'] == [10]

    e2: dict[str, Any] = {
        "_seq": 11, "overlay_screens": ["log"], "overlay_texts": ["line 1", "line 2"],
        "overlay_texts_by_screen": {"log": ["line 1", "line 2"]}, "overlay_generations": {"log": "g1"},
    }
    si.prepare_screen_content(s, e2)
    assert e2['passive_overlay_delta'] == ['line 2']
    assert e2['passive_overlay_row_seqs_by_screen'] == {'log': [11, 11]}
    assert s._passive_overlay_generations == {'log': 'g1'}

    e_short: dict[str, Any] = {
        "_seq": 12, "overlay_screens": ["log"], "overlay_texts": ["line 1"],
        "overlay_texts_by_screen": {"log": ["line 1"]}, "overlay_generations": {"log": "g1"},
    }
    si.prepare_screen_content(s, e_short)
    assert e_short['passive_overlay_delta'] == []
    assert s._passive_overlay_rows_by_screen['log'] == ('line 1', 'line 2')

    e_ret_empty: dict[str, Any] = {
        "_seq": 13, "overlay_screens": ["log"], "overlay_retained_screens": ["log"],
        "overlay_texts": [], "overlay_texts_by_screen": {"log": []}, "overlay_generations": {"log": "g1"},
    }
    si.prepare_screen_content(s, e_ret_empty)
    assert e_ret_empty['passive_overlay_delta'] == []
    assert s._passive_overlay_rows_by_screen['log'] == ('line 1', 'line 2')

    e_reg_only: dict[str, Any] = {"_seq": 14, "overlay_retained_screens": ["log"], "overlay_texts": []}
    si.prepare_screen_content(s, e_reg_only)
    assert e_reg_only['passive_overlay_row_seqs_by_screen'] == {}
    assert e_reg_only['passive_overlay_row_seqs'] == []
    assert s._passive_overlay_rows_by_screen == {'log': ('line 1', 'line 2')}


def test_si04_passive_overlay_resume_priming_and_blocking_modal_retention() -> None:
    def mk_resumed() -> Any:
        return _slot(
            _passive_overlay_resume_pending=True,
            _passive_overlay_resume_first_snapshot=True,
            _passive_overlay_resume_rows=("old 1", "old 2"),
            _passive_overlay_resume_rows_by_screen={"log": ("old 1", "old 2"), "hud": ("h1",)},
            _passive_overlay_resume_generations={"log": "g1", "hud": "gh"},
            _passive_overlay_resume_row_seqs=(1, 2),
            _passive_overlay_resume_row_seqs_by_screen={"log": (1, 2), "hud": (3,)},
        )

    s1 = mk_resumed()
    e1: dict[str, Any] = {
        "_seq": 20, "overlay_screens": ["log"], "overlay_retained_screens": ["hud"],
        "overlay_texts": ["old 1"], "overlay_texts_by_screen": {"log": ["old 1"]},
        "overlay_generations": {"log": "g1"},
    }
    si.prepare_screen_content(s1, e1)
    assert e1['passive_overlay_resumed_baseline'] is True
    assert e1['passive_overlay_delta'] == []
    assert s1._passive_overlay_rows_by_screen['log'] == ('old 1',)
    assert s1._passive_overlay_row_seqs_by_screen['log'] == (1,)
    assert s1._passive_overlay_resume_pending is True
    assert s1._passive_overlay_resume_first_snapshot is False
    assert set(s1._passive_overlay_resume_rows_by_screen) == {'hud'}

    s_gen = mk_resumed()
    e_gen: dict[str, Any] = {
        "_seq": 21, "overlay_screens": ["log"], "overlay_texts": ["fresh"],
        "overlay_texts_by_screen": {"log": ["fresh"]}, "overlay_generations": {"log": "g2"},
    }
    si.prepare_screen_content(s_gen, e_gen)
    assert (
        e_gen["passive_overlay_delta"] == []
        and s_gen._passive_overlay_row_seqs_by_screen["log"] == (21,)
        and s_gen._passive_overlay_resume_pending is False
    )

    si.prepare_screen_content(
        s1,
        {
            "_seq": 22, "overlay_active": True, "overlay_screens": ["log", "confirm"],
            "active_overlays": ["confirm"], "overlay_retained_screens": ["hud"],
        },
    )
    assert (
        s1._passive_overlay_rows_by_screen == {"log": ("old 1",)}
        and s1._passive_overlay_resume_pending is True
        and set(s1._passive_overlay_resume_rows_by_screen) == {"hud"}
    )

    s_leg = _slot(
        _passive_overlay_resume_pending=True, _passive_overlay_resume_first_snapshot=True,
        _passive_overlay_resume_rows=("a", "b"), _passive_overlay_resume_row_seqs=(4, 5),
    )
    e_leg: dict[str, Any] = {"_seq": 30, "overlay_texts": ["a"]}
    si.prepare_screen_content(s_leg, e_leg)
    assert e_leg["passive_overlay_resumed_baseline"] is True and e_leg["passive_overlay_row_seqs"] == [4]


def test_si05_restoration_and_ingest_event_validation_contracts() -> None:
    assert si.validate_ingest_event({"type": "narration", "text": "Hello"}) is False
    assert si.validate_ingest_event({"type": "game_resumed", "reason": "load", "restore_id": "r1"}) is True

    with pytest.raises(ValueError, match="Invalid restoration restore_id"):
        si.validate_restoration_event({"type": "game_resumed", "restore_id": ""})
    with pytest.raises(ValueError, match="Invalid restoration command_nonce"):
        si.validate_restoration_event({"type": "game_resumed", "restore_id": "r1", "command_nonce": ""})
    with pytest.raises(ValueError, match="Invalid restoration restore_id"):
        si.validate_restoration_event({"type": "game_resumed", "restore_id": "x" * 257})

    base = _valid_load_ready()
    si.validate_restoration_event(base)
    for bad_patch, msg in (
        ({"screen_content": None}, "requires screen_content"),
        ({"screen_content": {"type": "wrong"}}, "snapshot type"),
        ({"game_state": {"type": "game_state", "buttons": "bad"}}, "snapshot buttons"),
        ({"game_state": {"type": "game_state", "buttons": ["bad"]}}, "control"),
        ({"game_state": {"type": "game_state", "stats": []}}, "snapshot stats"),
        ({"game_state": {"type": "game_state", "overlay_texts_by_screen": {"a": "bad"}}}, "overlay rows"),
        ({"pending_request": "bad"}, "pending_request"),
        ({"pending_request": {"type": "choice_request", "id": ""}}, "pending_request"),
        ({"pending_request": {"type": "choice_request", "id": "c1", "choices": "bad"}}, "choices"),
    ):
        with pytest.raises(ValueError, match=msg):
            si.validate_restoration_event({**base, **bad_patch})

    no_pr = dict(base)
    no_pr.pop("pending_request")
    with pytest.raises(ValueError, match="requires pending_request"):
        si.validate_restoration_event(no_pr)

    with pytest.raises(ValueError, match="rendered presentation"):
        si.validate_ingest_event({"type": "command_result", "command": "back", "nonce": "b1", "success": True})
    with pytest.raises(ValueError, match="rendered context"):
        si.validate_ingest_event({
            "type": "command_result", "command": "back", "nonce": "b1", "success": True,
            "presentation_ready": True, "context": {"context": "invalid"},
        })
    assert si.validate_ingest_event({
        "type": "command_result", "command": "back", "nonce": "b1", "success": True,
        "presentation_ready": True, "context": {"context": "in_game"},
        "screen_content": {"type": "screen_content"}, "game_state": {"type": "game_state"},
        "pending_request": {"type": "input_request", "id": "i1"},
    }) is False


def test_si06_back_receipt_matching_command_views_and_retained_results() -> None:
    nonces = OrderedDict([
        ("b1", {"dispatched": True, "back_identity": ("inst-1", 2, 5), "back_serial": 9}),
        ("b-canc", {"cancelled_result": {"nonce": "b-canc", "success": False}}),
    ])
    s = _slot(
        _recent_command_nonces=nonces, instance_id="inst-1", reset_generation=2,
        _back_epoch=5, _back_dispatch_serial=9,
    )
    ev_ok = {
        "type": "command_result", "command": "back", "nonce": "b1", "success": True,
        "instance_id": "inst-1", "reset_generation": 2, "screen_content": {"screens": ["say"]},
        "game_state": {"stats": {}}, "context": {"context": "in_game"}, "pending_request": None,
    }
    assert si.back_receipt_matches(s, ev_ok) is True
    assert si.back_receipt_matches(s, {"nonce": "b1", "success": 1}) is False
    assert si.back_receipt_matches(s, {"nonce": "b-canc", "success": False}) is True
    assert si.back_presentation_is_current(s, ev_ok) is True
    s._back_dispatch_serial = 10
    assert si.back_presentation_is_current(s, ev_ok) is False

    live_dec = {k: i for i, k in enumerate(si.BACK_DECISION_IDENTITY)}
    assert si.back_decision_is_live({"decision": dict(live_dec)}, live_dec) is True
    assert si.back_decision_is_live({"decision": {**live_dec, "epoch": 99}}, live_dec) is False
    assert si.back_decision_is_live({}, live_dec) is False

    sup = si.project_command_result_view(ev_ok, presentation_current=False, decision_live=True)
    assert sup["presentation_ready"] is False and sup["presentation_superseded"] is True and "screen_content" not in sup
    assert "screen_content" in si.project_command_result_view(ev_ok, presentation_current=True, decision_live=True)

    closed_slot = _slot(
        _delivered_command_result_nonces=OrderedDict(
            [("s1", {"command": "save", "nonce": "s1", "execution_pending": True})]
        ),
        _slot_phase=SlotLifecycle.CLOSED,
    )
    closed_res = si.decide_retained_command_result(closed_slot, "s1")
    assert closed_res is not None and closed_res["superseded_by"] == "slot_closed" and closed_res["outcome_unconfirmed"] is True


def _gate_slot(**overrides: Any) -> Any:
    base = dict(
        current_context={"_source_id": "s1", "_source_seq": 5},
        current_screen={"_source_id": "s1", "_source_seq": 5},
        current_game_state={"_source_id": "s1", "_source_seq": 5},
        requests_by_id={"c1": {"resolution": {"type": "choice_resolved"}}},
        _active_action_nonce="act-1",
        _act_transactions=OrderedDict([
            (
                "drag-1",
                {
                    "action_nonce": "drag-1", "operation": "drag", "reset_generation": 1,
                    "dispatched": True, "transaction_state": "accepted",
                    "source_control_id": "input:s", "target_control_id": "input:t",
                    "drag_mode": "control_to_control",
                },
            )
        ]),
        _recent_command_nonces=OrderedDict([
            ("b1", {"dispatched": True, "back_identity": ("i1", 1, 0), "back_serial": 1}),
            ("sv1", {"dispatched": True}),
        ]),
        _delivered_command_result_nonces=OrderedDict([
            ("done-1", {"type": "command_result", "command": "save", "nonce": "done-1", "success": True}),
            ("pend-1", {"type": "command_result", "command": "save", "nonce": "pend-1", "execution_pending": True}),
            (
                "sv1",
                {
                    "type": "command_result", "command": "save", "nonce": "sv1",
                    "command_retired": True, "outcome_unconfirmed": True,
                    "reason": "timeline_superseded", "mutation_may_have_applied": True,
                },
            ),
        ]),
        instance_id="i1",
        reset_generation=1,
        _back_epoch=0,
        _back_dispatch_serial=2,
        shim_instance="sh-1",
        _shim_timeline_serial=3,
        restoration={"restore_id": "r1", "command_nonce": "ln1", "ready": False},
        _delivered_source_events=OrderedDict([(("s1", 2), None), (("s1", 3), None)]),
        _source_high_water=OrderedDict([("s1", 8)]),
        _input_results=OrderedDict([("in-1", {"status": "pending", "input_nonce": "n-in"})]),
        infer_endings=False,
    )
    base.update(overrides)
    return _slot(**base)


def test_si07_event_ingest_gate_filtering_dedup_lateness_and_command_dedup() -> None:
    s = _gate_slot()
    assert si.decide_event_ingest_gate(s, {"type": "context", "_source_id": "s1", "_source_seq": 4})[0] is False
    assert si.decide_event_ingest_gate(s, {"type": "game_state", "_source_id": "s1", "_source_seq": 4})[0] is False
    acc, hist_fr, _, _ = si.decide_event_ingest_gate(
        s, {"type": "game_state", "_source_id": "s1", "_source_seq": 4, "click_completed_nonce": "act-1"},
    )
    assert acc is True and hist_fr is True

    acc_b, _, hist_bk, _ = si.decide_event_ingest_gate(
        s, {"type": "command_result", "command": "back", "nonce": "b1", "success": True, "instance_id": "i1", "reset_generation": 1},
    )
    assert acc_b is True and hist_bk is True
    assert si.decide_event_ingest_gate(
        s, {"type": "command_result", "command": "back", "nonce": "unknown", "success": True},
    )[0] is False

    dup_ev = {"type": "dialogue", "_source_id": "s1", "_source_seq": 2, "late_delivery": "restart"}
    assert si.decide_event_ingest_gate(s, dup_ev)[0] is False
    assert list(s._delivered_source_events)[-1] == ("s1", 2) and "late_delivery" in dup_ev


def test_si08_event_ingest_gate_drag_load_and_late_delivery() -> None:
    s = _gate_slot(current_context=None, current_screen=None, current_game_state=None)
    assert si.decide_event_ingest_gate(
        s, {"type": "command_result", "command": "act", "nonce": "drag-1", "operation": "click"},
    )[0] is False
    drag_ok_ev = {
        "type": "command_result", "command": "act", "nonce": "drag-1", "operation": "drag",
        "resolved_as": "input", "interaction_type": "drag", "source_control_id": "input:s",
        "target_control_id": "input:t", "drag_phase": "completed", "drag_mode": "control_to_control",
        "_source_id": "sh-1", "_shim_instance": "sh-1", "_source_lane": "story",
        "_source_seq": 9, "timeline_serial": 3,
    }
    assert si.decide_event_ingest_gate(s, dict(drag_ok_ev))[0] is True
    assert si.decide_event_ingest_gate(s, {**drag_ok_ev, "timeline_serial": 2})[0] is False
    assert si.decide_event_ingest_gate(s, {"type": "load_ready", "restore_id": "r2", "command_nonce": "ln1"})[0] is False
    assert si.decide_event_ingest_gate(s, {"type": "load_ready", "restore_id": "r1", "command_nonce": "ln1"})[0] is True

    late_ev: dict[str, Any] = {
        "type": "dialogue", "_source_id": "s1", "_source_seq": 5, "timeline_serial": 6,
        "late_delivery": "restart",
    }
    assert si.decide_event_ingest_gate(s, late_ev)[0] is True
    assert late_ev["late_delivery"] == "restart" and s._shim_timeline_serial == 6
    assert si.decide_event_ingest_gate(s, {"type": "choice_resolved", "request_id": "c1"})[0] is False


def test_si08b_event_ingest_gate_command_dedup_input_and_endings() -> None:
    s = _gate_slot(pending_commands=[{"name": "save", "nonce": "done-1"}, {"name": "quit", "nonce": "q1"}])
    assert si.decide_event_ingest_gate(
        s, {"type": "command_result", "command": "save", "nonce": "done-1", "success": True},
    )[0] is False
    assert [c["nonce"] for c in s.pending_commands] == ["q1"]
    assert si.decide_event_ingest_gate(
        s, {"type": "command_result", "command": "save", "nonce": "pend-1", "success": True},
    )[0] is True
    assert si.decide_event_ingest_gate(
        s, {"type": "command_result", "command": "save", "nonce": "sv1", "success": True},
    )[0] is True

    assert si.decide_event_ingest_gate(
        s, {"type": "input_blocked", "request_id": "in-1", "input_nonce": "n-in"},
    )[0] is True
    assert s._input_results["in-1"]["blocked"] == "Dismiss the blocking modal to resume input."
    assert si.decide_event_ingest_gate(
        s, {"type": "input_blocked", "request_id": "in-1", "input_nonce": "wrong"},
    )[0] is False

    assert si.decide_event_ingest_gate(s, {"type": "ending", "replay": True})[0] is False
    assert si.decide_event_ingest_gate(s, {"type": "ending", "basis": "inferred"})[0] is False


def test_si09_live_progress_effective_game_state_and_post_render_items() -> None:
    for blocked_kw in (
        {"_title_hold": True},
        {"status": "ended"},
        {"_progress_capture_suspended": True},
        {"current_context": {"context": "main_menu"}},
    ):
        assert si.capture_live_progress(_slot(**blocked_kw), {"type": "stats_update", "stats": {"hp": 5}}) is False

    s = _slot(
        _shim_timeline_serial=2,
        _progress_positions={"inventory": {"_source_id": "s1", "_source_seq": 3}},
        _live_progress={"stats": {"hp": 10}},
        _live_progress_current=True,
        current_game_state={"_source_id": "s1", "_source_seq": 4, "interactions": []},
    )
    assert si.capture_live_progress(
        s, {"type": "inventory_update", "inventory": ["key"], "_source_id": "s1", "_source_seq": 5, "timeline_serial": 2},
    ) is True
    assert (
        s._live_progress == {"stats": {"hp": 10}, "inventory": ["key"]}
        and s.current_game_state["inventory"] == ["key"]
        and s.current_inventory == ["key"]
        and s.inventory_version == 1
    )

    assert si.project_effective_game_state(_slot(current_game_state=None)) is None
    eff_live = si.project_effective_game_state(
        _slot(current_game_state={"interactions": []}, _live_progress={"stats": {"hp": 9}}, _live_progress_current=True)
    )
    assert eff_live == {"interactions": [], "stats": {"hp": 9}, "inventory": None}
    eff_frozen = si.project_effective_game_state(
        _slot(
            current_game_state={"interactions": [], "stats": {}}, _title_hold=True,
            _live_progress={"stats": {"hp": 9}}, _progress_capture_suspended=True,
        )
    )
    assert eff_frozen is not None and eff_frozen["progress_frozen"] is True and eff_frozen["stats"] == {"hp": 9}

    tr = [
        {"type": "choice_request", "id": "c1", "full_items": [{"caption": "pre"}]},
        {"type": "dialogue", "text": "aside"},
    ]
    upd = si.find_post_render_choice_update({"choice_request_id": "c1", "full_items": [{"caption": "post"}]}, tr)
    assert upd is not None and upd[0] == 0 and upd[1]["_post_render_items"] is True
    assert si.find_post_render_choice_update({"choice_request_id": "c1", "full_items": [{"caption": "again"}]}, [upd[1]]) is None


def test_si10_menu_and_nested_request_retirement_story_entry_and_anomaly() -> None:
    t_row = {"screen": "_timed_choice", "id": "tm-1", "label": "Wait"}
    frame = {"_seq": 3, "interaction_owner": "ow", "timeline_serial": 1, "interactions": [t_row], "choices": ["Wait"]}
    key = si.early_timer_key(frame)
    reqs = {
        "c1": {
            "request": {"id": "c1", "type": "choice_request", "logical_request_id": "c1", "early_timer_key": key},
            "resolution": {"type": "choice_resolved"},
        }
    }
    s_menu = _slot(
        current_game_state=frame, pending_request={"id": "c2", "_seq": 5, "type": "choice_request"},
        requests_by_id=dict(reqs), event_counter=5,
    )
    stripped = si.retire_menu_controls(s_menu, retired=[reqs["c1"]["request"]])
    assert stripped is not None and stripped["ended_choice_request_id"] == "c1"

    s_nest = _slot(pending_request={"id": "c2", "type": "choice_request"}, requests_by_id=dict(reqs))
    ev_nest: dict[str, Any] = {
        "pending_request": {"id": "c-alias", "type": "choice_request", "reissued_from_request_id": "c1"},
        "game_state": {"choice_request_id": None, "choices": ["X"]},
    }
    assert si.retire_nested_request(s_nest, ev_nest) is True
    assert ev_nest["pending_request"] is None and "c-alias" in s_nest.requests_by_id

    s_nin = _slot(
        pending_request={"id": "in2", "type": "input_request"},
        _input_results=OrderedDict([("in1", {"status": "resolved"})]),
    )
    ev_nin: dict[str, Any] = {"pending_request": {"id": "in1", "type": "input_request"}}
    assert si.retire_nested_request(s_nin, ev_nin) is True and ev_nin["pending_request"] is None

    s_se = _slot(
        pending_request={"id": "c1", "type": "choice_request"},
        requests_by_id={"c1": {"request": {"id": "c1", "type": "choice_request"}, "resolution": None}},
        event_counter=11,
    )
    se_ret = si.decide_story_entry_request_retirement(
        s_se, {"initial_request_id": "c1", "action_nonce": "a1"},
        {"resolved_as": "button", "story_entry": True}, now_wall=50.0,
    )
    assert se_ret is not None and se_ret[1]["reason"] == "story_entry_button" and se_ret[1]["_seq"] == 12

    res_anom = si.resolve_anomaly_latch(
        {"kind": "renpy_exception", "_latched_seq": 2},
        etype="exception_screen_closed", seq=3, now_wall=99.0, resolving_events=frozenset({"dialogue"}),
    )
    assert res_anom is not None and res_anom["_resolved_by"] == "exception_screen_closed"
    assert si.resolve_anomaly_latch(
        res_anom, etype="dialogue", seq=4, now_wall=100.0, resolving_events=frozenset({"dialogue"}),
    ) is None


def test_si11_drag_click_and_adjustment_frame_readback_decisions() -> None:
    s = _slot(shim_instance="sh1", _shim_timeline_serial=2, reset_generation=1)
    cb1 = {"name": "dragging", "status": "returned", "source_control_ids": ["input:src"], "return_value": {"type": "none"}}
    cb2 = {"name": "dropped", "status": "returned", "source_control_ids": ["input:src"], "return_value": {"type": "none"}}
    drag_rec = {
        "action_nonce": "dn1", "operation": "drag", "transaction_state": "applied",
        "gesture_completed": True, "release_delivered": True, "drag_render_pending": True,
        "drag_render_floor": ("sh1", 4, 2), "reset_generation": 1,
        "source_control_id": "input:src", "target_control_id": "input:dst",
        "callback_observations": [cb1], "callback_observation_status": "truncated",
        "computed_target_status": "pending", "computed_target_control_id": "input:old",
        "readback_reason": "pending_snap",
    }
    drag_ev = {
        "type": "game_state", "drag_completed_nonce": "dn1", "_shim_instance": "sh1",
        "_source_id": "sh1", "_source_seq": 5, "_source_lane": "story", "timeline_serial": 2,
        "drag_readback": {
            "source_control_id": "input:src", "target_control_id": "input:dst",
            "final_position": [10, 20], "coordinate_space": "draggroup_local",
            "readback_status": "observed", "computed_target_status": "none",
            "callback_observations": [cb1, cb2], "callback_observation_status": "complete",
        },
    }
    ur = si.apply_frame_readback(s, drag_rec, drag_ev, now_mono=15.0)
    assert (
        ur is not None
        and ur["drag_render_pending"] is False
        and ur["settled_by"] == "drag_render_completed"
        and ur["final_position"] == [10, 20]
        and "readback_reason" not in ur
        and "computed_target_control_id" not in ur
        and ur["callback_observation_status"] == "truncated"
    )

    adj_rec = {
        "action_nonce": "an1", "operation": "adjust", "control_id": "vol",
        "transaction_state": "applied", "click_render_pending": True,
        "click_render_floor": ("sh1", 4, 2), "reset_generation": 1,
        "interaction_type": "slider", "readback_reason": "old",
    }
    adj_ur = si.apply_frame_readback(
        s, adj_rec,
        {
            "type": "game_state", "click_completed_nonce": "an1", "_shim_instance": "sh1",
            "_source_id": "sh1", "_source_seq": 5, "_source_lane": "story", "timeline_serial": 2,
            "adjustment_readback": {"control_id": "vol", "observed_value": 0.75, "readback_status": "observed"},
        },
        now_mono=20.0,
    )
    assert (
        adj_ur is not None
        and adj_ur["click_render_pending"] is False
        and adj_ur["observed_value"] == 0.75
        and "readback_reason" not in adj_ur
        and adj_ur["settled_by"] == "click_render_completed"
    )


def test_si12_load_receipts_queued_load_discard_command_cancel_and_trim_rows() -> None:
    s_lr = _slot(
        restoration={"restore_id": "r1", "command_nonce": "ln1"},
        _restoration_invalidations=OrderedDict([(("queued_load", "ln1"), {"dispatch_started": True})]),
        _recent_command_nonces=OrderedDict([("ln1", {"load_identity": {"requested_slot": "auto-1"}})]),
    )
    si.remember_load_receipt(
        s_lr, {"command": "load", "nonce": "ln1", "restore_id": "r1", "success": True, "_seq": 9, "slot": "1-1"},
    )
    assert ("queued_load", "ln1") not in s_lr._restoration_invalidations and s_lr.restoration["slot"] == "1-1"

    s_int = _slot(
        _restoration_invalidations=OrderedDict(
            [(("queued_load", "ln2"), {"dispatch_started": True, "superseded": True})]
        )
    )
    si.remember_load_receipt(
        s_int, {"command": "load", "nonce": "ln2", "restore_id": "r2", "success": True, "_seq": 10, "slot": "1-2"},
    )
    assert s_int._restoration_invalidations["r2"]["applied"] is True

    s_disc = _slot(
        pending_commands=[{"name": "load", "nonce": "l-q", "instance_id": "i1", "reset_generation": 1}],
        _recent_command_nonces=OrderedDict([
            ("l-q", {"dispatched": False, "load_identity": {"slot": "1-1"}}),
            (
                "l-pend",
                {
                    "execution_pending": True, "load_identity": {"slot": "1-2"},
                    "signature": '{"name":"load","instance_id":"i1","reset_generation":1}',
                },
            ),
        ]),
        event_counter=25,
    )
    si.discard_queued_loads(s_disc, "left_to_title")
    assert len(s_disc._restoration_invalidations) == 2 and s_disc.pending_commands == []

    s_canc = _slot(
        pending_commands=[{"name": "start", "nonce": "st-cause"}, {"name": "save", "nonce": "sv-q"}, {"name": "load", "nonce": "ld-q"}],
        _recent_command_nonces=OrderedDict([("st-cause", {"dispatched": True}), ("sv-q", {"dispatched": False})]),
        transcript=[{"type": "command_result", "command": "rewind", "nonce": "rw-p", "execution_pending": True}],
    )
    rcpts = si.cancel_queued_commands(s_canc, "reset", cause_nonce="st-cause")
    assert {r["nonce"] for r in rcpts} == {"sv-q", "rw-p"}

    fl, hrows = si.compute_history_rows(
        [{"type": "dialogue", "_seq": 4}, {"type": "screen_content", "_seq": 5, "passive_overlay_snapshot": True}],
        transcript_floor=2, kept_types=frozenset({"dialogue", "screen_content"}),
    )
    assert fl == 2 and len(hrows) == 1
    cfl, crows = si.compute_final_story_rows(
        [{"type": "choice_request", "_seq": 3}, {"type": "other", "_seq": 4}, {"type": "dialogue", "_seq": 5}],
        decision_types=frozenset({"choice_request"}), story_types=frozenset({"dialogue"}),
    )
    assert cfl == 4 and [r["_seq"] for r in crows] == [5]
    assert si.compute_excess_request_keys(["r1", "r2", "r3"], max_req=1, pending_id="r1") == ("r2", "r3")


def test_si13_input_submission_outcome_projection_and_request_kind_matrix() -> None:
    att = "a" * 32
    s = _slot(reset_generation=0, pending_request={"id": "r1", "type": "input_request", "masked": True})
    assert si.submit_input(s, {}, minted_nonce="n1", now_wall=1.0)[0] is False
    assert si.submit_input(
        s, {"request_id": "r1", "instance_id": "i1", "reset_generation": 0, "attempt_id": "short"},
        minted_nonce="n1", now_wall=1.0,
    )[0] is False
    ok, _ = si.submit_input(
        s, {"request_id": "r1", "text": "secret", "instance_id": "i1", "reset_generation": 0, "attempt_id": att},
        minted_nonce="n1", now_wall=12.0,
    )
    assert ok is True and "r1" in s._input_results
    s.pending_request = None
    assert si.submit_input(
        s, {"request_id": "r1", "text": "secret", "instance_id": "i1", "reset_generation": 0, "attempt_id": "b" * 32},
        minted_nonce="n2", now_wall=13.0,
    )[0] is False
    assert si.submit_input(
        s, {"request_id": "r1", "text": "secret", "instance_id": "i1", "reset_generation": 0, "attempt_id": att},
        minted_nonce="n2", now_wall=13.0,
    )[0] is True

    s.pending_request = {"id": "r1", "type": "input_request", "masked": True}
    ev_res: dict[str, Any] = {
        "request_id": "r1", "input_nonce": "n1", "success": True, "resolved_by": "external",
        "value": "secret", "text_altered": True, "ended_while_typing": True, "screen_open": True,
        "next_step": "Click OK", "external_link_returned": True, "urls": ["https://secret.example"],
        "outcome_unconfirmed": True,
    }
    assert si.record_input_outcome(s, ev_res) is True
    assert (
        "value" not in ev_res
        and ev_res["urls"] == ["[masked]"]
        and s._input_results["r1"]["urls"] == ["[masked]"]
        and s._input_results["r1"]["text_altered"] is True
        and s._input_results["r1"]["screen_open"] is True
    )
    s.pending_request = None
    resp = si.project_input_result_response(s, "r1", att, archived=True)
    assert resp["attempt_matches"] is True and resp["reservation_ended"] is True and resp["success"] is True


def test_si14_request_kind_transport_status_retry_and_state_truncation() -> None:
    fence = SimpleNamespace(
        source={"_shim_instance": "sh1", "_source_id": "sh1", "_source_seq": 1, "_source_lane": "story"},
        load_event={"restore_id": "r-fence"},
        record={"reset_request_id": "req-fence"},
    )
    s = _slot(
        _generation_fence=fence,
        _act_transactions=OrderedDict([("a1", {})]),
        _offloaded_transaction_nonces=OrderedDict([("a-off", None)]),
        _recent_command_nonces=OrderedDict([("c1", {})]),
        _input_results=OrderedDict([("in1", {})]),
        _seen_restorations=OrderedDict([("r-seen", None)]),
        _delivered_source_events=OrderedDict([(("sh1", 9), None)]),
        _client_reset_receipts=OrderedDict([("req-done", {})]),
    )
    assert si.classify_slot_request_kind(s, "/visual-history", {}) == "read"
    s_dup = _slot(shim_check=lambda route, payload: "duplicate_shim_position")
    assert si.classify_slot_request_kind(s_dup, "/event", {"_shim_instance": "sh1"}) == "replay"
    assert si.classify_slot_request_kind(
        s, "/reset", {"_shim_instance": "sh1", "_source_id": "sh1", "_source_seq": 1, "_source_lane": "story"},
    ) == "replay"
    assert si.classify_slot_request_kind(s, "/command", {"name": "act", "nonce": "a-off"}) == "replay"
    assert si.classify_slot_request_kind(s, "/command", {"name": "save", "nonce": "c1"}) == "replay"
    assert si.classify_slot_request_kind(s, "/act", {"type": "input", "request_id": "in1"}) == "replay"
    assert si.classify_slot_request_kind(s, "/event", {"type": "game_resumed", "restore_id": "r-fence"}) == "replay"
    assert si.classify_slot_request_kind(s, "/event", {"_source_id": "sh1", "_source_seq": 9}) == "replay"
    assert si.classify_slot_request_kind(s, "/reset", {"origin": "client", "request_id": "req-fence"}) == "replay"
    assert si.classify_slot_request_kind(s, "/command", {"name": "save", "nonce": "new"}) == "mutation"

    s_fault = _slot(
        transport={"state": "suspended", "suspension_id": "generation:3"},
        reset_generation=2,
        _journal_attempt={"_secret": 1},
        _generation_fence=SimpleNamespace(
            started=5.0, record={"reset_generation": 3}, durable=True, state="faulted",
            publication_error="disk full", publication_failures=2,
        ),
    )
    st_fault = si.project_transport_status(s_fault, now_mono=20.0)
    assert st_fault["reason"] == "generation_transition_failed" and st_fault["retryable"] is False
    rep_r = si.decide_retry_transport(s_fault, "generation:3", now_mono=20.0)
    assert rep_r["success"] is False and rep_r["error"] == "transport_requires_restart"

    res_state = {
        "transcript": [{"_seq": 1, "text": "a" * 80}, {"_seq": 2, "text": "b" * 20}],
        "transcript_floor": 1, "transcript_floor_reason": "reset",
    }
    si.truncate_state_transcript_response(res_state, res_state["transcript"], since=0, max_bytes=60)
    assert res_state["transcript_truncated"] == 1 and res_state["transcript_floor"] == 2 and res_state["transcript_floor_reason"] == "trim"
    arch = si.project_archived_state_response(res_state)
    assert arch["reservation_ended"] is True and arch["game_state"] == {} and arch["screen"] is None


def test_si15_bridge_caller_seams_live_progress_overlays_and_restoration(tmp_path: Path) -> None:
    gs = GameState(storage_dir=str(tmp_path / "gs_seams_1"))
    try:
        gs.push_event({"type": "dialogue", "who": "A", "what": "Hi", "_source_id": "s1", "_source_seq": 1})
        gs.push_event({"type": "game_state", "interactions": [], "_source_id": "s1", "_source_seq": 2})
        gs.push_event({
            "type": "inventory_update", "inventory": ["torch"], "stats": {"hp": 12},
            "_source_id": "s1", "_source_seq": 3,
        })
        assert (
            gs._live_progress == {"stats": {"hp": 12}, "inventory": ["torch"]}
            and gs.current_game_state is not None
            and gs.current_game_state.get("inventory") == ["torch"]
            and gs.current_inventory == ["torch"]
        )

        gs.push_event({
            "type": "screen_content", "overlay_screens": ["log", "hud"],
            "overlay_retained_screens": ["hud"], "overlay_texts": ["row-1", "hud-1"],
            "overlay_texts_by_screen": {"log": ["row-1"], "hud": ["hud-1"]},
            "overlay_generations": {"log": "g1", "hud": "gh1"}, "_source_id": "s1", "_source_seq": 4,
        })
        assert (
            gs._passive_overlay_signature is not None
            and gs._passive_overlay_rows == ("row-1", "hud-1")
            and gs._passive_overlay_rows_by_screen["log"] == ("row-1",)
            and gs._passive_overlay_generations["log"] == "g1"
            and len(gs._passive_overlay_row_seqs) == 2
            and len(gs._passive_overlay_row_seqs_by_screen["log"]) == 1
        )
        gs.push_event({"type": "game_resumed", "reason": "rollback", "_source_id": "s1", "_source_seq": 5})
        assert gs._passive_overlay_resume_pending is True and gs._passive_overlay_resume_first_snapshot is True
        assert gs._retain_passive_overlay_resume_locked({"hud"}, preserve_first_snapshot=True) is True
        assert (
            gs._passive_overlay_resume_pending is True
            and gs._passive_overlay_resume_first_snapshot is True
            and gs._passive_overlay_resume_rows == ()
            and set(gs._passive_overlay_resume_rows_by_screen) == {"hud"}
            and gs._passive_overlay_resume_generations == {"hud": "gh1"}
            and gs._passive_overlay_resume_row_seqs == ()
            and len(gs._passive_overlay_resume_row_seqs_by_screen["hud"]) == 1
        )
        assert gs._retain_passive_overlay_resume_locked(set()) is False
        assert gs._passive_overlay_resume_pending is False and gs._passive_overlay_resume_row_seqs_by_screen == {}

        gs._reset_passive_overlay_state_locked()
        gs.push_event({"type": "screen_content", "overlay_texts": ["legacy-1"], "_source_id": "s1", "_source_seq": 6})
        gs.push_event({"type": "game_resumed", "reason": "rollback", "_source_id": "s1", "_source_seq": 7})
        assert gs._passive_overlay_resume_rows == ("legacy-1",) and len(gs._passive_overlay_resume_row_seqs) == 1
    finally:
        gs._durability.close()
        gs._close_log()


def test_si16_bridge_caller_seams_nested_requests_load_receipts_and_ingest_gate(tmp_path: Path) -> None:
    gs = GameState(storage_dir=str(tmp_path / "gs_seams_2"))
    try:
        gs.set_pending_request({"id": "c-orig", "type": "choice_request", "choices": ["A"]})
        gs.push_event({"type": "choice_resolved", "request_id": "c-orig", "choice": "A"})
        gs.set_pending_request({"id": "c-live", "type": "choice_request", "choices": ["B"]})
        ev_nested = {
            "pending_request": {"id": "c-resync", "type": "choice_request", "reissued_from_request_id": "c-orig", "choices": ["A"]},
            "game_state": {
                "choice_request_id": None, "choices": ["A"],
                "interactions": [
                    {"id": "1", "source": "choice", "type": "choice", "display_label": "A", "choice_index": 1},
                    {"id": "hud-1", "source": "button", "type": "nav", "display_label": "Map", "screen": "hud"},
                ],
            },
        }
        assert gs._retire_nested_request_locked(ev_nested) is True
        assert "c-resync" in gs.requests_by_id and gs.requests_by_id["c-resync"]["resolution"]["type"] == "choice_resolved"
        assert ev_nested["pending_request"] is None and not ev_nested["game_state"].get("choices")
        assert [r["id"] for r in ev_nested["game_state"]["interactions"]] == ["hud-1"]

        gs._remember_load_receipt_locked({
            "command": "load", "nonce": "ln-app", "restore_id": "rest-app",
            "success": True, "_seq": 40, "slot": "1-1",
        })
        assert gs._load_applied_receipts["rest-app"]["command_nonce"] == "ln-app"

        gs._restoration_invalidations[("queued_load", "ln-int")] = {
            "command_nonce": "ln-int", "dispatch_started": True,
            "superseded": True, "superseded_by": "left_to_title",
        }
        gs._remember_load_receipt_locked({
            "command": "load", "nonce": "ln-int", "restore_id": "rest-int", "success": True, "_seq": 41,
        })
        assert gs._restoration_invalidations["rest-int"]["applied"] is True
        assert ("queued_load", "ln-int") not in gs._restoration_invalidations

        gs.push_event({"type": "dialogue", "who": "A", "what": "Serial", "timeline_serial": 17})
        assert gs._shim_timeline_serial == 17

        gs.pending_commands.append({"name": "save", "nonce": "sv-dup"})
        gs.pending_commands.append({"name": "quit", "nonce": "sv-dup"})
        gs.transcript.append({"type": "command_result", "command": "save", "nonce": "sv-dup", "success": True})
        gs.push_event({"type": "command_result", "command": "save", "nonce": "sv-dup", "success": True})
        assert gs._delivered_command_result_nonces["sv-dup"]["success"] is True
        assert [c["name"] for c in gs.pending_commands] == ["quit"]
    finally:
        gs._durability.close()
        gs._close_log()


def test_si17_bridge_caller_seams_input_and_transport_over_in_memory_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_si17").install(monkeypatch)
    try:
        client, shim, gs = transport.provision_slot("owned-si17")
        assert gs is not None
        slot_id = gs.slot_id

        shim.push_request({"id": "inp-1", "type": "input_request", "prompt": "Enter code:"})
        ok, msg = gs.submit_action({
            "type": "input", "request_id": "inp-1", "text": "alpha",
            "instance_id": gs.instance_id, "reset_generation": gs.reset_generation,
        })
        assert ok is True and "accepted" in msg and gs.pending_action is not None
        in_nonce = gs.pending_action["input_nonce"]
        gs.push_event({
            "type": "input_blocked", "request_id": "inp-1", "input_nonce": in_nonce, "reason": "Modal active",
        })
        assert gs._input_results["inp-1"]["blocked"] == "Modal active"

        st_upd = gs.transport_status({
            "state": "suspended", "suspension_id": "susp-1", "retryable": True,
            "report_seq": 2, "_shim_instance": shim.shim_instance,
        }, check_instance=True)
        assert st_upd["state"] == "suspended" and st_upd["suspension_id"] == "susp-1"

        st_stale = gs.transport_status({
            "state": "healthy", "report_seq": 1, "_shim_instance": shim.shim_instance,
        }, check_instance=True)
        assert st_stale["status"] == "ignored" and st_stale["ignored_reason"] == "stale_transport_report"

        assert gs.retry_transport("wrong-id")["success"] is False and gs.transport["retry_requested"] is False
        assert gs.retry_transport("susp-1")["accepted"] is True and gs.transport["retry_requested"] is True

        transport.manager.free_with_status(slot_id)
        raw_state = client._get("/state")[1]
        assert raw_state["reservation_ended"] is True and raw_state["game_state"] == {} and raw_state["screen"] is None
        assert client._get("/screen")[1] == {"screen": None}
        assert client._get("/input-result", params={"request_id": "inp-1"})[1]["reservation_ended"] is True
    finally:
        transport.close()


def test_si18_transport_report_validation_and_merge_contracts() -> None:
    assert si.validate_and_merge_transport_report(
        {}, {}, shim_check_reason="retired_shim_instance", now_wall=1.0
    ) == ("ignored_retired", {"status": "ignored", "reason": "retired_shim_instance"})
    with pytest.raises(ReservationError) as exc_400:
        si.validate_and_merge_transport_report({}, {}, shim_check_reason="invalid_shim_token", now_wall=1.0)
    assert exc_400.value.status == 400
    with pytest.raises(ReservationError) as exc_409:
        si.validate_and_merge_transport_report({}, {}, shim_check_reason="unregistered_shim", now_wall=1.0)
    assert exc_409.value.status == 409

    for bad_rep, match_s in (
        ({"state": "bogus"}, "Invalid transport state"),
        ({"state": "suspended"}, "Missing suspension_id"),
        ({"state": "healthy", "suspension_id": 123}, "Invalid suspension_id"),
        ({"state": "healthy", "retryable": 1}, "Invalid retryable flag"),
        ({"state": "healthy", "head_age": -0.1}, "Invalid delivery head age"),
        ({"state": "healthy", "head_age": True}, "Invalid delivery head age"),
        ({"state": "healthy", "head_age": float("inf")}, "Invalid delivery head age"),
        ({"state": "healthy", "last_result": "unknown"}, "Invalid delivery result class"),
        ({"state": "healthy", "rejected_gap_count": -1}, "Invalid rejected gap count"),
        ({"state": "healthy", "rejected_gap_count": True}, "Invalid rejected gap count"),
    ):
        with pytest.raises(ValueError, match=match_s):
            si.validate_and_merge_transport_report(bad_rep, {}, shim_check_reason=None, now_wall=1.0)

    mode, merged = si.validate_and_merge_transport_report(
        {"state": "suspended", "suspension_id": "s1", "rejected_gap_count": 2},
        {"suspension_id": "s1", "retry_requested": True, "rejected_gap_count": 4},
        shim_check_reason=None, now_wall=55.0,
    )
    assert mode == "updated" and merged["retry_requested"] is True and merged["rejected_gap_count"] == 4


def test_si19_transport_status_projection_and_screen_response_edges() -> None:
    fence_pend = SimpleNamespace(started=10.0, record={"reset_generation": 2}, durable=False, state="committing")
    s_fence = _slot(_generation_fence=fence_pend)
    assert si.project_transport_status(s_fence, now_mono=19.9)["state"] == "retrying"
    assert si.project_transport_status(s_fence, now_mono=20.0)["state"] == "degraded"

    s_j = _slot(_journal_attempt={"failure_since": "t0", "_failure_started": 5.0})
    assert si.project_transport_status(s_j, now_mono=14.9)["state"] == "retrying"
    assert si.project_transport_status(s_j, now_mono=15.0)["state"] == "degraded"

    s_w = _slot(durability_status=lambda: {"pending": True, "error": "IO failure", "age": 10.0})
    st_w = si.project_transport_status(s_w, now_mono=15.0)
    assert st_w["state"] == "degraded" and st_w["journal"]["error"] == "IO failure"

    s_nr = _slot(transport={"state": "suspended", "suspension_id": "s1", "retryable": False})
    assert si.decide_retry_transport(s_nr, "s1", now_mono=15.0)["error"] == "transport_requires_restart"

    s_scr = _slot(current_screen={"screens": ["say"]}, _snapshot_texts=["Hello"], current_game_state={"_seq": 7})
    assert si.project_screen_response(s_scr) == {
        "screen": {"screens": ["say"]}, "snapshot_texts": ["Hello"], "snapshot_texts_seq": 7,
    }
    s_scr.current_game_state = {"_seq": True}
    assert si.project_screen_response(s_scr) == {"screen": {"screens": ["say"]}, "snapshot_texts": ["Hello"]}
    s_scr.restoration = {"restore_id": "r1", "ready": False}
    assert si.project_screen_response(s_scr) == {"screen": None}


@settings(max_examples=40, deadline=None)
@given(
    seqs=st.lists(st.integers(min_value=1, max_value=80), min_size=1, max_size=15, unique=True),
    max_bytes=st.integers(min_value=10, max_value=600),
    since=st.integers(min_value=-2, max_value=5),
)
def test_si20_property_state_transcript_byte_budget_preserves_suffix_order(
    seqs: list[int],
    max_bytes: int,
    since: int,
) -> None:
    ordered = sorted(seqs)
    events = [{"_seq": s, "type": "dialogue", "text": f"row-{s}"} for s in ordered]
    state = {"transcript": list(events), "transcript_floor": ordered[0], "transcript_floor_reason": "reset"}
    out = si.truncate_state_transcript_response(state, events, since=since, max_bytes=max_bytes)
    kept = out["transcript"]
    if since > 0:
        assert kept == events and "transcript_truncated" not in out
    else:
        assert kept == events[len(events) - len(kept) :]
        if len(kept) < len(events):
            assert out["transcript_truncated"] == len(events) - len(kept)
            assert out["transcript_floor_reason"] == "trim"
            expected_floor = ordered[-len(kept)] if kept else ordered[-1] + 1
            assert out["transcript_floor"] == expected_floor


class _SlotIngestStateMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.slot = _slot(shim_instance="sh1", _shim_timeline_serial=1, infer_endings=True)
        self.seq = 0

    @rule(
        lines=st.lists(st.sampled_from(["alpha", "beta", "gamma", "delta"]), min_size=0, max_size=4),
        retained=st.booleans(),
        gen=st.sampled_from(["g1", "g2"]),
    )
    def step_overlay_frame(self, lines: list[str], retained: bool, gen: str) -> None:
        self.seq += 1
        ev: dict[str, Any] = {
            "_seq": self.seq,
            "overlay_screens": ["log"] if lines or retained else [],
            "overlay_retained_screens": ["log"] if retained else [],
            "overlay_texts": list(lines),
            "overlay_texts_by_screen": {"log": list(lines)} if (lines or retained) else {},
            "overlay_generations": {"log": gen} if (lines or retained) else {},
        }
        si.prepare_screen_content(self.slot, ev)
        if "passive_overlay_row_seqs_by_screen" in ev and "log" in ev["passive_overlay_row_seqs_by_screen"]:
            assert len(ev["passive_overlay_row_seqs_by_screen"]["log"]) <= len(lines)

    @rule(src_seq=st.integers(min_value=1, max_value=12), hint=st.sampled_from([None, "restart", "connection"]))
    def step_story_gate(self, src_seq: int, hint: str | None) -> None:
        ev: dict[str, Any] = {"type": "dialogue", "_source_id": "sh1", "_source_seq": src_seq}
        if hint is not None:
            ev["late_delivery"] = hint
        already = ("sh1", src_seq) in self.slot._delivered_source_events
        prev_hw = self.slot._source_high_water.get("sh1", 0)
        acc, _, _, skey = si.decide_event_ingest_gate(self.slot, ev)
        if already:
            assert acc is False and list(self.slot._delivered_source_events)[-1] == ("sh1", src_seq)
        else:
            assert acc is True and skey == ("sh1", src_seq)
            if prev_hw > src_seq:
                assert ev.get("late_delivery") == ("restart" if hint == "restart" else "connection")
            else:
                assert "late_delivery" not in ev
            self.slot._delivered_source_events[("sh1", src_seq)] = None
            self.slot._source_high_water["sh1"] = max(prev_hw, src_seq)

    @invariant()
    def overlay_row_seqs_match_rows(self) -> None:
        for tag, r_tuple in self.slot._passive_overlay_rows_by_screen.items():
            seqs = self.slot._passive_overlay_row_seqs_by_screen.get(tag, ())
            assert len(seqs) == len(r_tuple)


TestSlotIngestStateMachine = _SlotIngestStateMachine.TestCase
TestSlotIngestStateMachine.settings = settings(max_examples=30, stateful_step_count=15, deadline=None)


def test_si21_input_outcome_and_submission_conjunct_matrix() -> None:
    assert si.is_terminal_input(_slot(), None) is False
    assert si.is_terminal_input(_slot(_input_results=OrderedDict([("r1", {"status": "pending"})])), "r1") is False
    assert si.is_terminal_input(_slot(requests_by_id={"r1": {"resolution": {"type": "input_resolved"}}}), "r1") is True

    for bad_ev in (
        {"request_id": None, "success": True, "value": "x"},
        {"request_id": "r1", "success": 1, "value": "x"},
        {"request_id": "r1", "success": True, "value": 123},
        {"request_id": "r1", "success": True, "value": "x"},
        {"request_id": "r1", "success": True, "value": "x", "input_nonce": "n1"},
    ):
        pr = {"id": "r1", "type": "input_request"} if bad_ev.get("input_nonce") else {"id": "other", "type": "input_request"}
        assert si.record_input_outcome(_slot(pending_request=pr), dict(bad_ev)) is False

    assert si.record_input_outcome(
        _slot(pending_request={"id": "r1", "type": "choice_request"}),
        {"request_id": "r1", "success": True, "value": "x"},
    ) is False

    s_nat = _slot(pending_request={"id": "r1", "type": "input_request", "masked": False}, reset_generation=2)
    ev_nat: dict[str, Any] = {
        "request_id": "r1", "success": False, "outcome_unconfirmed": True,
        "external_link_returned": True, "urls": ["https://a"],
    }
    assert si.record_input_outcome(s_nat, ev_nat) is True
    assert s_nat._input_results["r1"]["urls"] == ["https://a"] and s_nat._input_results["r1"]["outcome_unconfirmed"] is True

    s_pend = _slot(
        _input_results=OrderedDict([
            ("r1", {"request_id": "r1", "status": "pending", "input_nonce": "n1", "masked": False, "blocked": "why"})
        ])
    )
    assert si.record_input_outcome(s_pend, {"request_id": "r1", "success": True, "value": "v", "input_nonce": "n2"}) is False
    assert si.record_input_outcome(s_pend, {"request_id": "r1", "success": True, "value": "v", "resolved_by": "user"}) is True

    s_canc = _slot(
        _input_results=OrderedDict([
            ("r1", {"request_id": "r1", "status": "pending", "input_nonce": "n1", "masked": False, "blocked": "why"})
        ])
    )
    ev_canc: dict[str, Any] = {"request_id": "r1", "success": False, "masked": True, "text_altered": True, "value": "v"}
    assert si.record_input_outcome(s_canc, ev_canc) is True
    assert "value" not in ev_canc and "text_altered" not in s_canc._input_results["r1"] and "blocked" not in s_canc._input_results["r1"]


def test_si22_input_submission_and_result_projection_conjuncts() -> None:
    s_pub = _slot(
        _input_results=OrderedDict([
            ("r1", {"instance_id": "i1", "reset_generation": 1, "submitted_text": "hello", "masked": False})
        ])
    )
    assert si.submit_input(
        s_pub, {"request_id": "r1", "text": "hello", "instance_id": "i2", "reset_generation": 1},
        minted_nonce="n", now_wall=1.0,
    )[0] is False
    assert si.submit_input(
        s_pub, {"request_id": "r1", "text": "other", "instance_id": "i1", "reset_generation": 1},
        minted_nonce="n", now_wall=1.0,
    )[0] is False

    s_r2 = _slot(pending_request={"id": "r2", "type": "input_request"})
    assert si.submit_input(
        s_r2, {"request_id": "r2", "value": "fb", "instance_id": "i1", "reset_generation": True},
        minted_nonce="n", now_wall=1.0,
    )[0] is False
    assert si.submit_input(
        s_r2, {"request_id": "r2", "value": "fb", "instance_id": "i1", "reset_generation": 0},
        minted_nonce="n", now_wall=1.0,
    )[0] is False
    s_r2.pending_request = {"id": "r2", "type": "choice_request"}
    assert si.submit_input(
        s_r2, {"request_id": "r2", "value": "fb", "instance_id": "i1", "reset_generation": 1},
        minted_nonce="n", now_wall=1.0,
    )[0] is False
    s_r2.pending_request = {"id": "r2", "type": "input_request", "masked": True}
    assert si.submit_input(
        s_r2, {"request_id": "r2", "instance_id": "i1", "reset_generation": 1, "attempt_id": "g" * 32},
        minted_nonce="n", now_wall=1.0,
    )[0] is False

    avail = si.project_input_result_response(_slot(pending_request={"id": "r1", "type": "input_request"}), "r1")
    assert avail["status"] == "available" and avail["success"] is False
    for ov in (
        {"_slot_phase": SlotLifecycle.CLOSED},
        {"restoration": {"restore_id": "r1", "ready": False}},
        {"pending_request": None},
        {"pending_request": {"id": "r2", "type": "input_request"}},
        {"pending_request": {"id": "r1", "type": "choice_request"}},
    ):
        base = {"pending_request": {"id": "r1", "type": "input_request"}}
        base.update(ov)
        assert si.project_input_result_response(_slot(**base), "r1")["status"] == "unknown"


def test_si23_passive_overlay_prepare_and_retain_conjunct_matrix() -> None:
    s_ret = _slot(
        _passive_overlay_resume_pending=True, _passive_overlay_resume_first_snapshot=True,
        _passive_overlay_resume_rows_by_screen={"a": ("a1",)},
    )
    assert si.retain_passive_overlay_resume(s_ret, {"a"}, preserve_first_snapshot=False) is True
    assert s_ret._passive_overlay_resume_first_snapshot is False

    s_nf = _slot(
        _passive_overlay_resume_pending=True, _passive_overlay_resume_first_snapshot=False,
        _passive_overlay_resume_rows_by_screen={"a": ("a1",), "b": ("b1",)},
        _passive_overlay_resume_generations={"a": "ga", "b": "gb"},
        _passive_overlay_resume_row_seqs_by_screen={"a": (1,), "b": (2,)},
    )
    e_nf: dict[str, Any] = {
        "_seq": 30, "overlay_screens": ["unk", "a", "b"], "overlay_texts": ["u1", "a1", "b1", "b2"],
        "overlay_texts_by_screen": {"unk": ["u1"], "a": ["a1"], "b": ["b1", "b2"]},
        "overlay_generations": {"a": "ga-new", "b": "gb"},
    }
    si.prepare_screen_content(s_nf, e_nf)
    assert e_nf["passive_overlay_resumed_baseline"] is True and e_nf["passive_overlay_delta"] == ["u1", "a1", "b2"]

    si.prepare_screen_content(
        s_nf, {"_seq": 42, "overlay_active": True, "overlay_screens": ["modal"], "active_overlays": ["modal"]},
    )
    assert s_nf._passive_overlay_signature is None and s_nf._passive_overlay_rows == ()

    s_leg = _slot()
    si.prepare_screen_content(s_leg, {"_seq": 40, "overlay_texts": ["l1", "l2"]})
    e_ls: dict[str, Any] = {"_seq": 41, "overlay_texts": ["l1"]}
    si.prepare_screen_content(s_leg, e_ls)
    assert e_ls["passive_overlay_delta"] == [] and s_leg._passive_overlay_rows == ("l1", "l2")


def test_si24_event_ingest_gate_and_retained_command_conjunct_matrix() -> None:
    d_disp = si.interrupted_command_result("save", "n1", "reset", True)
    assert d_disp["confirmed"] is False and d_disp["outcome_unconfirmed"] is True and "delivery" not in d_disp
    d_undisp = si.interrupted_command_result("save", "n2", "reset", False)
    assert d_undisp["confirmed"] is True and d_undisp["delivery"] == "not_sent"

    assert si.decide_retained_command_result(_slot(), "") is None
    s_tr = _slot(
        transcript=[
            {"type": "command_result", "command": "act", "nonce": "n1", "execution_pending": False},
            {"type": "command_result", "command": "save", "nonce": "n1", "execution_pending": True},
        ],
        _recent_command_nonces=OrderedDict([("n1", {"cancelled_result": {"nonce": "n1", "cancelled": True}})]),
    )
    assert si.decide_retained_command_result(s_tr, "n1", include_cancellation=True) == {"nonce": "n1", "cancelled": True}
    assert si.decide_retained_command_result(s_tr, "n1", include_cancellation=False)["execution_pending"] is True

    s_g = _gate_slot()
    assert si.decide_event_ingest_gate(s_g, {"type": "screen_content", "_source_id": "s1", "_source_seq": 1})[0] is False
    ev_eq: dict[str, Any] = {"type": "dialogue", "_source_id": "s1", "_source_seq": 8}
    assert si.decide_event_ingest_gate(s_g, ev_eq)[0] is True and "late_delivery" not in ev_eq
    ev_conn: dict[str, Any] = {"type": "dialogue", "_source_id": "s1", "_source_seq": 7, "late_delivery": "other"}
    assert si.decide_event_ingest_gate(s_g, ev_conn)[0] is True and ev_conn["late_delivery"] == "connection"

    s_nc = _gate_slot(
        _recent_command_nonces=OrderedDict([("sv1", {"dispatched": False})]),
        _delivered_command_result_nonces=OrderedDict([
            ("sv1", {"type": "command_result", "command": "save", "nonce": "sv1", "command_retired": True, "outcome_unconfirmed": True})
        ]),
    )
    assert si.decide_event_ingest_gate(s_nc, {"type": "command_result", "command": "save", "nonce": "sv1", "success": True})[0] is False


def test_si38_shim_schema_transport_health_and_reservation_gate_boundaries() -> None:
    lock = res_mod.BoundedLock()
    assert lock.acquire(timeout=0.0) is True
    lock.release()
    with pytest.raises(ValueError):
        lock.acquire(timeout=-0.01)

    me = threading.get_ident()
    gate = res_mod._OperationGate()
    assert gate.acquire(shared=True, timeout=0.0) is True
    gate._waiting = 1
    assert gate.acquire(shared=True, timeout=0.0) is True
    gate.release(shared=True)
    gate.release(shared=True)
    assert gate.acquire(shared=True, timeout=0.0) is False
    gate._waiting = 0
    assert gate.acquire(shared=False, timeout=0.0) is True
    assert gate.acquire(shared=True, timeout=0.0) is True
    gate.release(shared=True)
    gate._writer = me + 999999
    assert gate.acquire(shared=True, timeout=0.0) is False
    gate._writer = me
    gate.release(shared=False)

    auth = res_mod.ReservationAuthority("launch-auth", "adm-tok")
    minted = auth.mint_launcher([("X-VNFlight-Admin-Token", "adm-tok")])
    slot_tok = "slot-secret-token-123456"
    shim_tok = "shim-secret-token-123456"
    _, rec = auth.create(
        [("X-VNFlight-Launcher-Token", minted["launcher_token"])],
        game_id="owned-auth-game", game_launch_id="gl-1", slot_token=slot_tok,
        shim_token_hash=hashlib.sha256(shim_tok.encode("utf-8")).hexdigest(),
    )
    slot_id = rec["slot_id"]
    with pytest.raises(ReservationError) as wrong_role_live:
        auth.authorize("GET", f"/{slot_id}/state", [("X-Slot-Token", shim_tok)])
    assert wrong_role_live.value.status != 410
    auth.finish("gl-1", reason="freed")
    auth._records["gl-1"].ended_at = -100_000.0
    for hdr, route, method in (
        (("X-Slot-Token", slot_tok), f"/{slot_id}/state", "GET"),
        (("X-VNFlight-Shim-Token", shim_tok), f"/{slot_id}/event", "POST"),
    ):
        with pytest.raises(ReservationError) as exc_info:
            auth.authorize(method, route, [hdr])
        assert exc_info.value.status == 410 and exc_info.value.code == "reservation_retired"

    th_err = ss_mod.transport_health({
        "state": "suspended", "reason": "event_journal_unavailable", "journal": {"error": "disk full"},
    })
    assert "disk full" in str(th_err.get("message", ""))
    th_nonblock = ss_mod.transport_health({
        "state": "healthy", "reason": "event_journal_unavailable", "journal": {"error": "disk full"},
    })
    assert "disk full" not in str(th_nonblock.get("message", ""))
    assert ss_mod.shim_payload_error({"type": "narration", "text": "hi", "append_text": "more"}) == (
        "append_text requires an extension identity."
    )
    assert ss_mod.shim_payload_error({"type": "narration", "text": "hi", "_text_follows": True}) is not None
    assert ss_mod.shim_payload_error({"type": "narration", "text": "hi", "_text_follows": 0}) is not None
    assert ss_mod.shim_payload_error({"type": "narration", "text": "hi", "_text_follows": 2.5}) is None
    assert ss_mod.shim_payload_error({"type": "timed_choice_elapsed", "timer_id": "t" * 128, "released": True}) is None
    assert ss_mod.shim_payload_error({"type": "timed_choice_elapsed", "timer_id": "t" * 129, "released": True}) is not None
    assert ss_mod.shim_payload_error({"type": "game_state", "drag_completed_nonce": ""}) is not None
    assert ss_mod.shim_payload_error({"type": "game_state", "drag_completed_nonce": "dn-1"}) is None
    assert ss_mod.shim_payload_error({"type": "game_state", "buttons": [{"screen": None}]}) is not None
    assert ss_mod.shim_payload_error({"type": "game_state", "buttons": [{"tooltip": None, "screen": "hud"}]}) is None


def test_si39_delayed_prior_shim_events_fenced_after_reclaim_and_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_si39").install(monkeypatch)
    try:
        _cl, shim, gs = transport.provision_slot("owned-delayed-source-serial")
        assert gs is not None
        old_inst = shim.shim_instance
        assert shim.push_event({"type": "narration", "text": "row-1", "timeline_serial": 7})[0] == 200
        c_reclaim, _ = transport.dispatch_json(
            "POST", "/slots/assign",
            {
                "game_id": shim.game_id, "game_pid": os.getpid(), "launch_id": shim.launch_id,
                "shim_instance": "new-instance", "replaces": old_inst,
                "shim_protocol_version": SHIM_PROTOCOL_VERSION,
            },
            headers=shim._headers(),
        )
        assert c_reclaim == 200
        shim.shim_instance, shim.source_seq = "new-instance", 0
        assert shim.post_reset({})[0] == 200 and shim.push_event({"type": "mod_loaded", "text": "row-2", "timeline_serial": 0})[0] == 200
        png_1x1 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=="
        for kind in ("narration", "game_state", "game_resumed", "screenshot"):
            stale_ev: dict[str, Any] = {
                "type": kind, "text": "row-99", "reason": "rollback", "timeline_serial": 7,
                "_shim_instance": old_inst, "_source_id": old_inst, "_source_seq": 99,
                "_source_lane": "screenshot" if kind == "screenshot" else "story",
            }
            if kind == "screenshot":
                stale_ev["image"] = png_1x1
            code_st, body_st = transport.dispatch_json("POST", f"/{shim.slot_id}/event", stale_ev, headers=shim._headers())
            assert code_st == 200 and body_st["status"] == "ignored"
        assert gs.get_state()["decision"]["timeline_serial"] == 0
    finally:
        transport.close()

    for bad_ev in (None, 42, [("type", "narration"), ("text", "hi")]):
        with pytest.raises(ValueError, match="Payload must be an object"):
            si.validate_ingest_event(bad_ev)


def test_si39_drag_settle_without_readback_and_unattributed_reset_fence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock

    clock = install_clock(monkeypatch, SimulatedTransportClock(), (*BRIDGE_CLOCK_MODULES, slot_transactions))
    drag_gs = GameState(storage_dir=str(tmp_path / "drag_noreadback"))
    try:
        drag_gs._shim_transport.claim("drag-shim")
        rows = [
            {"id": "drag:Gem", "display_label": "Gem", "screen": "puzzle", "source": "input", "type": "drag", "category": "drags", "control_id": "input:Gem", "operations": ["drag_source"], "binding_revision": 1, "binding_support": "snapshot"},
            {"id": "drag:Socket", "display_label": "Socket", "screen": "puzzle", "source": "input", "type": "drag", "category": "drags", "control_id": "input:Socket", "operations": ["drop_target"], "binding_revision": 1, "binding_support": "snapshot"},
        ]
        drag_gs.push_event({"type": "game_state", "interactions": rows, "_source_id": "drag-shim", "_shim_instance": "drag-shim", "_source_lane": "story", "_source_seq": 1, "timeline_serial": 0})
        cmd = {
            "name": "act", "nonce": "one", "reset_generation": drag_gs.reset_generation,
            "args": {
                "operation": "drag", "decision_kind": "numbered", "decision": drag_gs._decision_binding_locked(),
                "source_selector": "1", "target_selector": "2", "id": rows[0]["id"], "target_id": rows[1]["id"],
                "expected_interaction": interaction_fingerprint(rows[0]),
                "expected_target_interaction": interaction_fingerprint(rows[1]),
            },
        }
        assert drag_gs.submit_command_with_ack(cmd)[0]
        assert drag_gs.consume_command()["nonce"] == "one"
        drag_gs.push_event({
            "type": "command_result", "command": "act", "nonce": "one", "operation": "drag", "resolved_as": "input",
            "interaction_type": "drag", "source_control_id": "input:Gem", "target_control_id": "input:Socket",
            "drag_phase": "completed", "success": True, "execution_pending": False, "input_started": True,
            "press_delivered": True, "movement_observed": True, "release_delivered": True, "gesture_completed": True,
            "execution_applied": True, "retry_safe": False, "_source_id": "drag-shim", "_shim_instance": "drag-shim",
            "_source_lane": "story", "_source_seq": 2, "timeline_serial": 0,
        })
        drag_gs.push_event({"type": "game_state", "interactions": rows, "drag_completed_nonce": "one", "_source_id": "drag-shim", "_shim_instance": "drag-shim", "_source_lane": "story", "_source_seq": 3, "timeline_serial": 0})
        clock.advance(2.0)
        tx = drag_gs.get_action_transaction("one")
        assert tx["transaction_state"] == "settled" and tx["release_delivered"] is True and tx["execution_applied"] is True
        assert tx["readback_status"] == "unavailable" and tx["readback_reason"] == "drag_readback_missing" and "final_position" not in tx
    finally:
        drag_gs._durability.close()
        drag_gs._close_log()


def test_si40_caller_boundary_input_redaction_ingest_gate_and_queue_cancellation(tmp_path: Path) -> None:
    gs = GameState(storage_dir=str(tmp_path / "gs_caller_si40"))
    try:
        gs.set_pending_request({"id": "inp-mask", "type": "input_request", "prompt": "Passphrase?", "masked": True})
        attempt = "c" * 32
        action_payload: dict[str, Any] = {
            "type": "input", "request_id": "inp-mask", "text": "top-secret",
            "instance_id": gs.instance_id, "reset_generation": gs.reset_generation, "attempt_id": attempt,
        }
        ok_sub, msg_sub = gs.submit_action(action_payload)
        assert ok_sub is True and "Input accepted" in msg_sub and gs.pending_action is not None
        minted_nonce = action_payload["input_nonce"]
        assert minted_nonce and gs.consume_action("inp-mask")["input_nonce"] == minted_nonce

        raw_resolved = {
            "type": "input_resolved", "request_id": "inp-mask", "input_nonce": minted_nonce,
            "success": True, "resolved_by": "external", "value": "top-secret",
            "external_link_returned": True, "opened": False, "urls": ["https://private.example/token"],
            "_source_id": "sh-1", "_source_seq": 1,
        }
        assert isinstance(gs.push_event(raw_resolved), int)
        stored_row = [r for r in gs.transcript if r.get("type") == "input_resolved"][-1]
        assert "value" not in stored_row and stored_row["masked"] is True and stored_row["urls"] == ["[masked]"]
        proj_match = gs.get_input_result("inp-mask", attempt)
        assert proj_match["status"] == "resolved" and proj_match["attempt_matches"] is True
        assert proj_match["urls"] == ["[masked]"] and "value" not in proj_match
        proj_other = gs.get_input_result("inp-mask", "d" * 32)
        assert proj_other["attempt_matches"] is False and proj_other["urls"] == ["[masked]"] and "submitted_text" not in proj_other

        counter_before = gs.event_counter
        assert gs.push_event({
            "type": "input_resolved", "request_id": "inp-mask", "input_nonce": minted_nonce,
            "_source_id": "sh-1", "_source_seq": 1,
        }) == counter_before
        assert gs.event_counter == counter_before

        late_frame = {
            "type": "game_state", "interactions": [], "late_delivery": "restart",
            "timeline_serial": 4, "_source_id": "sh-1", "_source_seq": 3,
        }
        assert isinstance(gs.push_event(late_frame), int)
        assert gs._shim_timeline_serial == 4 and gs.current_game_state is not None
        assert "late_delivery" not in gs.current_game_state

        assert gs.submit_command_with_ack({
            "name": "save", "nonce": "sv-queued", "instance_id": gs.instance_id,
            "reset_generation": gs.reset_generation, "args": {"slot": "1-1"},
        })[0]
        assert gs.submit_command_with_ack({
            "name": "load", "nonce": "ld-queued", "instance_id": gs.instance_id,
            "reset_generation": gs.reset_generation, "args": {"slot": "1-2"},
        })[0]
        assert isinstance(gs.push_event({"type": "left_to_title", "_source_id": "sh-1", "_source_seq": 4}), int)
        assert gs.pending_commands == []
        assert gs._recent_command_nonces["sv-queued"]["cancelled_result"]["success"] is False
        assert ("queued_load", "ld-queued") in gs._restoration_invalidations
    finally:
        gs._durability.close()
        gs._close_log()


def test_si41_exception_latch_rewind_dedup_queue_cancel_and_rollback_overlay_delta() -> None:
    # 1. exception_screen_closed resolves only renpy_exception, not transport_error
    gs_an = GameState()
    try:
        for kind in ("renpy_exception", "transport_error"):
            gs_an.push_event({"type": "anomaly", "kind": kind})
            gs_an.push_event({"type": "screen_content", "screens": []})
            assert "_resolved_at" not in gs_an.anomaly_flag
            gs_an.push_event({"type": "exception_screen_closed"})
            assert ("_resolved_at" in gs_an.anomaly_flag) == (kind == "renpy_exception")

        # 2. Completed rewind retry returns retained receipt without requeueing
        rw_cmd = {"name": "rewind", "nonce": "rewind-once", "args": {}}
        assert gs_an.submit_command_with_ack(rw_cmd)[0]
        assert gs_an.consume_command()["nonce"] == "rewind-once"
        gs_an.push_event({"type": "command_result", "command": "rewind", "nonce": "rewind-once", "success": True})
        gs_an.push_event({"type": "game_resumed", "reason": "rollback"})
        ok_rw, _, ack_rw = gs_an.submit_command_with_ack(rw_cmd)
        assert ok_rw and ack_rw["command_result"]["success"] and gs_an.consume_command() is None
    finally:
        gs_an._durability.close()
        gs_an._close_log()

    # 3. Lifecycle boundaries cancel queued commands and admit subsequent commands
    for boundary in ("game_started", "reset"):
        gs_b = GameState()
        try:
            assert gs_b.submit_command({"name": "save", "nonce": "old", "args": {}})[0]
            if boundary == "reset":
                gs_b.reset()
            else:
                gs_b.push_event({"type": boundary})
            rcpts = [e for e in gs_b.get_transcript() if e.get("nonce") == "old"]
            assert len(rcpts) == 1 and rcpts[0]["success"] is False
            assert gs_b.submit_command({"name": "save", "nonce": "new", "args": {}})[0]
            assert gs_b.consume_command()["nonce"] == "new"
        finally:
            gs_b._durability.close()
            gs_b._close_log()

    # 4. Rollback repeated terminal overlay answer is emitted as a fresh delta occurrence
    for contributors in (True, False):
        gs_ov = GameState()
        try:
            def _scr(rows: list[str], _c: bool = contributors) -> dict[str, Any]:
                ev: dict[str, Any] = {"type": "screen_content", "overlay_texts": rows, "overlay_screens": ["terminal"]}
                if _c:
                    ev.update(overlay_texts_by_screen={"terminal": rows}, overlay_generations={"terminal": "1"})
                return ev

            gs_ov.push_event(_scr(["PROMPT", "ANSWER"]))
            gs_ov.push_event({"type": "game_resumed", "reason": "rollback"})
            gs_ov.push_event(_scr(["PROMPT"]))
            assert gs_ov.transcript[-1]["passive_overlay_delta"] == []
            gs_ov.push_event({"type": "narration", "text": "Question again"})
            q_seq = gs_ov.transcript[-1]["_seq"]
            gs_ov.push_event(_scr(["PROMPT", "ANSWER"]))
            assert gs_ov.transcript[-1]["passive_overlay_delta"] == ["ANSWER"]
            assert gs_ov.transcript[-1]["passive_overlay_row_seqs"][-1] > q_seq
        finally:
            gs_ov._durability.close()
            gs_ov._close_log()

# ---- Title nested contexts, title hold retention across store resets, and late-delivery attribution ----

def _si_title_context_detect_harness(events: list[Any]):
    from shim_loader import load_shim_functions
    from types import SimpleNamespace as NS
    import time as time_mod
    import traceback

    clock = [100.0]
    renpy = NS(
        store=NS(main_menu=True, gui=None),
        exports=NS(get_screen=lambda _n, layer=None: None, current_interact_type=lambda: "say"),
        context=lambda: NS(_menu=True),
        loadsave=NS(list_slots=lambda: []),
    )
    runtime = NS(
        _vnf_last_context="main_menu", _vnf_last_context_time=0.0, _vnf_last_save_permission=None,
        _vnf_gameplay_seen=False, _vnf_story_observed=0, _vnf_agent_title_return=False,
        adapter_ending_events=False, _vnf_auto_advance_active=False,
    )
    ns = load_shim_functions(
        "_vnf_detect_context", "_vnf_is_generic_game_menu_showing",
        namespace=dict(
            renpy=renpy, _vnf_runtime=runtime,
            vnf_player=NS(enabled=True, debug=True, auto_advance_on_start=True),
            _vnf_clock=lambda: clock[0], _vnf_in_replay=lambda: False, _vnf_in_engine_startup=lambda: False,
            _vnf_rewind_refusal_reason=lambda: ("x", "y"), _vnf_capture_inventory_stats=lambda: (None, None),
            _vnf_save_permission_prompt=lambda: None, _vnf_get_showing_screens=lambda: [],
            _vnf_client=NS(push_event=events.append), _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_time_module=time_mod, _vnf_log=lambda *_a: None,
            _vnf_enable_auto_advance=lambda: events.append("auto_advance_enabled"),
            _VNF_CONTROL_EXCEPTIONS=(), _vnf_tb_module=traceback,
        ),
    )
    return ns, runtime, clock


def test_si_title_gamestate_push_load_shim() -> None:
    from vnflight.bridge import GameState

    gs = GameState()
    try:
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "context", "context": "in_game"})
        gs.push_event({"type": "narration", "text": "The end."})
        gs.push_event({"type": "context", "context": "main_menu"})
        gs.push_event({"type": "left_to_title"})
        events: list[Any] = []
        ns, runtime, clock = _si_title_context_detect_harness(events)
        ns["_vnf_detect_context"]()
        shim_ctx = [e for e in events if isinstance(e, dict) and e.get("type") == "context"]
        for e in shim_ctx:
            gs.push_event(e)
        assert [e["context"] for e in shim_ctx] == ["main_menu"]
        assert gs._title_hold is True and gs.status != "ended"
        del events[:]
        title_screen = SimpleNamespace(screen_name=("main_menu",))
        ns["renpy"].exports.get_screen = lambda name, layer=None: title_screen if name == "main_menu" else None
        clock[0] += 1
        runtime._vnf_last_context_time = None
        ns["_vnf_detect_context"]()
        for e in events:
            if isinstance(e, dict):
                gs.push_event(e)
        assert [e.get("context") for e in events if isinstance(e, dict) and e.get("type") == "context"] == ["main_menu"]
        assert not [e for e in events if isinstance(e, dict) and e.get("type") in ("ending", "left_to_title")]
        assert gs._title_hold is True
    finally:
        gs._durability.close()
        gs._close_log()


def test_si_title_gamestate_push_classify_lifecycle() -> None:
    from vnflight.bridge import GameState
    from vnflight.lifecycle import classify_lifecycle

    gs2 = GameState()
    try:
        gs2.push_event({"type": "context", "context": "main_menu", "title_context": "nested", "available_commands": ["quit"]})
        gs2.push_event({"type": "dialogue", "character": None, "text": "This game contains...", "_seq": 3})
        gs2.push_event({"type": "screen_content", "texts": [], "buttons": [], "screens": [], "main_menu": True, "title_showing": False})
        lifecycle = classify_lifecycle(gs2.get_state())
        assert lifecycle["context"] != "main_menu" and lifecycle.get("effective_status") != "menu"
        assert gs2._at_menu_screen_locked() is True
    finally:
        gs2._durability.close()
        gs2._close_log()


def test_si_title_disclaimer_stats_hold_and_screen_text_rendering() -> None:
    from vnflight.bridge import GameState
    from vnflight.format import build_state_data, format_state_text

    gs1 = GameState()
    try:
        gs1.push_event({"type": "dialogue", "character": None, "text": "Content warning.", "main_menu_context": True})
        gs1.set_pending_request({"type": "choice_request", "id": "age", "choices": ["18+", "Leave"], "main_menu_context": True})
        gs1.push_event({"type": "context", "context": "main_menu", "available_commands": ["start"]})
        assert gs1.status != "ended" and gs1.end_reason is None and gs1.get_state()["gameplay_seen"] is False
    finally:
        gs1._durability.close()
        gs1._close_log()

    gs2 = GameState()
    try:
        gs2.push_event({"type": "context", "context": "in_game"})
        gs2.push_event({"type": "dialogue", "character": "A", "text": "The end."})
        gs2.push_event({"type": "stats_update", "stats": {"gold": 950}})
        gs2.push_event({"type": "screen_content", "texts": [], "buttons": [], "screens": [], "main_menu": True, "title_showing": False})
        gs2.push_event({"type": "stats_update", "stats": {"gold": 0}})
        gs2.push_event({"type": "context", "context": "main_menu"})
        gs2.push_event({"type": "left_to_title"})
        assert gs2._title_hold is True and gs2._live_progress["stats"] == {"gold": 950}
    finally:
        gs2._durability.close()
        gs2._close_log()

    gs3 = GameState()
    try:
        gs3.push_event({"type": "context", "context": "main_menu", "title_context": "nested", "available_commands": ["quit"]})
        gs3.push_event({
            "type": "screen_content",
            "screens": ["age_gate"],
            "main_menu": True,
            "title_showing": False,
            "texts": ["You must be 18 or older to play. Are you?"],
            "buttons": [
                {"label": "Yes", "id": "age_gate:Yes", "screen": "age_gate", "actions": ["Return"]},
                {"label": "No", "id": "age_gate:No", "screen": "age_gate", "actions": ["Return"]},
            ],
        })
        assert "You must be 18 or older" in str(format_state_text(build_state_data(gs3.get_state())))
    finally:
        gs3._durability.close()
        gs3._close_log()


def test_si_title_side_requests_keep_title_hold_and_fresh_gameplay_clears_it() -> None:
    from vnflight.bridge import GameState

    gs1 = GameState()
    try:
        gs1.push_event({"type": "context", "context": "in_game"})
        gs1.push_event({"type": "dialogue", "character": "A", "text": "The end."})
        gs1.push_event({"type": "left_to_title"})
        gs1.set_pending_request({"type": "choice_request", "id": "extras", "choices": ["Gallery", "Back"], "main_menu_context": True})
        assert gs1._title_hold is True and gs1.get_state()["gameplay_seen"] is False
        gs1.push_event({"type": "choice_resolved", "request_id": "extras", "choice": "Back"})
        assert gs1._title_hold is True and gs1.status != "ended"
    finally:
        gs1._durability.close()
        gs1._close_log()

    gs2 = GameState()
    try:
        gs2.push_event({"type": "game_started"})
        gs2.push_event({"type": "context", "context": "in_game"})
        gs2.push_event({"type": "dialogue", "character": None, "text": "Previous run finished."})
        gs2.push_event({"type": "left_to_title"})
        gs2.push_event({"type": "game_started"})
        gs2.push_event({"type": "context", "context": "main_menu", "title_context": "nested"})
        assert gs2._title_hold
        gs2.push_event({"type": "dialogue", "character": None, "text": "Choose a chapter.", "main_menu_context": True})
        assert gs2._title_hold
        gs2.push_event({"type": "dialogue", "character": None, "text": "The new run begins.", "main_menu_context": False})
        state = gs2.get_state()
        assert state["status"] == "running" and gs2._title_hold is False
        assert [row["type"] for row in state["transcript"]][-2:] == ["gameplay_confirmed", "dialogue"]
    finally:
        gs2._durability.close()
        gs2._close_log()


def test_si_in_order_resend_is_attributed_while_overtaken_row_is_marked_late() -> None:
    from vnflight.bridge import GameState
    from vnflight.format import build_wait_data, format_wait_text

    def _inv(seq: int, hint: str | None = "connection") -> dict[str, Any]:
        row: dict[str, Any] = dict(
            type="inventory_update",
            inventory=["Bone Ring", "Rope"],
            changed=["Bone Ring"],
            removed=[],
            _source_id="shim",
            _source_seq=seq,
        )
        if hint:
            row["late_delivery"] = hint
        return row

    gs1 = GameState()
    try:
        gs1.push_event(dict(type="narration", text="Before", _source_id="shim", _source_seq=1))
        gs1.set_pending_request(dict(type="choice_request", id="menu", choices=["A", "B"]))
        assert gs1.submit_command_with_ack(dict(name="act", nonce="act", reset_generation=gs1.reset_generation, args={"index": 1}))[0]
        assert gs1.consume_command()["nonce"] == "act"
        record1 = gs1._act_transactions["act"]
        gs1.push_event(_inv(2))
        row1 = next(e for e in gs1.transcript if e.get("type") == "inventory_update")
        assert "late_delivery" not in row1
        assert [e.get("type") for e in record1.get("events", []) if e.get("type") == "inventory_update"] == ["inventory_update"]
        assert "arrived late" not in str(format_wait_text(build_wait_data([row1])))
    finally:
        gs1._durability.close()
        gs1._close_log()

    gs2 = GameState()
    try:
        gs2.push_event(dict(type="narration", text="Before", _source_id="shim", _source_seq=1))
        gs2.set_pending_request(dict(type="choice_request", id="menu", choices=["A", "B"]))
        assert gs2.submit_command_with_ack(dict(name="act", nonce="act", reset_generation=gs2.reset_generation, args={"index": 1}))[0]
        assert gs2.consume_command()["nonce"] == "act"
        record2 = gs2._act_transactions["act"]
        gs2.push_event(dict(type="narration", text="You open the gate.", _source_id="shim", _source_seq=9))
        gs2.push_event(_inv(3, hint=None))
        gs2.push_event(
            dict(type="inventory_update", inventory=["Rope", "Coin"], changed=["Coin"], removed=[], _source_id="shim", _source_seq=10)
        )
        late = next(e for e in gs2.transcript if e.get("_source_seq") == 3)
        assert late["late_delivery"] == "connection" and "action_id" not in late
        attributed = [e for e in record2.get("events", []) if e.get("type") == "inventory_update"]
        assert [e.get("_source_seq") for e in attributed] == [10]
    finally:
        gs2._durability.close()
        gs2._close_log()

# ---- Restored boundary precision contracts for frame readback, queued set preservation, and overlay resume ----

def test_si_frame_readback_missing_slider_and_drag_floor_boundaries() -> None:
    s = _slot(shim_instance="sh1", _shim_timeline_serial=2, reset_generation=1)
    assert si.apply_frame_readback(s, None, {}, now_mono=1.0) is None

    drag_rec = {
        "action_nonce": "dn1", "operation": "drag", "transaction_state": "applied",
        "gesture_completed": True, "release_delivered": True, "drag_render_pending": True,
        "drag_render_floor": ("sh1", 4, 2), "reset_generation": 1,
        "source_control_id": "input:src", "target_control_id": "input:dst", "final_position": [1, 2],
    }
    drag_frame = {
        "type": "game_state", "drag_completed_nonce": "dn1", "_shim_instance": "sh1",
        "_source_id": "sh1", "_source_seq": 4, "_source_lane": "story", "timeline_serial": 2,
    }
    assert si.apply_frame_readback(s, drag_rec, drag_frame, now_mono=1.0) is None
    drag_miss = si.apply_frame_readback(s, drag_rec, dict(drag_frame, _source_seq=5), now_mono=1.0)
    assert drag_miss is not None
    assert drag_miss["readback_status"] == "unavailable" and drag_miss["readback_reason"] == "drag_readback_missing"
    assert "final_position" not in drag_miss

    slider_rec = {
        "action_nonce": "an1", "operation": "adjust", "control_id": "vol",
        "transaction_state": "applied", "click_render_pending": True,
        "click_render_floor": ("sh1", 4, 2), "reset_generation": 1,
        "interaction_type": "slider", "observed_value": 0.5,
    }
    slider_frame = {
        "type": "game_state", "click_completed_nonce": "an1", "_shim_instance": "sh1",
        "_source_id": "sh1", "_source_seq": 4, "_source_lane": "story", "timeline_serial": 2,
    }
    assert si.apply_frame_readback(s, slider_rec, slider_frame, now_mono=1.0) is None
    slider_miss = si.apply_frame_readback(s, slider_rec, dict(slider_frame, _source_seq=5), now_mono=1.0)
    assert slider_miss is not None
    assert slider_miss["readback_status"] == "unavailable"
    assert slider_miss["readback_reason"] == "adjustment_readback_missing"
    assert "observed_value" not in slider_miss


def test_si_game_started_preserves_queued_set_and_auto_advance_commands() -> None:
    set_cmd = {"name": "set", "nonce": "s1"}
    aa_on = {"name": "auto_advance_on", "nonce": "a1"}
    aa_off = {"name": "auto_advance_off", "nonce": "a2"}
    save_cmd = {"name": "save", "nonce": "sv"}
    slot = _slot(pending_commands=[set_cmd, aa_on, aa_off, save_cmd])
    receipts = si.cancel_queued_commands(slot, "game_started")
    assert [r["nonce"] for r in receipts] == ["sv"]
    assert slot.pending_commands == [set_cmd, aa_on, aa_off]

    # Reset cancels queued set commands as well
    slot_rst = _slot(pending_commands=[dict(set_cmd), dict(save_cmd)])
    rst_receipts = si.cancel_queued_commands(slot_rst, "reset")
    assert {r["nonce"] for r in rst_receipts} == {"s1", "sv"}
    assert slot_rst.pending_commands == []


def test_si_progress_sample_currency_timer_keys_and_overlay_resume_conjuncts() -> None:
    s_prog = _slot(_shim_timeline_serial=2, _progress_positions={"stats": {"_source_id": "s1", "_source_seq": 1}})
    assert si.progress_sample_current(s_prog, {"timeline_serial": 1}, "stats") is False
    assert si.progress_sample_current(s_prog, {"late_delivery": "connection", "_source_id": "s2"}, "stats") is False
    assert si.progress_sample_current(
        s_prog, {"late_delivery": "connection", "_source_id": "s1", "_source_seq": 2}, "stats"
    ) is True

    t_row = {"screen": "_timed_choice", "id": "tm-1", "label": "Wait"}
    assert si.early_timer_key({"interaction_owner": None, "timeline_serial": 1, "interactions": [t_row]}) is None
    assert si.early_timer_key({"interaction_owner": "ow", "timeline_serial": None, "interactions": [t_row]}) is None
    assert si.choice_resolution_for_logical_id(None, {None: {"resolution": {"x": 1}}}) is None  # type: ignore[dict-item]
    assert si.choice_resolution_for_logical_id("", {"": {"resolution": {"x": 1}}}) is None

    rbs, gens, seqs = {"d1": ("1",), "keep": ("2",), "d2": ("3",)}, {"d1": "g", "keep": "g", "d2": "g"}, {"d1": (1,), "keep": (2,), "d2": (3,)}
    si._prune_contributors_in_place(rbs, gens, seqs, {"keep"})
    assert set(rbs) == {"keep"} and set(gens) == {"keep"} and set(seqs) == {"keep"}

    s_fs = _slot(
        _passive_overlay_resume_pending=True,
        _passive_overlay_resume_first_snapshot=True,
        _passive_overlay_resume_rows_by_screen={"vis": ("v1",), "hid_g": ("h1",), "hid_ng": ("h2",)},
        _passive_overlay_resume_generations={"hid_g": "gh"},
    )
    si.prepare_screen_content(
        s_fs,
        {
            "_seq": 3, "overlay_screens": ["vis"], "overlay_retained_screens": ["hid_g", "hid_ng"],
            "overlay_texts": ["v1"], "overlay_texts_by_screen": {"vis": ["v1"]},
        },
    )
    assert s_fs._passive_overlay_resume_first_snapshot is False
    assert s_fs._passive_overlay_resume_generations == {"hid_g": "gh"}

def test_si_overlay_delta_multi_contributor_legacy_and_modal_retention_edges() -> None:
    s_multi = _slot(
        _passive_overlay_rows=("a1", "a2", "b1", "c1", "d1"),
        _passive_overlay_rows_by_screen={"t1": ("a1", "a2"), "t2": ("b1",), "t3": ("c1",), "t4": ("d1",)},
        _passive_overlay_generations={"t1": "g1", "t2": "g2", "t4": "g4"},
        _passive_overlay_row_seqs_by_screen={"t1": (1, 2), "t2": (3,), "t3": (4,), "t4": (5,)},
    )
    ev_multi: dict[str, Any] = {
        "_seq": 10, "overlay_screens": ["t1", "t2", "t3", "t4"], "overlay_retained_screens": ["t2"],
        "overlay_texts": ["a1", "c1", "d1", "d2"],
        "overlay_texts_by_screen": {"t1": ["a1"], "t2": [], "t3": ["c1"], "t4": ["d1", "d2"]},
        "overlay_generations": {"t1": "g1", "t2": "g2", "t4": "g4"},
    }
    si.prepare_screen_content(s_multi, ev_multi)
    assert ev_multi["passive_overlay_delta"] == ["c1", "d2"]
    assert s_multi._passive_overlay_rows_by_screen["t2"] == ("b1",)

    s_leg = _slot(_passive_overlay_generations={"only_gen": "g1"})
    ev_leg1: dict[str, Any] = {"_seq": 11, "overlay_texts": ["leg-a"]}
    si.prepare_screen_content(s_leg, ev_leg1)
    assert ev_leg1["passive_overlay_delta"] == ["leg-a"] and s_leg._passive_overlay_generations == {}
    ev_leg2: dict[str, Any] = {"_seq": 12, "overlay_texts": ["leg-b"]}
    si.prepare_screen_content(s_leg, ev_leg2)
    assert ev_leg2["passive_overlay_delta"] == ["leg-b"]

    s_act1 = _slot(
        _passive_overlay_signature=("sig",), _passive_overlay_rows=("r1",), _passive_overlay_generations={"vp": "g1"},
        _passive_overlay_resume_pending=True, _passive_overlay_resume_first_snapshot=True,
        _passive_overlay_resume_rows_by_screen={"ret": ("x",)},
    )
    si.prepare_screen_content(s_act1, {"_seq": 14, "overlay_active": True, "overlay_screens": ["vp", "mod"], "active_overlays": ["mod"], "overlay_retained_screens": ["ret"]})
    assert s_act1._passive_overlay_signature == ("sig",) and s_act1._passive_overlay_resume_first_snapshot is True

    s_act2 = _slot(
        _passive_overlay_signature=("sig",), _passive_overlay_rows=("r1",), _passive_overlay_generations={"vp": "g1"},
        _passive_overlay_resume_pending=True, _passive_overlay_resume_first_snapshot=True,
        _passive_overlay_resume_rows_by_screen={"ret": ("x",)},
    )
    si.prepare_screen_content(s_act2, {"_seq": 15, "overlay_active": True, "overlay_screens": ["mod"], "active_overlays": ["mod"], "overlay_retained_screens": ["ret"]})
    assert s_act2._passive_overlay_signature is None and s_act2._passive_overlay_resume_first_snapshot is False

    si.validate_restoration_event({"type": "game_resumed", "restore_id": "r" * 256})
    with pytest.raises(ValueError, match="requires screen_content"):
        si.validate_ingest_event({"type": "load_ready", "restore_id": "r1"})
    sup_v = si.project_command_result_view({"type": "command_result", "command": "back", "success": True, "screen_content": {}}, presentation_current=True, decision_live=False)
    assert sup_v["presentation_superseded"] is True and "screen_content" not in sup_v


def test_si_retained_command_result_and_ingest_gate_drag_and_command_conjuncts() -> None:
    s_rc1 = _slot(
        _delivered_command_result_nonces=OrderedDict([("n1", {"command": "save", "nonce": "n1", "execution_pending": True, "v": 1})]),
        transcript=[{"type": "command_result", "command": "save", "nonce": "n1", "execution_pending": False, "v": 2}],
    )
    assert si.decide_retained_command_result(s_rc1, "n1")["v"] == 2
    s_rc2 = _slot(
        transcript=[
            {"type": "command_result", "command": "save", "nonce": "n1", "execution_pending": True, "v": "older"},
            {"type": "command_result", "command": "save", "nonce": "n1", "execution_pending": True, "v": "newer"},
        ]
    )
    assert si.decide_retained_command_result(s_rc2, "n1")["v"] == "newer"

    s_pred = _slot(_active_action_nonce=None, current_game_state={"_source_id": "s1", "_source_seq": 2})
    assert si.decide_event_ingest_gate(s_pred, {"type": "game_state", "_source_id": "s1", "_source_seq": 1})[0] is False

    drag_base = {
        "type": "command_result", "command": "act", "nonce": "drag-1",
        "operation": "drag", "resolved_as": "input", "interaction_type": "drag",
        "source_control_id": "input:s", "target_control_id": "input:t",
        "drag_phase": "completed", "drag_mode": "control_to_control",
        "_source_id": "sh-1", "_shim_instance": "sh-1", "_source_lane": "story", "_source_seq": 9, "timeline_serial": 3,
    }
    drag_rec = {"operation": "drag", "source_control_id": "input:s", "target_control_id": "input:t"}
    s_unc = _slot(_act_transactions=OrderedDict([("drag-1", {**drag_rec, "outcome_unconfirmed": True})]))
    assert si.decide_event_ingest_gate(s_unc, {**drag_base, "_shim_instance": "other"})[0] is True
    s_live_d = _slot(_act_transactions=OrderedDict([("drag-1", dict(drag_rec))]))
    for bad_drag in ({"_source_id": "other"}, {"_shim_instance": "other", "_source_id": "other"}, {"_source_lane": "request"}, {"_source_seq": "bad"}):
        assert si.decide_event_ingest_gate(s_live_d, {**drag_base, **bad_drag})[0] is False

    s_ded = _slot(
        _delivered_command_result_nonces=OrderedDict([
            ("pend-1", {"type": "command_result", "command": "save", "nonce": "pend-1", "execution_pending": True}),
            ("sv1", {"type": "command_result", "command": "save", "nonce": "sv1", "command_retired": True, "outcome_unconfirmed": True, "reason": "other", "mutation_may_have_applied": True}),
        ]),
    )
    assert si.decide_event_ingest_gate(s_ded, {"type": "command_result", "command": "save", "nonce": "pend-1", "execution_pending": True})[0] is False
    assert si.decide_event_ingest_gate(s_ded, {"type": "command_result", "command": "quit", "nonce": "pend-1", "execution_pending": False})[0] is False
    assert si.decide_event_ingest_gate(s_ded, {"type": "command_result", "command": "save", "nonce": "sv1", "command_retired": True})[0] is False
    assert si.decide_event_ingest_gate(s_ded, {"type": "command_result", "command": "save", "nonce": "sv1", "success": True})[0] is False


def test_si_progress_menu_nested_request_and_readback_callback_edges() -> None:
    assert si.capture_live_progress(_slot(), {"type": "stats_update", "stats": None}) is False
    assert si.capture_live_progress(_slot(), {"type": "stats_update", "stats": {"hp": 1}, "replay": True}) is False
    assert si.capture_live_progress(_slot(), {"type": "stats_update", "stats": {"hp": 1}, "replay": 1}) is True

    s_nc = _slot(_live_progress={"stats": {"stale": 1}}, _live_progress_current=False, current_game_state={"_source_id": "s1", "_source_seq": 1}, current_inventory=["a"])
    assert si.capture_live_progress(s_nc, {"type": "game_state", "inventory": ["a"], "_source_id": "s1", "_source_seq": 3}) is True
    assert "stats" not in (s_nc._live_progress or {}) and s_nc.inventory_version == 0

    assert si.project_effective_game_state(_slot(current_game_state={"interactions": []}, _live_progress={"stats": {"hp": 1}}, _live_progress_current=True, current_context={"context": "main_menu"}))["stats"] is None
    assert "progress_frozen" not in si.project_effective_game_state(_slot(current_game_state={"interactions": []}, _title_hold=True, _live_progress={}, _live_progress_current=True))
    assert si.find_post_render_choice_update({"choice_request_id": "", "full_items": []}, [{"type": "choice_request", "id": ""}]) is None
    upd = si.find_post_render_choice_update({"choice_request_id": "c1", "full_items": []}, [{"type": "choice_request", "id": "c1"}])
    assert upd is not None and upd[1]["_pre_render_had_items"] is False

    t_row = {"screen": "_timed_choice", "id": "tm-1", "label": "Wait"}
    fr = {"_seq": 5, "interaction_owner": "ow", "timeline_serial": 1, "interactions": [t_row]}
    key = si.early_timer_key(fr)
    reqs = {"c1": {"request": {"id": "c1", "type": "choice_request", "logical_request_id": "c1", "early_timer_key": key}, "resolution": {"type": "choice_resolved"}}}
    s_rm = _slot(current_game_state=dict(fr), pending_request={"id": "c2", "type": "choice_request"}, requests_by_id=reqs)
    assert si.retire_menu_controls(s_rm, retired=[reqs["c1"]["request"]]) is not None

    ev_same_in: dict[str, Any] = {"pending_request": {"id": "in1", "type": "input_request"}}
    assert si.retire_nested_request(_slot(pending_request={"id": "in1", "type": "input_request"}, _input_results=OrderedDict([("in1", {"status": "resolved"})])), ev_same_in) is False
    assert ev_same_in["pending_request"] is None
    ev_gs_only: dict[str, Any] = {"pending_request": None, "game_state": {"choice_request_id": "c1"}}
    assert si.retire_nested_request(_slot(pending_request={"id": "c2", "type": "choice_request"}, requests_by_id=reqs), ev_gs_only) is True
    assert si.decide_ending_request(_slot(requests_by_id={"i1": {"request": {"id": "i1", "type": "input_request"}, "resolution": None}}), {"type": "choice_resolved", "request_id": "i1"}) is None


def test_si_drag_readback_preservation_load_receipt_and_row_window_edges() -> None:
    s = _slot(shim_instance="sh1", _shim_timeline_serial=2, reset_generation=1)
    cb1 = {"name": "dragging", "status": "returned", "source_control_ids": ["input:src"], "return_value": {"type": "none"}}
    cb2 = {"name": "dropped", "status": "returned", "source_control_ids": ["input:src"], "return_value": {"type": "none"}}
    drag_rec = {
        "action_nonce": "dn1", "operation": "drag", "transaction_state": "applied",
        "gesture_completed": True, "release_delivered": True, "drag_render_pending": True,
        "drag_render_floor": ("sh1", 4, 2), "reset_generation": 1,
        "source_control_id": "input:src", "target_control_id": "input:dst",
        "computed_target_status": "observed", "computed_target_control_id": "input:dst",
        "callback_observations": [cb1], "callback_observation_status": "complete", "final_position": [5, 5],
    }
    ur_unav = si.apply_frame_readback(
        s, drag_rec,
        {
            "type": "game_state", "drag_completed_nonce": "dn1", "_shim_instance": "sh1", "_source_id": "sh1", "_source_seq": 5,
            "_source_lane": "story", "timeline_serial": 2,
            "drag_readback": {"source_control_id": "input:src", "target_control_id": "input:dst", "readback_status": "unavailable", "readback_reason": "gone", "computed_target_status": "none", "callback_observations": [], "callback_observation_status": "unavailable"},
        },
        now_mono=2.0,
    )
    assert ur_unav is not None and "final_position" not in ur_unav and ur_unav["computed_target_control_id"] == "input:dst" and ur_unav["callback_observations"] == [cb1]
    ur_mm = si.apply_frame_readback(
        s, drag_rec,
        {
            "type": "game_state", "drag_completed_nonce": "dn1", "_shim_instance": "sh1", "_source_id": "sh1", "_source_seq": 5,
            "_source_lane": "story", "timeline_serial": 2,
            "drag_readback": {"source_control_id": "input:src", "target_control_id": "input:dst", "final_position": [1, 1], "coordinate_space": "draggroup_local", "readback_status": "observed", "callback_observations": [cb2], "callback_observation_status": "complete"},
        },
        now_mono=2.0,
    )
    assert ur_mm is not None and ur_mm["callback_observations"] == [cb1]

    s_lr = _slot(_restoration_invalidations=OrderedDict([(("queued_load", "ln1"), {"dispatch_started": True})]))
    si.remember_load_receipt(s_lr, {"command": "load", "nonce": "ln1", "restore_id": "r1", "success": True, "execution_pending": True, "_seq": 1})
    assert ("queued_load", "ln1") in s_lr._restoration_invalidations
    s_lr2 = _slot()
    si.remember_load_receipt(s_lr2, {"command": "load", "nonce": "n1", "restore_id": "r1", "success": True, "_seq": 1, "slot": ""})
    assert "slot" not in s_lr2._load_applied_receipts["r1"]

    assert si.compute_final_story_rows([{"type": "other", "_seq": 9}, {"type": "dialogue", "_seq": 4}], decision_types=frozenset(), story_types=frozenset({"dialogue"}), max_carried=2)[0] == 4
    assert si.compute_final_story_rows([{"type": "other", "_seq": 2}, {"type": "dialogue", "_seq": 5}, {"type": "dialogue", "_seq": 6}], decision_types=frozenset(), story_types=frozenset({"dialogue"}), max_carried=2)[0] == 2
    assert si.compute_excess_request_keys(["p", "a", "b", "c"], max_req=2, pending_id="p") == ("a", "b")


def test_si_input_outcomes_request_kind_transport_status_and_truncation_edges() -> None:
    assert si.submit_input(_slot(), {"request_id": ""}, minted_nonce="n1", now_wall=1.0)[0] is False
    assert si.submit_input(_slot(), {"request_id": 123}, minted_nonce="n1", now_wall=1.0)[0] is False
    assert si.record_input_outcome(_slot(_input_results=OrderedDict([("r1", {"status": "resolved", "input_nonce": "n1"})])), {"request_id": "r1", "success": True, "value": "v", "input_nonce": "n1"}) is False
    assert si.record_input_outcome(_slot(_input_results=OrderedDict([("r1", {"status": "pending", "input_nonce": "n1"})])), {"request_id": "r1", "success": True, "value": "v", "input_nonce": "wrong", "resolved_by": "user"}) is False

    s_pub = _slot(_input_results=OrderedDict([("r1", {"request_id": "r1", "status": "pending", "input_nonce": "n1", "masked": False})]))
    assert si.record_input_outcome(
        s_pub,
        {"request_id": "r1", "success": True, "value": "v", "input_nonce": "n1", "external_link_returned": True, "urls": ["https://a"], "outcome_unconfirmed": False, "ended_while_typing": False, "text_altered": True, "screen_open": False},
    ) is True
    rec_pub = s_pub._input_results["r1"]
    assert "outcome_unconfirmed" not in rec_pub and "ended_while_typing" not in rec_pub and "text_altered" not in rec_pub and "screen_open" not in rec_pub

    s_mflags = _slot(_input_results=OrderedDict([("r1", {"request_id": "r1", "status": "pending", "input_nonce": "n1", "masked": True, "attempt_id": ""})]))
    assert si.project_input_result_response(s_mflags, "r1", "")["attempt_matches"] is False
    assert si.record_input_outcome(s_mflags, {"request_id": "r1", "success": True, "value": "v", "input_nonce": "n1", "ended_while_typing": True, "screen_open": True, "external_link_returned": True, "urls": ["u"], "outcome_unconfirmed": True}) is True
    rm = s_mflags._input_results["r1"]
    assert rm["masked"] is True and rm["ended_while_typing"] is True and rm["next_step"] == "" and rm["outcome_unconfirmed"] is True

    s_rk = _slot(
        _generation_fence=SimpleNamespace(source={"_shim_instance": "sh1", "_source_id": "sh1", "_source_seq": 1, "_source_lane": "story"}, load_event={}, record={"reset_request_id": None}),
        _act_transactions=OrderedDict([("a1", {})]), _offloaded_transaction_nonces=OrderedDict([("ao", None)]),
        _input_results=OrderedDict([("in1", {})]), _seen_restorations=OrderedDict([("rs", None)]),
        _delivered_source_events=OrderedDict([(("sh1", 9), None)]),
    )
    assert si.classify_slot_request_kind(s_rk, "/reset", {"_shim_instance": "sh1", "_source_id": "sh1", "_source_seq": 2, "_source_lane": "story"}) == "mutation"
    assert si.classify_slot_request_kind(s_rk, "/command", {"name": "act", "nonce": 123}) == "mutation"
    assert si.classify_slot_request_kind(s_rk, "/act", {"type": "input", "request_id": 123}) == "mutation"
    assert si.classify_slot_request_kind(s_rk, "/event", {"type": "game_resumed", "restore_id": "rs"}) == "replay"
    assert si.classify_slot_request_kind(s_rk, "/event", {"_source_id": 123, "_source_seq": 9}) == "mutation"

    st_w9 = si.project_transport_status(_slot(durability_status=lambda: {"pending": True, "error": None, "age": 9.9}), now_mono=10.0)
    assert st_w9["state"] == "healthy"
    st_w10 = si.project_transport_status(_slot(durability_status=lambda: {"pending": True, "error": None, "age": 10.0}), now_mono=10.0)
    assert st_w10["state"] == "degraded" and st_w10["retryable"] is True
    assert si.decide_retry_transport(_slot(transport={"state": "suspended", "suspension_id": "s1", "retryable": False}), "s1", now_mono=1.0)["success"] is False

    evs4 = [{"_seq": 1, "t": "a" * 20}, {"_seq": 2, "t": "b" * 20}, {"_seq": 3, "t": "c"}, {"_seq": 4, "t": "d"}]
    st4 = {"transcript": list(evs4), "transcript_floor": 1, "transcript_floor_reason": "trim"}
    si.truncate_state_transcript_response(st4, evs4, since=0, max_bytes=45)
    assert st4["transcript_truncated"] == 2 and [e["_seq"] for e in st4["transcript"]] == [3, 4]
    arch = si.project_archived_state_response({"slot_id": 1})
    assert arch["has_pending_action"] is False and arch["has_pending_command"] is False and arch["pending_command_count"] == 0
def test_si_input_result_availability_and_story_entry_retirement_matrix() -> None:
    s_avail = _slot(_slot_phase=SlotLifecycle.OPEN, pending_request={"id": "r1", "type": "input_request"})
    avail = si.project_input_result_response(s_avail, "r1", None)
    assert avail["status"] == "available"
    assert avail["success"] is False
    assert "reservation_ended" not in avail

    for ov in (
        {"_slot_phase": SlotLifecycle.CLOSED},
        {"restoration": {"restore_id": "x", "ready": False}},
        {"pending_request": None},
        {"pending_request": {"id": "r2", "type": "input_request"}},
        {"pending_request": {"id": "r1", "type": "choice_request"}},
    ):
        s_u = _slot(**{"_slot_phase": SlotLifecycle.OPEN, "pending_request": {"id": "r1", "type": "input_request"}, **ov})
        assert si.project_input_result_response(s_u, "r1", None)["status"] == "unknown"

    s_unm = _slot(_input_results=OrderedDict([("r1", {"request_id": "r1", "status": "resolved", "masked": False, "input_nonce": "n1", "instance_id": "i1", "reset_generation": 1})]))
    assert "attempt_matches" not in si.project_input_result_response(s_unm, "r1", "a" * 32)
    s_mna = _slot(_input_results=OrderedDict([("r1", {"request_id": "r1", "status": "pending", "masked": True, "input_nonce": "n1", "attempt_id": "a" * 32, "instance_id": "i1", "reset_generation": 1})]))
    assert si.project_input_result_response(s_mna, "r1", None)["attempt_matches"] is False

    for r_arg, ev_arg, pa_arg, req_map in (
        ({"initial_request_id": "c1"}, {"resolved_as": "choice", "story_entry": True}, None, {}),
        ({"initial_request_id": "c1"}, {"resolved_as": "button"}, None, {}),
        ({}, {"resolved_as": "button", "_story_entry": True}, None, {}),
        ({"initial_request_id": "c1"}, {"resolved_as": "button", "_story_entry": True}, None, {"c1": {"resolution": {"type": "choice_resolved"}}}),
        ({"initial_request_id": "c1"}, {"resolved_as": "button", "_story_entry": True}, {"type": "input"}, {"c1": {"request": {"id": "c1", "type": "choice_request"}}}),
        ({"initial_request_id": "c1"}, {"resolved_as": "button", "_story_entry": True}, None, {"c1": {"request": {"id": "c1", "type": "input_request"}}}),
    ):
        s_se = _slot(pending_request={"id": "c1", "type": "choice_request"} if pa_arg else None, pending_action=pa_arg, requests_by_id=req_map)
        assert si.decide_story_entry_request_retirement(s_se, r_arg, ev_arg, now_wall=1.0) is None

    s_bg = _slot(pending_request={"id": "c2", "type": "choice_request"}, requests_by_id={"c1": {"request": {"id": "c1", "type": "choice_request"}, "resolution": None}})
    bg_ret = si.decide_story_entry_request_retirement(s_bg, {"initial_request_id": "c1", "action_nonce": "a1"}, {"resolved_as": "button", "_story_entry": True}, now_wall=2.0)
    assert bg_ret is not None
    assert bg_ret[0]["id"] == "c1"


def test_si_ending_requests_interrupted_commands_and_screen_projection_edges() -> None:
    assert si.decide_ending_request(_slot(), {}) is None
    p_req = {"id": "c1", "type": "choice_request"}
    assert si.decide_ending_request(_slot(pending_request=p_req), {"type": "choice_resolved", "request_id": "c1"}) is p_req
    assert si.decide_ending_request(_slot(pending_request=p_req), {"type": "input_resolved", "request_id": "i1"}) is None
    assert si.decide_ending_request(_slot(requests_by_id={"c2": {"request": {"id": "c2", "type": "choice_request"}, "resolution": None}}), {"type": "choice_resolved", "request_id": "c2"}) == {"id": "c2", "type": "choice_request"}
    assert si.decide_ending_request(_slot(requests_by_id={"c2": {"request": {"id": "c2", "type": "choice_request"}, "resolution": {"type": "choice_resolved"}}}), {"type": "choice_resolved", "request_id": "c2"}) is None
    assert si.decide_ending_request(_slot(), {"type": "choice_resolved", "request_id": "c3"})["logical_request_id"] == "c3"

    d_disp = si.interrupted_command_result("save", "n1", "reset", True)
    assert d_disp["success"] is False
    assert d_disp["confirmed"] is False
    assert d_disp["pending"] is False
    assert d_disp["execution_pending"] is False
    assert d_disp["command_retired"] is True
    assert d_disp["outcome_unconfirmed"] is True
    assert d_disp["mutation_may_have_applied"] is True
    assert d_disp["retry_safe"] is False
    assert "delivery" not in d_disp

    d_undisp = si.interrupted_command_result("save", "n2", "reset", False)
    assert d_undisp["confirmed"] is True
    assert d_undisp["outcome_unconfirmed"] is False
    assert d_undisp["mutation_may_have_applied"] is False
    assert d_undisp["retry_safe"] is True
    assert d_undisp["delivery"] == "not_sent"
    assert d_undisp["execution_applied"] is False

    assert si.project_screen_response(_slot(current_screen={"screens": ["say"]}), archived=True) == {"screen": None}
    assert si.project_screen_response(_slot(current_screen={"screens": ["say"]}, restoration={"restore_id": "r1", "ready": False})) == {"screen": None}
    scr_ok = si.project_screen_response(_slot(current_screen={"screens": ["say"]}, _snapshot_texts=["Hello"], current_game_state={"_seq": 7}))
    assert scr_ok["snapshot_texts"] == ["Hello"]
    assert scr_ok["snapshot_texts_seq"] == 7
