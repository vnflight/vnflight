"""BridgeClient Decision Kernel & In-Memory Transport Specification.

Covers ``src/vnflight/client_decisions.py`` pure zero-callback decision helpers,
``src/vnflight/client.py`` caller seams, and ``BridgeClient`` <-> ``BridgeHandler``
end-to-end transport behavior via ``tests/in_memory_bridge_transport.py``.

Zero OS sockets and zero positive real sleeps are permitted anywhere in this suite.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from in_memory_bridge_transport import InMemoryBridgeTransport, SimulatedTransportClock
from vnflight import client as client_mod, client_decisions as cd, format as fmt_mod
from vnflight.action_outcome import DELIVERY_NOT_SENT, DELIVERY_UNKNOWN
from vnflight.client import BridgeClient
from vnflight.decision import decision_target_key, interaction_fingerprint


# ---------------------------------------------------------------------------
# 1. Pure Protocol, Continuation, Refusal & Snapshot Contract Tests
# ---------------------------------------------------------------------------


def test_ct01_decode_json_and_continuation_metadata_contracts() -> None:
    orig_iface = fmt_mod._TEXT_INTERFACE[0]
    try:
        fmt_mod._TEXT_INTERFACE[0] = "cli"
        plain = cd._decode_bridge_json('{"ok": true, "count": 4}')
        assert plain == {"ok": True, "count": 4}
        worded = cd._decode_bridge_json('{"error": "mcp msg", "error_cli": "cli msg"}')
        assert worded["error"] == "cli msg"
    finally:
        fmt_mod._TEXT_INTERFACE[0] = orig_iface

    assert cd.input_continuation_metadata(None) is None
    assert cd.input_continuation_metadata({"body": "bad"}) == {"body": "bad"}
    cont = {
        "submitted": True,
        "submission_unknown": False,
        "secret": "drop",
        "body": {
            "type": "input",
            "text": "top-secret-password",
            "request_id": "req-1",
            "instance_id": "inst-1",
            "reset_generation": 2,
            "attempt_id": "att-1",
            "extra": "drop",
        },
    }
    meta = cd.input_continuation_metadata(cont)
    assert meta == {
        "submitted": True,
        "submission_unknown": False,
        "body": {
            "type": "input",
            "request_id": "req-1",
            "instance_id": "inst-1",
            "reset_generation": 2,
            "attempt_id": "att-1",
        },
    }

    valid_cmd = {
        "nonce": "n1",
        "name": "save",
        "instance_id": "i1",
        "reset_generation": 0,
        "command_replay_epoch": 0,
        "args": {"slot": "1-1"},
    }
    assert cd.command_replay_pins(valid_cmd) == {
        "instance_id": "i1",
        "reset_generation": 0,
        "command_replay_epoch": 0,
    }
    for bad_pin in (
        None,
        {"instance_id": "", "reset_generation": 0, "command_replay_epoch": 0},
        {"instance_id": "i1", "reset_generation": True, "command_replay_epoch": 0},
        {"instance_id": "i1", "reset_generation": -1, "command_replay_epoch": 0},
        {"instance_id": "i1", "reset_generation": 0, "command_replay_epoch": -1},
        {"instance_id": "i1", "reset_generation": 0, "command_replay_epoch": False},
    ):
        assert cd.command_replay_pins(bad_pin) == {}

    copied = cd.command_continuation_metadata({"n1": valid_cmd})
    assert copied == {"n1": valid_cmd} and copied["n1"] is not valid_cmd


def test_ct02_continuation_and_watch_validation_rejects_malformed_records() -> None:
    base = {
        "nonce": "n1",
        "name": "save",
        "instance_id": "i1",
        "reset_generation": 1,
        "command_replay_epoch": 2,
    }
    too_many = {f"n{i}": dict(base, nonce=f"n{i}") for i in range(65)}
    for invalid in (
        [],
        too_many,
        {" ": dict(base, nonce=" ")},
        {"n1": "not-a-dict"},
        {"n1": dict(base, nonce="n2")},
        {"n1": dict(base, instance_id="")},
        {"n1": dict(base, name=123)},
        {"n1": dict(base, name="act")},
        {"n1": dict(base, name="input")},
        {"n1": dict(base, name="input_text")},
        {"n1": dict(base, args="not-a-dict")},
    ):
        with pytest.raises(ValueError):
            cd.command_continuation_metadata(invalid)

    assert cd.command_receipt_watches({"n1": "save", "n2": "load#unconfirmed-shown"}) == {
        "n1": "save",
        "n2": "load#unconfirmed-shown",
    }
    over_128 = {f"k{i}": "save" for i in range(129)}
    for bad_watch in (
        [],
        over_128,
        {"": "save"},
        {"x" * 257: "save"},
        {1: "save"},
        {"n1": ""},
        {"n1": "x" * 129},
        {"n1": 9},
        {"n1": "act"},
        {"n1": "input"},
        {"n1": "input_text"},
    ):
        with pytest.raises(ValueError):
            cd.command_receipt_watches(bad_watch)


def test_ct03_receipt_flags_refusals_and_unreadable_state() -> None:
    assert cd._receipt_final_unconfirmed({"command_retired": True, "pending": False}) is True
    assert cd._receipt_final_unconfirmed({"command_retired": True, "pending": True}) is False
    assert cd._receipt_final_unconfirmed({"command_retired": False, "pending": False}) is False

    assert cd._transcript_starts_after({"transcript_truncated": True, "transcript_floor": 1}, 10) is True
    assert cd._transcript_starts_after({"transcript_floor": "bad"}, 10) is True
    assert cd._transcript_starts_after({"transcript_floor": 5}, 3) is True
    assert cd._transcript_starts_after({"transcript_floor": 4}, 3) is False
    assert cd._transcript_starts_after({"transcript_floor": 2}, None) is True
    assert cd._transcript_starts_after({"transcript_floor": 1}, None) is False

    assert cd._final_load_failure({"command": "load", "success": False}) is True
    assert cd._final_load_failure({"type": "other", "command": "load", "success": False}) is False
    assert cd._final_load_failure({"command": "save", "success": False}) is False
    assert cd._final_load_failure({"command": "load", "success": True}) is False
    assert cd._final_load_failure({"command": "load", "success": False, "execution_pending": True}) is False

    u_none = cd.UnreadableState("bad")
    assert u_none.error is None and u_none.outage is False
    u_500 = cd.UnreadableState({"http_status": 500})
    assert u_500.outage is False
    u_0 = cd.UnreadableState({"http_status": 0})
    assert u_0.outage is True

    fresh_save = cd._save_preflight_refusal({"reason": "request_timeout"}, None)
    assert fresh_save["accepted"] is False
    assert fresh_save["acceptance_unknown"] is False
    assert fresh_save["mutation_may_have_applied"] is False
    assert fresh_save["submission_attempted"] is False

    resumed_proto = cd._save_preflight_refusal(
        {"reason": "save_protocol_unverified", "accepted": False, "delivery": "not_sent", "execution_applied": False},
        "s-nonce",
    )
    assert "accepted" not in resumed_proto and "delivery" not in resumed_proto
    assert resumed_proto["acceptance_unknown"] is True
    assert "Restore bridge/game compatibility." in resumed_proto["error"]

    resumed_budget = cd._save_preflight_refusal({"reason": "transport_timeout_before_submission"}, "s-nonce")
    assert "its submission budget was unavailable" in resumed_budget["error"]
    assert "Restore bridge/game compatibility." not in resumed_budget["error"]


def test_ct04_unconfirmed_check_load_refusals_and_observation_helpers() -> None:
    assert cd._unconfirmed_check("load") == "inspect state"
    assert cd._unconfirmed_check("save", None) == "list saves"
    blocked_transport = {"state": "suspended", "journal": {"error": "No space left"}}
    assert "No space left" in cd._unconfirmed_check("save", blocked_transport)
    blocked_no_err = {"state": "suspended", "journal": {}}
    assert cd._unconfirmed_check("save", blocked_no_err) == "once delivery recovers, list saves"

    in_prog = cd._load_in_progress("ln-1", "1-2", "Busy{}.")
    assert in_prog["reason"] == "load_in_progress"
    assert 'of slot "1-2"' in in_prog["error"]
    assert in_prog["resume_with"] == {"command_nonce": "ln-1"}
    in_prog_anon = cd._load_in_progress(None, "", "Busy{}.")
    assert "resume_with" not in in_prog_anon and in_prog_anon["error"] == "Busy."

    rej_not_sent = cd._bridge_rejection(
        {"delivery": DELIVERY_NOT_SENT, "reason": "queue_full", "accepted": False, "retry_safe": True},
        "full",
        "c1",
    )
    assert rej_not_sent["reason"] == "queue_full" and rej_not_sent["retry_safe"] is True
    rej_sent = cd._bridge_rejection({"reason": "custom_fail", "outcome_unconfirmed": True}, "err", "c2")
    assert rej_sent["ok"] is False and rej_sent["outcome_unconfirmed"] is True and rej_sent["command_nonce"] == "c2"

    obs_missing = cd._command_observation_unavailable(
        {"reason": "command_retry_identity_unavailable", "accepted": False, "delivery": "not_sent"},
        "c3",
    )
    assert "accepted" not in obs_missing and "No retained command matches" in obs_missing["error"]
    obs_other = cd._command_observation_unavailable({"reason": "http_500"}, "c4")
    assert "The earlier command outcome could not be read." in obs_other["error"]

    ended_with = cd._ended_command_result("save", "c5")
    assert ended_with["nonce"] == "c5" and ended_with["command_retired"] is True
    ended_without = cd._ended_command_result("save")
    assert "nonce" not in ended_without


def test_ct05_actionable_snapshots_and_selector_helpers() -> None:
    assert cd.actionable_state_snapshot(None) is None
    assert cd.actionable_state_snapshot({}) is None
    row = {
        "id": "btn-1",
        "type": "choice",
        "label": "Go",
        "display_label": "Go",
        "action_strs": ["Return('go')"],
    }
    snap1 = cd.actionable_state_snapshot({
        "pending_request": {"type": "choice_request", "choices": [{"label": "Go", "id": "0"}]},
        "game_state": {"interactions": [row]},
    })
    snap2 = cd.actionable_state_snapshot({
        "pending_request": {"type": "choice_request", "choices": [{"label": "Go", "id": "99"}]},
        "game_state": {"interactions": [dict(row, id="btn-other")]},
    })
    assert snap1 == snap2
    assert cd.actionable_snapshots_equivalent(snap1, snap2) is True
    assert cd.actionable_snapshots_equivalent(None, snap2) is False

    no_action_str_snap = cd.actionable_state_snapshot({
        "game_state": {"interactions": [{"id": "b1", "type": "choice", "label": "Go"}]},
    })
    assert cd.actionable_snapshots_equivalent(no_action_str_snap, no_action_str_snap) is False

    covered_snap = cd.actionable_state_snapshot({
        "pending_request": {"type": "choice_request", "choices": [{"label": "Hidden"}]},
        "game_state": {"choices_covered": True, "interactions": [row]},
        "screen": {"overlay_active": True},
    })
    assert covered_snap is not None and covered_snap["request_type"] is None

    assert cd._sole_option_auto_advancing({"game_state": {"_auto_advancing": True}}) is True
    assert cd._sole_option_auto_advancing({
        "pending_request": {"id": "p"},
        "game_state": {"_auto_advancing": True},
    }) is False
    assert cd._sole_option_auto_advancing({
        "game_state": {"_auto_advancing": True, "_auto_advancing_request_id": "r1"},
    }) is False

    assert cd._is_single_continue_pending({"choices": [{"label": " (Continue) "}]}) is True
    assert cd._is_single_continue_pending({"choices": ["continue"]}) is True
    assert cd._is_single_continue_pending({"choices": ["Attack"]}) is False
    assert cd._is_single_continue_pending({"choices": ["Continue", "Wait"]}) is False
    assert cd._is_single_continue_pending(None) is False


def test_ct06_url_slot_load_args_and_nvl_screen_helpers() -> None:
    assert cd._bridge_url_is_local("http://127.0.0.1:9500") is True
    assert cd._bridge_url_is_local("http://[::1]:9500") is True
    assert cd._bridge_url_is_local("http://example.com:9500") is False
    assert cd._is_dynamic_slot_selector(" latest:roadwarden ") is True
    assert cd._is_dynamic_slot_selector(1) is False
    assert cd._is_dynamic_slot_selector(None) is False

    assert cd._restored_load_args({"load_latest": True, "other": True}) == {"other": True}
    assert cd._restored_load_args({}) == {}
    assert cd._restored_load_args({"requested_slot": "1-3", "other": True, "ignored": 1}) == {
        "slot": "1-3",
        "other": True,
    }
    assert cd._load_retry_payload_matches({"slot": "1-3"}, {"slot": "1-3"}) is True
    assert cd._load_retry_payload_matches({"slot": "1-3"}, {"slot": "1-4"}) is False
    assert cd._load_retry_mismatch("ln")["reason"] == "load_retry_payload_mismatch"

    sub = {"name": "load", "nonce": "ln"}
    assert cd._load_redelivery({"submission": sub, "submission_unknown": True, "start_seq": 5}) == sub
    assert cd._load_redelivery({"submission": sub, "submission_unknown": False, "start_seq": None}) == sub
    assert cd._load_redelivery({"submission": sub, "submission_unknown": False, "start_seq": 5}) is None

    assert cd._game_ids_match("My_Game", "my-game") is True
    assert cd._game_ids_match("", "") is False
    slots = [{"game_id": "my_game"}, {"game_id": "my-game"}]
    assert cd._normalized_game_id_collision(slots, "my_game") == {"my_game", "my-game"}
    assert cd._normalized_game_id_collision([{"game_id": "my_game"}], "my_game") == set()

    nvl_screen = {
        "buttons": [{"screen": "nvl", "label": "(Continue)", "actions": ["ChoiceReturn"]}],
    }
    assert cd._nvl_continue_signature(nvl_screen) == ("(Continue)", "nvl", ("ChoiceReturn",))
    assert cd._nvl_continue_signature({"buttons": [{"screen": "say", "label": "Continue", "actions": ["Jump"]}]}) is None
    assert cd._nvl_continue_signature({"buttons": [{"screen": "nvl", "label": "Ask", "actions": ["Jump"]}]}) is None
    assert cd._nvl_continue_signature({"buttons": [{"screen": "nvl", "label": "Continue", "actions": ["Noop"]}]}) is None

    assert cd.normalize_bridge_url("http://localhost:8385/") == "http://127.0.0.1:8385"
    assert cd.normalize_bridge_url("http://remote.invalid:9000/sub/") == "http://remote.invalid:9000/sub"


def test_ct07_playback_shortcuts_read_through() -> None:
    screen = {"buttons": [{"screen": "quick_menu", "label": "Auto", "actions": ["Preference"]}]}
    frame = {
        "playback_status": {
            "line_awaits_click": False,
            "native_afm_enabled": True,
            "mode": "native",
            "auto_advance_requested": True,
        }
    }
    assert cd._only_playback_shortcuts(screen, frame) is True
    assert cd._only_playback_shortcuts(dict(screen, main_menu=True), frame) is False

    topic_snapshot = {
        "transcript": [],
        "transcript_floor": 3,
        "screen": {
            "timeline_serial": 1,
            "_shim_instance": "s1",
            "buttons": [{"screen": "topics", "id": "t1", "label": "Ask", "actions": ["Return('ask')"]}],
        },
        "game_state": {
            "_seq": 5,
            "timeline_serial": 1,
            "_shim_instance": "s1",
            "awaited_screens": ["topics"],
            "screen_buttons": [{"screen": "topics", "id": "t1", "label": "Ask", "actions": ["Return('ask')"]}],
            "interactions": [{
                "source": "button",
                "type": "topic",
                "screen": "topics",
                "id": "t1",
                "display_label": "Ask",
                "action_strs": ["Return('ask')"],
            }],
        },
    }
    assert cd._read_through_screen_decision(topic_snapshot, latest_line=4, cursor=5) is True
    assert cd._read_through_screen_decision(topic_snapshot, latest_line=6, cursor=5) is False
    assert cd._read_through_screen_decision(topic_snapshot, latest_line=0, cursor=5) is False

    assert cd.transcript_gap(2, 6, None, held_min_seq=4) == (3, 5)
    assert cd.transcript_gap(5, 6, None, held_min_seq=2) == (2, 5)
    assert cd.transcript_gap(None, 5, "reset") is None
    assert cd.transcript_gap(4, 5, None) is None

    rows = [
        {"_source_id": "s1", "_source_seq": 1, "text": "a"},
        {"_source_id": "s1", "_source_seq": 3, "text": "c"},
        {"_source_id": "s1", "_source_seq": 2, "late_delivery": True, "text": "b"},
    ]
    assert [r["text"] for r in cd.story_ordered(rows)] == ["a", "b", "c"]
    assert cd.reset_read_position(None, 3) is None
    assert cd.reset_read_position(5, 3) == 2
    assert cd.reset_read_position(1, 1) is None

    assert "The story above was read" in cd.story_read_failure_text(
        {"http_status": 503, "reason": "busy"}, True, after_story=True
    )


def test_ct07_playback_story_read_failure_text() -> None:
    assert "decision after it is not shown yet" not in cd.story_read_failure_text(
        {"http_status": 500, "reason": "state_read_failed"}, False, after_story=False
    )

    wr_closed = cd.WaitResult(events=[{"type": "process_exiting"}])
    assert wr_closed.stream_closed is True and wr_closed.stop_reason == "ended"
    wr_int = cd.WaitResult(interrupted=True)
    assert wr_int.stop_reason == "interrupted"
    sub_res = cd._CommandSubmission(True, "sent")
    assert tuple(sub_res) == (True, "sent")
    assert cd._superseded_reply()[1]["reason"] == "observation_superseded"
    assert cd.reservation_busy_reply(503, {"error": "reservation_busy", "retryable": True}) is True
    assert cd.reservation_busy_reply(503, {"error": "reservation_busy", "retryable": False}) is False
    assert cd.state_read_error_payload(200, {}) is None
    err_p = cd.state_read_error_payload(502, {"error_reason": "bad_gateway"})
    assert err_p is not None and err_p["reason"] == "bad_gateway" and err_p["http_status"] == 502


# ---------------------------------------------------------------------------
# 2. Instance Rebind, Reset Gap, Poll & Scoped Transaction Decision Tests
# ---------------------------------------------------------------------------


def test_ct08_instance_compute_reset_gap_bounds() -> None:
    assert cd.compute_reset_gap_bounds(False, 5, [{"_seq": 3, "type": "dialogue"}], 2, 2, 2) == (
        None,
        None,
        None,
    )
    bounds = cd.compute_reset_gap_bounds(
        True,
        6,
        [{"_seq": 4, "type": "screen_content"}, {"_seq": 5, "type": "dialogue"}],
        8,
        None,
        None,
    )
    assert bounds == (6, 4, 5)

    gap, trimmed = cd.compute_unread_transcript_gap(
        cursor=2,
        reset_gap_cursor=None,
        reset_gap_held_min=None,
        abandoned_story_floor=6,
        data={"transcript_floor": 9},
    )
    assert trimmed == (3, 5) and gap == (6, 8)
    notices = cd.build_transcript_gap_notices(9, gap, trimmed)
    assert len(notices) == 2 and "before the load" in notices[0]["text"] and "transcript gap" in notices[1]["text"]

    assert cd.compute_seen_events_cursor(
        3,
        {"event_counter": 10},
        None,
        allow_rewind=False,
        require_decision=True,
        preserve_story_after_pending=True,
    ) is None
    assert cd.compute_seen_events_cursor(
        12,
        {"event_counter": 8, "transcript": [{"_seq": 9}]},
        {"_seq": 7},
        allow_rewind=True,
        require_decision=False,
        preserve_story_after_pending=True,
    ) == 7
    assert cd.compute_seen_events_cursor(
        12,
        {"event_counter": 8, "transcript": [{"_seq": 10}]},
        {"_seq": 7},
        allow_rewind=True,
        require_decision=False,
        preserve_story_after_pending=False,
    ) == 10


def test_ct08_instance_bridgeclient_record_delivered_action() -> None:
    cl = BridgeClient("http://127.0.0.1:8385")
    cl.instance_id = "i1"
    cl._instance_reset_generation = 1
    cl.cursor = 15
    cl._prefetched_events = [
        {"_seq": 4, "type": "dialogue", "text": "drop"},
        {"_seq": 5, "type": "ending", "text": "keep"},
        {"_seq": 12, "type": "dialogue", "text": "after"},
    ]
    cl._record_delivered_action_events([(1, 3), (1, 14)])
    cl._load_parked_unread = [2]
    cl.see_visuals = True
    cl._see_visuals_observed = True
    cl._reading_position_lost = True
    cl._command_receipt_watches = {"w1": "save"}
    cl._active_action_nonces.append("act-1")
    assert cd.decide_instance_rebind(
        cl,
        {
            "instance_id": "i1",
            "reset_generation": 2,
            "restoration": {
                "instance_id": "i1",
                "reset_generation": 2,
                "boundary_seq": 10,
            },
        },
    ) is True
    assert cl.cursor == 9
    assert cl._abandoned_story_floor == 10
    assert cl._load_parked_unread == [2, 4]
    assert [e["_seq"] for e in cl._prefetched_events] == [5]
    assert cl._delivered_action_events == {(1, 3)}
    assert cl._active_action_nonces == ["act-1"]
    assert cl._command_receipt_watches == {"w1": "save"}
    assert cl.see_visuals is True and cl._reading_position_lost is True


def test_ct09_instance_rebind_intermediate_reset_and_new_instance_modes() -> None:
    cl_inter = BridgeClient("http://127.0.0.1:8385")
    cl_inter.instance_id = "i1"
    cl_inter._instance_reset_generation = 1
    cl_inter.cursor = 7
    cl_inter._prefetched_events = [{"_seq": 8, "type": "dialogue"}]
    cl_inter._record_delivered_action_events([(1, 4), (1, 5), (1, 6)])
    cl_inter._pending_load = {"nonce": "ln", "instance_id": "i1"}
    cl_inter._load_parked_unread = [3]
    cl_inter._abandoned_story_floor = 6
    cl_inter._command_receipt_watches = {"w1": "save"}
    cl_inter._active_action_nonces.append("a1")
    assert cd.decide_instance_rebind(
        cl_inter,
        {"instance_id": "i1", "reset_generation": 2, "transcript_floor_reason": "reset", "transcript_floor": 5},
    ) is True
    assert cl_inter.cursor == 7
    assert cl_inter._command_receipt_watches == {"w1": "save"}
    assert cl_inter._abandoned_story_floor == 6
    assert cl_inter._load_parked_unread == [3]
    assert len(cl_inter._prefetched_events) == 1
    assert cl_inter._delivered_action_events == {(1, 5), (1, 6)}
    assert cl_inter._active_action_nonces == ["a1"]

    cl_fresh = BridgeClient("http://127.0.0.1:8385")
    cl_fresh.instance_id = "i1"
    cl_fresh._instance_reset_generation = 1
    cl_fresh.cursor = 9
    cl_fresh._prefetched_events = [{"_seq": 10, "type": "dialogue"}]
    cl_fresh._record_delivered_action_events([(1, 10)])
    cl_fresh._load_parked_unread = [2]
    cl_fresh._abandoned_story_floor = 5
    cl_fresh._reading_position_lost = True
    cl_fresh._reset_gap_cursor = 4
    cl_fresh._command_receipt_watches = {"w1": "save"}
    cl_fresh._active_action_nonces.append("a1")
    assert cd.decide_instance_rebind(
        cl_fresh,
        {"instance_id": "i2", "reset_generation": 0, "see_visuals": True},
    ) is True
    assert (cl_fresh._reset_gap_cursor, cl_fresh._reset_read_held_min, cl_fresh._reset_gap_held_min) == (None, None, None)
    assert cl_fresh.see_visuals is True and cl_fresh._see_visuals_observed is True
    assert cl_fresh._reading_position_lost is False
    assert cl_fresh.cursor == 0 and cl_fresh._load_parked_unread is None
    assert cl_fresh._active_action_nonces == []
    assert cl_fresh._command_receipt_watches == {}


def test_ct09b_reconcile_pending_load_on_state() -> None:
    pend = {"nonce": "L1", "prior_restore_id": "r0", "start_seq": 4}
    assert cd.reconcile_pending_load_on_state(
        pend,
        {"restoration_invalidations": [{"command_nonce": "L1"}]},
        identity="i1",
        generation=1,
    ) is None
    assert cd.reconcile_pending_load_on_state(
        pend,
        {
            "restoration": {
                "instance_id": "i1",
                "reset_generation": 1,
                "restore_id": "r2",
                "command_nonce": "L2",
                "boundary_seq": 5,
            }
        },
        identity="i1",
        generation=1,
    ) is None
    assert cd.reconcile_pending_load_on_state(
        pend,
        {
            "restoration": {
                "instance_id": "i1",
                "reset_generation": 1,
                "restore_id": "r1",
                "command_nonce": "L1",
                "ready": True,
                "applied": True,
                "boundary_seq": 6,
            }
        },
        identity="i1",
        generation=1,
    ) is None
    assert cd.reconcile_pending_load_on_state(pend, {}, identity="i1", generation=1) == pend


def test_ct10_poll_partition_anomaly_and_scoped_transaction_decisions() -> None:
    evs = [
        {"_seq": 1, "action_id": 0},
        {"_seq": 2, "action_id": 4},
        {"_seq": 3, "action_id": 5},
        {"_seq": 4, "action_id": 4},
    ]
    assert cd.partition_ordinary_action_events(evs, None) == (evs, [])
    d, r = cd.partition_ordinary_action_events(evs, 4)
    assert [x["_seq"] for x in d] == [1, 2] and [x["_seq"] for x in r] == [3, 4]

    assert cd.compute_poll_backoff_delay(1.9) == 0.1
    assert cd.compute_poll_backoff_delay(2.0) == 0.25
    assert cd.compute_poll_backoff_delay(9.9) == 0.25
    assert cd.compute_poll_backoff_delay(10.0) == 0.5

    assert cd.compute_anomaly_key(None) is None
    assert cd.compute_anomaly_key({"_resolved_at": 1.0, "kind": "err"}) is None
    assert cd.compute_anomaly_key({
        "_latched_at": 12.0,
        "_seq": 3,
        "details": {"type": "ValueError", "message": "boom"},
    }) == (12.0, 3, "ValueError", "boom")

    rem, keys = cd.partition_rendered_action_prefetch(
        [
            {"action_id": 2, "_seq": 5, "type": "screen_text"},
            {"action_id": 2, "_seq": 6, "type": "dialogue"},
            {"action_id": 3, "_seq": 7, "type": "screen_text"},
        ],
        2,
    )
    assert [e["_seq"] for e in rem] == [6, 7] and keys == [(2, 5)]
    kept = cd.filter_rendered_action_receipt_events([
        {"type": "screen_text"},
        {"type": "narration"},
        {"type": "command_result", "late_command_result": True},
    ])
    assert len(kept) == 2

    view = cd.build_unresolved_action_view(
        "n1",
        latest={"transaction_state": "applied"},
        lookup_error={"http_status": 503},
        retired_reason="age_cap",
    )
    assert view["receipt_read_error"] == {"http_status": 503}
    assert view["auto_selection_retired"] is True and view["pending"] is False

    held_settled = cd.hold_back_unprefetched_receipt({"transaction_state": "settled"})
    assert held_settled["transaction_state"] == "applied" and held_settled["reason"] == "story_prefix_unavailable"
    held_applied = cd.hold_back_unprefetched_receipt({"transaction_state": "applied"})
    assert held_applied["transaction_state"] == "applied" and held_applied["story_prefix_unavailable"] is True

    sid, safter, sthru = cd.compute_receipt_source_window(
        {"_source_id": "s1", "_source_seq": 3},
        [{"_source_id": "s1", "_source_seq": 7}, {"_source_id": "s2", "_source_seq": 99}],
    )
    assert (sid, safter, sthru) == ("s1", 3, 7)

    assert cd.should_renew_applied_action_age(
        is_active=True,
        stale_transaction=False,
        transaction_state="applied",
        revealed_action_id=5,
        delivered_events=[{"type": "dialogue", "text": "Hi", "action_id": 5, "_seq": 2}],
    ) is True
    assert cd.should_renew_applied_action_age(
        is_active=True,
        stale_transaction=False,
        transaction_state="applied",
        revealed_action_id=5,
        delivered_events=[{"type": "dialogue", "text": "Hi", "action_id": 5, "_seq": 2, "late_delivery": True}],
    ) is False


def test_ct11_transaction_poll_error_classification() -> None:
    cl = BridgeClient("http://127.0.0.1:8385")
    dir410, _, err410 = cd.classify_transaction_poll_error(
        cl, 410, {}, action_nonce="n1", latest=None,
    )
    assert dir410 == "finish" and err410["reason"] == "result_unavailable"

    dir503, _, err503 = cd.classify_transaction_poll_error(
        cl, 503, {"error": "busy"}, action_nonce="n1", latest=None,
    )
    assert dir503 == "continue" and err503["error"] == "busy"

    cl._bridge_up = False
    dir0_lat, lat0, err0 = cd.classify_transaction_poll_error(
        cl, 0, {"reason": "request_timeout"}, action_nonce="n1",
        latest={"transaction_state": "applied"}, lookup_error={"old": True},
    )
    assert dir0_lat == "break" and err0 is None and "receipt_read_error" in lat0

    dir0_down, _, err0_down = cd.classify_transaction_poll_error(
        cl, 0, {"reason": "bridge_unreachable"}, action_nonce="n1", latest=None,
    )
    assert dir0_down == "break" and err0_down["reason"] == "bridge_unreachable"


def test_ct11b_transaction_poll_error_409_and_404_streaks() -> None:
    cl = BridgeClient("http://127.0.0.1:8385")
    dir409, tx409, _ = cd.classify_transaction_poll_error(
        cl, 409, {"reason": "nonce_family_mismatch", "command": "save"},
        action_nonce="n1", latest=None,
    )
    assert dir409 == "finish" and tx409["_tool_error"] is True

    dir404_np, tx404_np, _ = cd.classify_transaction_poll_error(
        cl, 404, {}, action_nonce="n1", latest=None, unknown_is_pending=False,
    )
    assert dir404_np == "finish" and tx404_np is not None

    cl._track_action_nonce("n-streak")
    cl._action_nonce_unknown_streak["n-streak"] = 1
    dir404_s2, _, _ = cd.classify_transaction_poll_error(
        cl, 404, {}, action_nonce="n-streak", latest=None, unknown_is_pending=True,
    )
    assert dir404_s2 == "continue" and cl._action_nonce_unknown_streak["n-streak"] == 2
    assert "n-streak" in cl._active_action_nonces

    dir404_s3, tx404_s3, _ = cd.classify_transaction_poll_error(
        cl, 404, {}, action_nonce="n-streak",
        latest={"transaction_state": "accepted", "ok": True, "success": True},
        unknown_is_pending=True,
    )
    assert (
        dir404_s3 == "finish"
        and tx404_s3 is None
        and cl._auto_action_nonce_retired.get("n-streak") == "unknown_streak"
    )

    for already_retired in ("unknown_streak", "age_cap"):
        cl._auto_action_nonce_retired["n-ret"] = already_retired
        dir_ret, tx_ret, _ = cd.classify_transaction_poll_error(
            cl, 404, {}, action_nonce="n-ret",
            latest={"transaction_state": "applied", "ok": True, "success": True},
            unknown_is_pending=True,
        )
        assert dir_ret == "finish" and tx_ret is None


@pytest.mark.parametrize("prior_state", ["accepted", "applied", "settled", "failed"])
def test_ct11c_retired_unknown_streak_after_observed_transaction_never_claims_nested_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior_state: str,
) -> None:
    from types import SimpleNamespace
    from vnflight import cli, handlers
    from vnflight.slot_transactions import build_transaction_view

    transport = InMemoryBridgeTransport(tmp_path / "bridge", port=5954).install(monkeypatch)
    try:
        client, shim, game = transport.provision_slot()
        assert shim.push_event(
            {
                "type": "choice_request",
                "id": "m",
                "choices": [{"id": "c1", "label": "A"}],
                "interactions": [
                    {
                        "id": "c1",
                        "source": "choice",
                        "type": "choice",
                        "display_label": "A",
                        "index": 1,
                    }
                ],
            }
        )[0] == 200
        client.state()
        ack = client.act_transaction(1)
        nonce = ack["action_nonce"]
        synthetic_tx = build_transaction_view(
            {
                "action_nonce": nonce,
                "action_id": ack["action_id"],
                "transaction_state": prior_state,
                "dispatched": True,
            }
        )
        saved_get = client._get
        polls: list[str] = []

        def fake_get(route: str, *args: Any, **kwargs: Any) -> tuple[int, Any]:
            if route == "/transaction":
                polls.append(route)
                if len(polls) in (1, 5):
                    return 200, {"transaction": dict(synthetic_tx)}
                return 404, {"reason": "unknown_action_nonce"}
            return saved_get(route, *args, **kwargs)

        client._get = fake_get  # type: ignore[method-assign]
        ctx = handlers.HandlerContext(client)
        result = handlers.handle_tool(ctx, "wait", {"action_nonce": nonce, "timeout": 5, "_min_wait": 4})
        friendly = cli._cli_json_data(SimpleNamespace(json=True), "wait", result, {})
        raw = cli._cli_json_data(
            SimpleNamespace(debug_json=True),
            "wait",
            result,
            cli.strip_internal_result_fields(result),
        )
        assert len(polls) == 4
        assert result["outcome_unconfirmed"] is True
        assert friendly["action_outcome"] == "unconfirmed"
        assert not result["transaction"].get("ok")
        assert not result["transaction"].get("success")
        assert not raw.get("transaction", {}).get("ok")
        assert not raw.get("transaction", {}).get("success")

        # Re-polling an already-retired action nonce that observes a transient 200
        # (returning via build_unresolved_action_view for non-terminal states, or
        # hitting 404 during the terminal observation window) must also omit
        # optimistic nested transaction fields.
        result2 = handlers.handle_tool(ctx, "wait", {"action_nonce": nonce, "timeout": 5, "_min_wait": 4})
        assert len(polls) == (5 if prior_state in {"accepted", "applied"} else 6)
        assert result2["outcome_unconfirmed"] is True
        assert not result2["transaction"].get("ok")
        assert not result2["transaction"].get("success")

        age_view = cd.build_unresolved_action_view(
            nonce,
            latest={"action_nonce": nonce, "transaction_state": "applied", "ok": True, "success": True},
            retired_reason="age_cap",
        )
        assert not age_view.get("ok") and not age_view.get("success")
    finally:
        transport.close()


def test_ct11d_in_memory_transport_matches_exact_port_not_string_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import client as client_mod

    fallback_urls: list[str] = []

    def sentinel_opener(request: Any, timeout: float = 3.0) -> str:
        url = request.full_url if hasattr(request, "full_url") else str(request)
        fallback_urls.append(url)
        return "DELEGATED_TO_ORIGINAL"

    monkeypatch.setattr(client_mod, "bridge_urlopen", sentinel_opener)
    transport = InMemoryBridgeTransport(tmp_path / "bridge", port=5954).install(monkeypatch)
    try:
        hit = client_mod.bridge_urlopen("http://127.0.0.1:5954/status")
        assert getattr(hit, "status", None) == 200
        assert client_mod.bridge_urlopen("http://127.0.0.1:59540/status") == "DELEGATED_TO_ORIGINAL"
        assert client_mod.bridge_urlopen("http://127.0.0.1:59123/status") == "DELEGATED_TO_ORIGINAL"
        assert len(transport.request_log) == 1
        assert fallback_urls == [
            "http://127.0.0.1:59540/status",
            "http://127.0.0.1:59123/status",
        ]
    finally:
        transport.close()


# ---------------------------------------------------------------------------
# 3. Act Preflight, Submission, Input & Load Decision Unit Tests
# ---------------------------------------------------------------------------


def test_ct12_act_reason_validate_arguments() -> None:
    assert cd.validate_act_arguments("bogus", 1, None, None, None)["reason"] == "unsupported_operation"
    assert cd.validate_act_arguments("drag", " ", "b", None, None)["reason"] == "invalid_drag_target"
    assert cd.validate_act_arguments("drag", True, "b", None, None)["reason"] == "invalid_drag_target"
    assert cd.validate_act_arguments("adjust", 1, None, math.nan, None)["reason"] == "invalid_adjustment_value"
    assert cd.validate_act_arguments("adjust", 1, None, True, None)["reason"] == "invalid_adjustment_value"
    assert cd.validate_act_arguments("act", 1, None, None, " ")["reason"] == "invalid_arguments"
    assert cd.validate_act_arguments("adjust", 1, None, 0.5, "ok-nonce") is None


def test_ct12_act_decision_target_key_bridgeclient() -> None:
    src_row = {"id": "d_src", "index": 1, "type": "drag", "display_label": "Card", "operations": ["drag_source"]}
    dst_row = {"id": "d_dst", "index": 2, "type": "drag", "display_label": "Slot", "operations": ["drop_target"]}
    bar_row = {"id": "vol", "index": 3, "type": "bar", "display_label": "Volume", "operations": ["adjust"]}
    btn_row = {"id": "go", "index": 4, "type": "choice", "display_label": "Go"}
    dec = {
        "instance_id": "inst-a",
        "reset_generation": 3,
        "surface": "surf-1",
        "target_occurrences": {decision_target_key(src_row): 1},
    }
    state = {
        "instance_id": "inst-a",
        "reset_generation": 3,
        "decision": dec,
        "game_state": {"interactions": [src_row, dst_row, bar_row, btn_row]},
    }

    cl = BridgeClient("http://127.0.0.1:8385")
    drag_ref, drag_cmd = cd.decide_act_preflight(
        cl,
        state,
        nonce="dn1",
        target=1,
        operation="drag",
        drag_target=2,
        drag_selectors=("1", "2"),
        drag_mode="number",
        expected_interaction=interaction_fingerprint(src_row),
        expected_target_interaction=interaction_fingerprint(dst_row),
        expected_decision=dec,
        expected_epoch=("inst-a", 3),
        invocation={"tool": "drag"},
        now_wall=1000.0,
    )
    assert drag_ref is None and drag_cmd is not None
    assert drag_cmd["reset_generation"] == 3
    assert drag_cmd["decision_expires_at"] == 1600.0
    assert drag_cmd["args"]["target_mode"] == "number"
    assert drag_cmd["args"]["decision_kind"] == "numbered"
    assert drag_cmd["_invocation"] == {"tool": "drag"}

    claim = cd.build_compact_drag_claim(drag_cmd["args"])
    assert cd.validate_cached_act_command(
        claim,
        nonce="dn1",
        operation="drag",
        target=1,
        value=None,
        drag_target=2,
        drag_selectors=("1", "2"),
        drag_mode="number",
        expected_interaction=interaction_fingerprint(src_row),
        expected_target_interaction=interaction_fingerprint(dst_row),
    ) is None
    assert cd.validate_cached_act_command(
        claim,
        nonce="dn1",
        operation="drag",
        target=1,
        value=None,
        drag_target=2,
        drag_selectors=("1", "2"),
        drag_mode="label",
        expected_interaction=None,
        expected_target_interaction=None,
    )["reason"] == "nonce_payload_mismatch"


def test_ct13_act_preflight_refusals() -> None:
    cl_inst = BridgeClient("http://127.0.0.1:8385")
    cl_inst.instance_id = "other"
    assert cd.decide_act_preflight(
        cl_inst, {"instance_id": "i1", "reset_generation": 0}, nonce="n1", target=1,
    )[0]["reason"] == "stale_game_instance"

    cl = BridgeClient("http://127.0.0.1:8385")
    assert cd.decide_act_preflight(
        cl,
        {"instance_id": "i1", "reset_generation": 0, "decision": {"instance_id": "i1", "reset_generation": 0, "request_id": "r2"}},
        nonce="n1", target=1,
        expected_decision={"instance_id": "i1", "reset_generation": 0, "request_id": "r1"},
    )[0]["reason"] == "timeline_superseded"
    assert cd.decide_act_preflight(
        cl, {"instance_id": "i1", "reset_generation": 0}, nonce="n1", target=1,
        expected_snapshot={"different": True},
    )[0]["reason"] == "stale_numbered_surface"

    same_drag_state = {
        "game_state": {
            "interactions": [{"id": "same", "index": 1, "type": "drag", "operations": ["drag_source", "drop_target"]}]
        }
    }
    assert cd.decide_act_preflight(
        cl, same_drag_state, nonce="n1", operation="drag", target=1, drag_target=1,
    )[0]["reason"] == "drag_same_endpoint"
    assert cd.decide_act_preflight(
        cl, {"game_state": {"interactions": []}}, nonce="n1", operation="adjust", target=1, value=0.4,
    )[0]["reason"] == "adjust_target_unavailable"


def test_ct13b_act_submission_outcomes() -> None:
    cl = BridgeClient("http://127.0.0.1:8385")
    cmd = {"name": "act", "nonce": "n1", "reset_generation": 1, "args": {"index": 1}}
    acc = cd.decide_act_submission_outcome(
        cl, 200, {"transaction_state": "accepted", "action_id": 9},
        command=cmd, nonce="n1", operation="act", target=1,
        uncertain_before=False, attempt_not_sent=False, retried=True, previously_refused=None,
    )
    assert acc["_retried_after_transport_timeout"] is True and "n1" in cl._accepted_act_commands

    cl_ns = BridgeClient("http://127.0.0.1:8385")
    writes: list[int] = []
    cl_ns._continuation_writer = lambda: writes.append(1)  # type: ignore[attr-defined]
    cl_ns._act_decision_deadlines["n1"] = (100.0, 100.0)
    not_sent = cd.decide_act_submission_outcome(
        cl_ns, 0, {"request_not_sent": True, "reason": "request_timeout"},
        command=cmd, nonce="n1", operation="drag", target=1,
        uncertain_before=False, attempt_not_sent=True, retried=False,
        previously_refused={"error": "Rate limited."},
    )
    assert (
        "n1" in cl_ns._retained_drag_commands
        and "n1" not in cl_ns._act_decision_deadlines
        and len(writes) == 1
        and "Rate limited. The retry was not sent." in not_sent["error"]
    )

    cl_busy = BridgeClient("http://127.0.0.1:8385")
    busy = cd.decide_act_submission_outcome(
        cl_busy, 503, {"error": "reservation_busy", "retryable": True},
        command=cmd, nonce="n1", operation="drag", target=1,
        uncertain_before=False, attempt_not_sent=False, retried=False, previously_refused=None,
    )
    assert busy["reason"] == "reservation_busy" and "n1" in cl_busy._retained_drag_commands

    http403 = cd.decide_act_submission_outcome(
        BridgeClient("http://127.0.0.1:8385"), 403, {"error": "forbidden"},
        command=cmd, nonce="n1", operation="act", target=1,
        uncertain_before=False, attempt_not_sent=False, retried=False, previously_refused=None,
    )
    assert http403["transaction_state"] == "failed" and http403["delivery"] == DELIVERY_NOT_SENT

    cl_unc = BridgeClient("http://127.0.0.1:8385")
    unc = cd.decide_act_submission_outcome(
        cl_unc, 500, {"error": "boom"},
        command=dict(cmd, reset_generation=2), nonce="n1", operation="act", target=1,
        uncertain_before=False, attempt_not_sent=False, retried=True, previously_refused=None,
    )
    assert unc["delivery"] == DELIVERY_UNKNOWN and "n1" in cl_unc._uncertain_act_commands


def test_ct14_input_masked_projection_and_preflight() -> None:
    sel, probe = cd.select_input_request_id(
        request_id=None, continuation={"body": {"request_id": "r1", "text": "old"}},
        expected_request_id="r2", last_request_id="r1", wanted_text="new",
    )
    assert sel == "r2" and probe is False
    sel2, probe2 = cd.select_input_request_id(
        request_id=None, continuation={"body": {"request_id": "r1"}},
        expected_request_id=None, last_request_id="r3", wanted_text="abc",
    )
    assert sel2 == "r1" and probe2 is True

    m_typing = cd.build_masked_input_observation({"request_id": "r1", "status": "resolved", "success": True, "ended_while_typing": True})
    assert "ended the previous masked input during typing" in m_typing["message"]
    m_altered = cd.build_masked_input_observation({"request_id": "r1", "status": "resolved", "success": True, "text_altered": True})
    assert "accepted a different value" in m_altered["message"]
    m_link = cd.build_masked_input_observation({"request_id": "r1", "status": "pending", "external_link_returned": True})
    assert m_link["urls"] == ["[masked]"] and m_link["input_pending"] is True
    m_unc = cd.build_masked_input_observation({"request_id": "r1", "status": "cancelled", "outcome_unconfirmed": True})
    assert m_unc["previous_input_outcome_unconfirmed"] is True

    ref_out, _ = cd.decide_new_input_preflight(
        {}, is_outage=True, request_id=None, expected_request_id=None,
        wanted_text="hi", attempt_id="a1", act_tool_name="act()", wait_tool_name="wait()",
    )
    assert ref_out["reason"] == "bridge_unavailable"
    ref_choice, _ = cd.decide_new_input_preflight(
        {"pending_request": {"type": "choice_request", "id": "c1"}}, is_outage=False,
        request_id=None, expected_request_id=None, wanted_text="hi", attempt_id="a1",
        act_tool_name="act()", wait_tool_name="wait()",
    )
    assert "choice menu is active" in ref_choice["error"]
    ref_changed, _ = cd.decide_new_input_preflight(
        {"pending_request": {"type": "input_request", "id": "r2"}, "instance_id": "i1", "reset_generation": 0},
        is_outage=False, request_id=None, expected_request_id="r1", wanted_text="hi",
        attempt_id="a1", act_tool_name="act()", wait_tool_name="wait()",
    )
    assert ref_changed["reason"] == "input_prompt_changed"

    cl_u = BridgeClient("http://127.0.0.1:8385")
    cl_u._pending_input = {"submitted": True}
    act_u, user_done = cd.decide_input_poll_outcome(
        cl_u,
        {"request_id": "r1", "status": "resolved", "success": True, "resolved_by": "user", "value": "Hero", "instance_id": "i1", "reset_generation": 0},
        continuation=cl_u._pending_input,
        body={"request_id": "r1", "instance_id": "i1", "reset_generation": 0},
        wanted_text="Agent",
        payload_known=True,
    )
    assert act_u == "return" and cl_u._pending_input is None and '"Hero"' in user_done["message"]


def test_ct15_command_runtimeerror_recover_exception() -> None:
    exc = RuntimeError("disk fault")
    assert cd.recover_command_exception(
        exc,
        cmd_name="save",
        original_command={},
        prior_nonce=None,
        response={},
    ) is None
    ret_rec = cd.recover_command_exception(
        exc,
        cmd_name="save",
        original_command={"nonce": "sn1"},
        prior_nonce=None,
        response={"command_result": {"nonce": "sn1", "command": "save", "ok": True}},
    )
    assert ret_rec is not None and "receipt is retained" in ret_rec["warning"]
    ref_rec = cd.recover_command_exception(
        exc,
        cmd_name="save",
        original_command={"nonce": "sn1"},
        prior_nonce=None,
        response={"accepted": False, "mutation_may_have_applied": False, "reason": "queue_full"},
    )
    assert ref_rec is not None and "command was refused" in ref_rec["warning"]
    unc_rec = cd.recover_command_exception(
        exc,
        cmd_name="save",
        original_command={"nonce": "sn1"},
        prior_nonce=None,
        response={},
    )
    assert unc_rec is not None and unc_rec["reason"] == "command_observation_failed"

    watches = cd.update_command_receipt_watches(
        {},
        cmd_name="save",
        args={"name": "s1"},
        result={"command_nonce": "sn1", "outcome_unconfirmed": True, "command_retired": True, "pending": False},
    )
    assert watches == {"sn1": "save#unconfirmed-shown"}

    tagged, clear_load, next_watches = cd.compute_late_command_receipt_tags(
        [
            {"type": "command_result", "command": "load", "nonce": "ln1", "success": False},
            {"type": "command_result", "command": "save", "nonce": "sn1", "ok": False, "delivery": "sent", "execution_applied": False},
        ],
        pending_load={"nonce": "ln1"},
        watches={"sn1": "save#unconfirmed-shown", "ln1": "load"},
    )
    assert clear_load is True
    assert tagged[1]["late_command_result"] is True
    assert "sn1" not in next_watches

    assert cd.should_prefetch_during_command_wait(
        {"type": "command_result", "late_command_result": True},
        command="save",
        after_seq=5,
    ) is True


def test_ct15_command_should_prefetch_during() -> None:
    assert cd.should_prefetch_during_command_wait(
        {"type": "choice_request", "_seq": 8},
        command="save",
        after_seq=5,
        matched_result_seq=7,
    ) is True
    assert cd.should_prefetch_during_command_wait(
        {"type": "dialogue", "_seq": 4},
        command="load",
        after_seq=5,
    ) is False

    cont: dict[str, Any] = {"nonce": "ln2"}
    step_perm = cd.decide_load_readiness_step(
        BridgeClient("http://127.0.0.1:8385"),
        nonce="ln2",
        state={"instance_id": "i1", "reset_generation": 1, "context": {"save_permission": "trust_token"}},
        continuation=cont,
        rows=[],
        receipts=[],
        left=None,
    )
    assert step_perm is not None and step_perm["reason"] == "load_permission_required"


# ---------------------------------------------------------------------------
# 4. Zero-Socket In-Memory BridgeClient <-> BridgeHandler Integration Tests
# ---------------------------------------------------------------------------


def test_ct16_in_memory_transport_auth_json_nan_and_backoff_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct16").install(monkeypatch)
    try:
        client, shim, gs = transport.provision_slot("owned-alpha")
        assert gs is not None and client.is_up() is True

        # Non-finite float rejected locally in BridgeClient._request_once (400 invalid_payload)
        nan_code, nan_payload = client._request_once(
            "POST",
            client._url("/config"),
            {"config": {"auto_advance_delay": float("nan")}},
        )
        assert nan_code == 400 and nan_payload["reason"] == "invalid_payload"

        # Retryable 503 write refusal backs off deterministically on the virtual clock
        transport.add_fault(
            "custom_http",
            method="POST",
            path_endswith="/config",
            status=503,
            payload={"error": "reservation_busy", "retryable": True},
            count=2,
        )
        before_mono = transport.clock.monotonic()
        cfg_res = client.set_config({"auto_advance": True})
        assert cfg_res["ok"] is True
        assert transport.clock.monotonic() - before_mono == pytest.approx(0.15)

        # Truncated JSON reply and mid-body timeout mark bridge up with reply_started=True
        transport.add_fault("truncated_body", method="GET", path_endswith="/status")
        c_trunc, p_trunc = client._get("/status")
        assert c_trunc == 0 and p_trunc["reason"] == "unreadable_reply" and p_trunc["reply_started"] is True

        transport.add_fault("read_timeout_during_body", method="GET", path_endswith="/status")
        c_rto, p_rto = client._get("/status")
        assert c_rto == 0 and p_rto["reason"] == "request_timeout" and p_rto["reply_started"] is True

        # Three consecutive pre-connect refusals trip _bridge_up -> False, then status probe reconnects
        transport.add_fault("connect_refused", method="GET", path_endswith="/status", count=3)
        for _ in range(3):
            assert client.is_up() is False
        assert client._bridge_up is False and client.bridge_unreachable() is True
        assert client.is_up() is True
        assert client._bridge_up is True and client._reconnected is True
        _ = shim
    finally:
        transport.close()


def test_ct17_in_memory_act_transaction_lost_reply_retry_and_scoped_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct17").install(monkeypatch)
    try:
        client, shim, gs = transport.provision_slot("owned-act")
        assert gs is not None
        shim.push_request({
            "id": "req-choice-1",
            "type": "choice_request",
            "choices": [{"label": "Open door"}, {"label": "Leave"}],
        })
        shim.push_event({
            "type": "game_state",
            "interactions": [
                {"id": "c0", "index": 1, "type": "choice", "display_label": "Open door", "action_strs": ["Return(0)"]},
                {"id": "c1", "index": 2, "type": "choice", "display_label": "Leave", "action_strs": ["Return(1)"]},
            ],
        })

        # Lose the HTTP reply AFTER BridgeHandler commits the act transaction!
        transport.add_fault("post_commit_timeout", method="POST", path_endswith="/command", count=1)
        ack = client.act_transaction(1, action_nonce="act-nonce-1")
        assert ack["action_nonce"] == "act-nonce-1"
        assert ack["_retried_after_transport_timeout"] is True
        assert ack["deduplicated"] is True

        dispatched = shim.poll_command()
        assert dispatched is not None and dispatched["nonce"] == "act-nonce-1"
        action_id = ack["action_id"]
        shim.push_event({
            "type": "command_result",
            "command": "act",
            "nonce": "act-nonce-1",
            "action_id": action_id,
            "success": True,
            "execution_applied": True,
        })
        shim.push_event({
            "type": "dialogue",
            "speaker": "Guide",
            "text": "The door swings open.",
            "action_id": action_id,
        })
        shim.push_request({
            "id": "req-choice-2",
            "type": "choice_request",
            "choices": [{"label": "Step inside"}, {"label": "Step back"}],
        })

        drained = client.wait(timeout=5.0)
        assert any(e.get("text") == "The door swings open." for e in drained.events)
        assert "act-nonce-1" not in client._active_action_nonces
    finally:
        transport.close()


def test_ct18_in_memory_input_text_and_load_readiness_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct18").install(monkeypatch)
    try:
        client, shim, gs = transport.provision_slot("owned-input-load")
        assert gs is not None
        shim.push_request({
            "id": "inp-1",
            "type": "input_request",
            "prompt": "Enter character name:",
        })

        def _auto_complete_shim_work(method: str, path_q: str, status: int, _out: bytes) -> None:
            if method == "POST" and path_q.endswith("/act") and status == 200:
                act_item = shim.poll_action("inp-1")
                if act_item is not None:
                    shim.push_event({
                        "type": "input_resolved",
                        "request_id": "inp-1",
                        "input_nonce": act_item["input_nonce"],
                        "success": True,
                        "resolved_by": "external",
                        "value": act_item["text"],
                    })
            if method == "POST" and path_q.endswith("/command") and status == 200:
                cmd = shim.poll_command()
                if cmd is not None and cmd.get("name") == "load":
                    nonce = cmd["nonce"]
                    shim.timeline_serial += 1
                    shim.push_event({
                        "type": "command_result",
                        "command": "load",
                        "nonce": nonce,
                        "restore_id": "rest-1",
                        "slot": "1-1",
                        "success": True,
                        "presentation_ready": False,
                    })
                    shim.push_event({
                        "type": "game_resumed",
                        "reason": "load",
                        "command_nonce": nonce,
                        "restore_id": "rest-1",
                        "timeline_serial": shim.timeline_serial,
                    })
                    shim.push_event({
                        "type": "load_ready",
                        "command_nonce": nonce,
                        "restore_id": "rest-1",
                        "screen_content": {"screens": ["choice"], "texts": ["Loaded"], "main_menu": False, "buttons": []},
                        "game_state": {"stats": {}},
                        "pending_request": {"type": "choice_request", "id": "m-loaded", "choices": ["Continue", "Stop"]},
                    })

        transport.after_dispatch_hooks.append(_auto_complete_shim_work)

        inp_res = client.input_text("Rowan", expected_request_id="inp-1", timeout=5.0)
        assert inp_res["ok"] is True and inp_res["confirmed"] is True
        assert client._acted_request_id == "inp-1"

        load_res = client.command("load", slot="1-1")
        assert load_res["ok"] is True and load_res["confirmation"] == "load_ready"
        assert client.reconcile_after_load(load_res) is True
    finally:
        transport.close()


# ---------------------------------------------------------------------------
# 5. Hypothesis Property & Stateful Specs
# ---------------------------------------------------------------------------


@settings(max_examples=40)
@given(
    rows=st.lists(
        st.fixed_dictionaries({
            "_source_id": st.sampled_from(["s1", "s2"]),
            "_source_seq": st.integers(min_value=1, max_value=30),
            "late_delivery": st.booleans(),
        }),
        max_size=18,
    )
)
def test_ct19_property_story_ordered_preserves_elements_and_late_source_monotonicity(
    rows: list[dict[str, Any]],
) -> None:
    tagged = [dict(r, idx=i) for i, r in enumerate(rows)]
    ordered = cd.story_ordered(tagged)
    assert sorted(r["idx"] for r in ordered) == list(range(len(tagged)))
    for pos, item in enumerate(ordered):
        if item["late_delivery"]:
            later_same = [
                prev
                for prev in ordered[:pos]
                if prev["_source_id"] == item["_source_id"]
            ]
            assert all(prev["_source_seq"] <= item["_source_seq"] for prev in later_same)


@settings(max_examples=40)
@given(
    old_cursor=st.one_of(st.none(), st.integers(min_value=0, max_value=40)),
    floor=st.integers(min_value=1, max_value=50),
    held_min=st.one_of(st.none(), st.integers(min_value=1, max_value=50)),
    abandoned=st.one_of(st.none(), st.integers(min_value=1, max_value=50)),
)
def test_ct20_property_unread_transcript_gap_partitions_disjoint_ranges(
    old_cursor: int | None,
    floor: int,
    held_min: int | None,
    abandoned: int | None,
) -> None:
    gap, trimmed = cd.compute_unread_transcript_gap(
        cursor=old_cursor or 0,
        reset_gap_cursor=old_cursor,
        reset_gap_held_min=held_min,
        abandoned_story_floor=abandoned,
        data={"transcript_floor": floor},
    )
    if gap is not None:
        assert 1 <= gap[0] <= gap[1] <= floor - 1
    if trimmed is not None:
        assert 1 <= trimmed[0] <= trimmed[1] <= floor - 1
    if gap is not None and trimmed is not None:
        assert trimmed[1] < gap[0]


class _ClientWatchAndGapStateMachine(RuleBasedStateMachine):
    """Stateful model checking command receipt watches and reset-gap invariants."""

    def __init__(self) -> None:
        super().__init__()
        self.watches: dict[str, str] = {}
        self.pending_load: dict[str, Any] | None = None
        self.delivered_final: set[str] = set()

    @rule(
        nonce=st.sampled_from(["n1", "n2", "n3", "n4"]),
        cmd=st.sampled_from(["save", "load", "rewind"]),
        retired=st.booleans(),
    )
    def register_unconfirmed_command(self, nonce: str, cmd: str, retired: bool) -> None:
        res = {
            "command_nonce": nonce,
            "outcome_unconfirmed": True,
            "command_retired": retired,
            "pending": not retired,
        }
        self.watches = cd.update_command_receipt_watches(
            self.watches,
            cmd_name=cmd,
            args={"slot": "1-1"},
            result=res,
        )
        if retired:
            self.delivered_final.add(nonce)
        else:
            self.delivered_final.discard(nonce)
        if cmd == "load":
            self.pending_load = {"nonce": nonce}

    @rule(
        nonce=st.sampled_from(["n1", "n2", "n3", "n4"]),
        cmd=st.sampled_from(["save", "load", "rewind"]),
        success=st.booleans(),
    )
    def emit_late_receipt(self, nonce: str, cmd: str, success: bool) -> None:
        ev = {
            "type": "command_result",
            "command": cmd,
            "nonce": nonce,
            "ok": success,
            "success": success,
            "delivery": "sent",
            "execution_applied": success,
        }
        tagged, clear_load, self.watches = cd.compute_late_command_receipt_tags(
            [ev],
            pending_load=self.pending_load,
            watches=self.watches,
        )
        if clear_load:
            self.pending_load = None
        if tagged[0].get("late_command_result"):
            assert not (cmd == "load" and success is True)

    @invariant()
    def watches_remain_valid_for_persistence(self) -> None:
        validated = cd.command_receipt_watches(self.watches)
        assert validated == self.watches


TestClientWatchStateMachine = _ClientWatchAndGapStateMachine.TestCase
TestClientWatchStateMachine.settings = settings(max_examples=30, stateful_step_count=15)


# ---------------------------------------------------------------------------
# 6. Exhaustive Boundary, Boolean-Evidence & Caller-Seam Contract Tests
# ---------------------------------------------------------------------------


def test_ct21_boundary_limits_and_full_refusal_field_equality() -> None:
    base_cmd = {
        "name": "save",
        "instance_id": "i1",
        "reset_generation": 0,
        "command_replay_epoch": 0,
    }
    exact_64 = {f"n{i}": dict(base_cmd, nonce=f"n{i}") for i in range(64)}
    assert len(cd.command_continuation_metadata(exact_64)) == 64

    exact_128 = {f"k{i}": "save" for i in range(127)}
    exact_128["n" * 256] = "s" * 128
    assert len(cd.command_receipt_watches(exact_128)) == 128

    save_ref = cd._save_preflight_refusal({"reason": "save_protocol_unverified"}, "sn-1")
    assert (
        save_ref["ok"] is False
        and save_ref["success"] is False
        and save_ref["confirmed"] is False
        and save_ref["acceptance_unknown"] is True
        and save_ref["mutation_may_have_applied"] is True
        and save_ref["retry_safe"] is False
    )
    assert cd._unconfirmed_check("save", {"state": "suspended", "journal": {"error": 123}}) == (
        "once delivery recovers, list saves"
    )
    rej = cd._bridge_rejection({"reason": "x"}, "failed", "cn-1")
    assert rej["ok"] is False and rej["success"] is False

    obs = cd._command_observation_unavailable({"reason": "other"}, "cn-2")
    assert (
        obs["ok"] is False
        and obs["success"] is False
        and obs["confirmed"] is False
        and obs["submission_attempted"] is False
        and obs["outcome_unconfirmed"] is True
        and obs["mutation_may_have_applied"] is True
        and obs["retry_safe"] is False
        and obs["pending"] is False
    )
    ended = cd._ended_command_result("save", "cn-3")
    assert (
        ended["ok"] is False
        and ended["success"] is False
        and ended["confirmed"] is False
        and ended["command_retired"] is True
        and ended["pending"] is False
        and ended["execution_pending"] is False
        and ended["outcome_unconfirmed"] is True
        and ended["mutation_may_have_applied"] is True
        and ended["retry_safe"] is False
    )

    snap = cd.actionable_state_snapshot({
        "screen": None,
        "game_state": {
            "interactions": [
                "bad-item",
                {"id": "1", "type": "choice", "label": "Go", "action_strs": ["Return(1)"]},
            ]
        },
    })
    assert snap is not None
    assert cd.actionable_snapshots_equivalent(snap, None) is False
    assert cd.actionable_snapshots_equivalent(snap, snap) is True

    assert cd._bridge_url_is_local("http://[::1") is False
    assert cd._is_dynamic_slot_selector("123") is False
    assert cd._is_dynamic_slot_selector(0) is False
    assert cd._load_retry_mismatch("ln")["retry_safe"] is False


def test_ct22_nvl_continue_button_screen() -> None:
    assert cd._nvl_continue_button({
        "buttons": [
            {"screen": "nvl", "label": "Continue", "actions": ["ChoiceReturn"]},
            {"screen": "other", "label": "Skip", "actions": ["Jump"]},
        ]
    }) is None
    only_nvl = cd._nvl_continue_button({
        "buttons": [
            {"screen": "nvl", "label": "Continue", "actions": ["ChoiceReturn"]},
            {"screen": "other", "label": "Skip", "actions": ["NullAction"]},
        ]
    })
    assert only_nvl is not None and only_nvl["screen"] == "nvl"

    assert cd._screen_read_caught_up({"transcript": [], "transcript_floor": 5}, 5) is True
    assert cd._screen_read_caught_up({"transcript": [], "transcript_floor": 6}, 5) is False
    assert cd._screen_read_caught_up({"transcript": [{"_seq": 1}], "transcript_floor": 1}, 5) is False
    assert cd._screen_read_caught_up({"transcript": [], "transcript_floor": None}, 0) is True

    assert cd._only_playback_shortcuts({"buttons": []}, {"playback_status": "invalid"}) is False
    frame = {
        "playback_status": {
            "line_awaits_click": False,
            "native_afm_enabled": True,
            "mode": "native",
            "auto_advance_requested": True,
        }
    }
    mixed_btns = {
        "buttons": [
            {"label": "Disabled", "disabled": True, "actions": ["Return(1)"]},
            {"screen": "quick_menu", "label": "Auto", "actions": ["Preference"]},
        ]
    }
    assert cd._only_playback_shortcuts(mixed_btns, frame) is True
    assert cd._only_playback_shortcuts(
        {"buttons": [{"screen": "hud", "label": "Map", "actions": ["Return('map')"]}]},
        frame,
    ) is False


def test_ct22_nvl_read_through_screen_decision() -> None:
    base_snap = {
        "transcript": [],
        "transcript_floor": 3,
        "screen": {
            "timeline_serial": 1,
            "_shim_instance": "s1",
            "buttons": [
                "not-a-dict",
                {"screen": "topics", "id": "t1", "label": "Ask", "actions": ["Return('ask')"]},
            ],
        },
        "game_state": {
            "_seq": 5,
            "timeline_serial": 1,
            "_shim_instance": "s1",
            "awaited_screens": ["topics"],
            "interactions": [
                {"source": "button", "type": "info", "screen": "topics", "id": "t1", "display_label": "Ask"},
                {
                    "source": "button",
                    "type": "choice",
                    "screen": "topics",
                    "id": "t1",
                    "display_label": "Ask",
                    "action_strs": ["Return('ask')"],
                },
            ],
        },
    }
    assert cd._read_through_screen_decision(base_snap, latest_line=4, cursor=5) is True
    assert cd._read_through_screen_decision(base_snap, latest_line=5, cursor=5) is False
    no_match_sb = dict(base_snap, game_state=dict(base_snap["game_state"], screen_buttons=[]))
    assert cd._read_through_screen_decision(no_match_sb, latest_line=4, cursor=5) is False
    wrong_screen_choice = dict(
        base_snap,
        screen={
            "timeline_serial": 1,
            "_shim_instance": "s1",
            "buttons": [{"screen": "hud", "id": "t1", "label": "Ask", "actions": ["Return('ask')"]}],
        },
        game_state=dict(
            base_snap["game_state"],
            interactions=[{
                "source": "button",
                "type": "choice",
                "screen": "hud",
                "id": "t1",
                "display_label": "Ask",
                "action_strs": ["Return('ask')"],
            }],
        ),
    )
    assert cd._read_through_screen_decision(wrong_screen_choice, latest_line=4, cursor=5) is False


def test_ct23_gaps_transcript_gap_story_ordered() -> None:
    assert cd.transcript_gap(None, 4, "trim", held_min_seq=4) == (1, 3)
    assert cd.transcript_gap(None, 5, "reset", held_min_seq=3) == (3, 4)

    ordered = cd.story_ordered([
        "raw",
        {"late_delivery": True, "_source_id": "s1", "_source_seq": "bad"},
        {"_source_id": "s1", "_source_seq": 2, "tag": "first"},
        {"_source_id": "s1", "_source_seq": 2, "late_delivery": True, "tag": "tie-second"},
    ])
    tags = [r["tag"] for r in ordered if isinstance(r, dict) and "tag" in r]
    assert tags == ["first", "tie-second"]

    assert "HTTP None" in cd.story_read_failure_text(None, False)
    assert "123" not in cd.story_read_failure_text({"http_status": 500, "reason": 123}, False)
    assert "HTTP 500)" in cd.story_read_failure_text({"http_status": 500, "reason": ""}, False)
    assert "custom" in cd.story_read_failure_text({"http_status": 500, "reason": "custom"}, False)
    assert cd._superseded_reply()[1]["retryable"] is False

    h1 = cd.drag_fingerprint_hash({"b": "\u00e9", "a": 1})
    h2 = cd.drag_fingerprint_hash({"a": 1, "b": "\u00e9"})
    import hashlib as _hl
    assert h1 == h2 == _hl.sha256(b'{"a":1,"b":"\\u00e9"}').hexdigest()

    ep1 = cd.state_read_error_payload(500, {"error": "explicit"})
    ep2 = cd.state_read_error_payload(500, {"error": ""})
    assert ep1 is not None and ep1["ok"] is False and ep1["success"] is False and ep1["error"] == "explicit"
    assert ep2 is not None and ep2["error"] == "Game state could not be read."

    assert cd.compute_reset_gap_bounds(
        True,
        0,
        [{"_seq": "x", "type": "dialogue"}, {"_seq": 0, "type": "dialogue"}, {"_seq": 1, "type": "dialogue"}],
        None,
        None,
        None,
    ) == (None, 1, 1)

    gap, trimmed = cd.compute_unread_transcript_gap(
        cursor=0,
        reset_gap_cursor=2,
        reset_gap_held_min=None,
        abandoned_story_floor=4,
        data={"transcript_floor": 5},
    )
    assert trimmed == (3, 3) and gap == (4, 4)
    notices = cd.build_transcript_gap_notices(5, gap, trimmed)
    assert notices[0]["_seq"] == 4 and notices[1]["_seq"] == 4

    assert cd.compute_seen_events_cursor(
        2, {"event_counter": 5}, None,
        allow_rewind=False, require_decision=False, preserve_story_after_pending=True,
    ) == 5
    assert cd.compute_seen_events_cursor(
        2, {"event_counter": 5}, {"_seq": 0},
        allow_rewind=False, require_decision=True, preserve_story_after_pending=True,
    ) == 5


def test_ct23_gaps_bridgeclient_record_delivered_action() -> None:
    cl_z = BridgeClient("http://127.0.0.1:8385")
    cl_z.instance_id, cl_z._instance_reset_generation = "i1", 1
    cl_z._record_delivered_action_events([(1, 5)])
    cl_z.see_visuals = cl_z._see_visuals_observed = cl_z._reading_position_lost = True
    cl_z._command_receipt_watches = {"w1": "save"}
    assert cd.decide_instance_rebind(
        cl_z,
        {"instance_id": "i1", "reset_generation": 2, "restoration": {"instance_id": "i1", "reset_generation": 2, "boundary_seq": 0}},
    ) is True
    assert cl_z.cursor == 0 and cl_z._command_receipt_watches == {"w1": "save"}

    cl_l0 = BridgeClient("http://127.0.0.1:8385")
    cl_l0.instance_id, cl_l0._instance_reset_generation = "i1", 1
    cl_l0._record_delivered_action_events([(1, 4), (1, 5)])
    cl_l0._pending_load = {"nonce": "L", "instance_id": "i1"}
    assert cd.decide_instance_rebind(
        cl_l0,
        {"instance_id": "i1", "reset_generation": 2, "restoration": {"instance_id": "i1", "reset_generation": 2, "boundary_seq": 5}},
    ) is True
    assert cl_l0.cursor == 4 and cl_l0._delivered_action_events == {(1, 4)}

    cl_np = BridgeClient("http://127.0.0.1:8385")
    cl_np.instance_id, cl_np._instance_reset_generation, cl_np.cursor = "i1", 1, 3
    cl_np._record_delivered_action_events([(1, 5)])
    cl_np.see_visuals = cl_np._see_visuals_observed = cl_np._reading_position_lost = True
    assert cd.decide_instance_rebind(
        cl_np,
        {"instance_id": "i2", "reset_generation": 0, "transcript_floor_reason": "reset", "transcript_floor": 5},
    ) is True
    assert (
        cl_np.see_visuals is False
        and cl_np._see_visuals_observed is False
        and cl_np._reading_position_lost is False
        and cl_np._delivered_action_events == set()
    )


def test_ct24_pending_load_reconcile_and_source_window_edges() -> None:
    p_base = {"nonce": "L1", "prior_restore_id": "r0", "start_seq": 5, "restore_id": "r1"}
    assert cd.reconcile_pending_load_on_state(
        p_base, {"restoration_invalidations": ["bad", {"command_nonce": "other"}]},
        identity="i1", generation=1,
    ) == p_base
    assert cd.reconcile_pending_load_on_state(
        {"nonce": "L1", "start_seq": None},
        {"restoration": {"instance_id": "i1", "reset_generation": 1, "restore_id": "r2", "command_nonce": "L2", "boundary_seq": 9}},
        identity="i1", generation=1,
    ) is not None
    for rest in (
        {"instance_id": "i1", "reset_generation": 1, "restore_id": "r2", "command_nonce": "L2", "boundary_seq": 5},
        {"instance_id": "i1", "reset_generation": 1, "restore_id": "r1", "command_nonce": "L1", "ready": True, "applied": True, "boundary_seq": 0},
        {"instance_id": "i1", "reset_generation": 1, "restore_id": "r-diff", "command_nonce": "L1", "ready": True, "applied": True, "boundary_seq": 6},
    ):
        assert cd.reconcile_pending_load_on_state(
            p_base, {"restoration": rest}, identity="i1", generation=1
        ) == p_base

    assert cd.partition_rendered_action_prefetch(
        [{"action_id": 2, "_seq": 0, "type": "screen_text"}], 2
    ) == ([], [])
    def_view = cd.build_unresolved_action_view("n0")
    assert def_view["pending"] is True and def_view["transaction_state"] == "acceptance_unknown"
    hb = cd.hold_back_unprefetched_receipt({"transaction_state": "settled"})
    assert hb["story_prefix_unavailable"] is True and hb["pending"] is True

    assert cd.compute_receipt_source_window(
        {"_source_id": "s1", "_source_seq": 3},
        [
            {"_source_id": "other", "_source_seq": 99},
            {"_source_id": "s1", "_source_seq": "bad"},
            {"_source_id": "s1", "_source_seq": 3},
            {"_source_id": "s1", "_source_seq": 8},
        ],
    ) == ("s1", 3, 8)
    assert cd.should_renew_applied_action_age(
        is_active=True, stale_transaction=False, transaction_state="applied",
        revealed_action_id=0, delivered_events=[{"type": "dialogue", "text": "a", "action_id": 0, "_seq": 1}],
    ) is False
    assert cd.should_renew_applied_action_age(
        is_active=True, stale_transaction=False, transaction_state="applied",
        revealed_action_id=2, delivered_events=[{"type": "dialogue", "text": "a", "action_id": 2, "_seq": 0}],
    ) is False


def test_ct24b_resubmission_validation_and_poll_error_flags() -> None:
    src_row = {
        "id": "s", "index": 1, "type": "drag", "display_label": "S", "screen": "board",
        "source": "button", "choice_index": None, "action_strs": ["d1"], "annotation": None,
        "binding_revision": 1, "binding_support": "snapshot", "control_id": "input:s",
        "operations": ["drag_source"],
    }
    dst_row = {
        "id": "d", "index": 2, "type": "drag", "display_label": "D", "screen": "board",
        "source": "button", "choice_index": None, "action_strs": ["d2"], "annotation": None,
        "binding_revision": 1, "binding_support": "snapshot", "control_id": "input:d",
        "operations": ["drop_target"],
    }
    dec = {
        "instance_id": "inst-1",
        "reset_generation": 1,
        "request_id": "r1",
        "surface": "surf-1",
        "target_occurrences": {decision_target_key(src_row): 1},
    }
    st_cur = {"decision": dec, "game_state": {"interactions": [src_row, dst_row]}}
    drag_cmd = {
        "args": {
            "operation": "drag",
            "target_id": "d",
            "expected_interaction": interaction_fingerprint(src_row),
            "expected_target_interaction": interaction_fingerprint(dst_row),
            "decision": dec,
            "decision_kind": "numbered",
        }
    }
    assert cd.validate_uncertain_act_resubmission(drag_cmd, st_cur, now_mono=9.9, decision_deadline=10.0) is True
    st_changed_surf = {"decision": dict(dec, surface="surf-2"), "game_state": {"interactions": [src_row, dst_row]}}
    assert cd.validate_uncertain_act_resubmission(drag_cmd, st_changed_surf, now_mono=9.9, decision_deadline=10.0) is False
    target_cmd = {"args": dict(drag_cmd["args"], decision_kind="target")}
    assert cd.validate_uncertain_act_resubmission(target_cmd, st_changed_surf, now_mono=9.9, decision_deadline=10.0) is True
    assert cd.validate_uncertain_act_resubmission(drag_cmd, st_cur, now_mono=10.0, decision_deadline=10.0) is False
    assert cd.validate_uncertain_act_resubmission({}, st_cur, now_mono=1.0, decision_deadline=10.0) is False
    assert cd.validate_uncertain_act_resubmission(
        {"args": dict(drag_cmd["args"], target_id="missing")}, st_cur, now_mono=1.0, decision_deadline=10.0
    ) is False
    assert cd.validate_uncertain_act_resubmission(
        {"args": dict(drag_cmd["args"], expected_target_interaction={"id": "wrong"})},
        st_cur, now_mono=1.0, decision_deadline=10.0,
    ) is False

    cl = BridgeClient("http://127.0.0.1:8385")
    _, _, e500 = cd.classify_transaction_poll_error(cl, 500, {}, action_nonce="n", latest=None)
    assert e500 is not None and e500["pending"] is True
    _, _, e410 = cd.classify_transaction_poll_error(cl, 410, {}, action_nonce="n", latest=None)
    assert e410["pending"] is True and e410["recovery_required"] is True and e410["retry_safe"] is False
    _, _, e0_down = cd.classify_transaction_poll_error(
        cl, 0, {"reason": "bridge_unreachable"}, action_nonce="n", latest={"transaction_state": "applied"},
    )
    assert e0_down is not None and e0_down["pending"] is True
    _, tx409, _ = cd.classify_transaction_poll_error(
        cl, 409, {"reason": "nonce_family_mismatch"}, action_nonce="n", latest=None,
    )
    assert tx409["pending"] is False
    cl._auto_action_nonce_retired["n-ret"] = "outcome_unconfirmed"
    d_ret, _, _ = cd.classify_transaction_poll_error(cl, 404, {}, action_nonce="n-ret", latest=None)
    assert d_ret == "finish"
    _, tx404_np, _ = cd.classify_transaction_poll_error(
        cl, 404, {}, action_nonce="n", latest=None, unknown_is_pending=False,
    )
    assert tx404_np["retry_safe"] is False


def test_ct25_act_reason_validate_arguments() -> None:
    assert cd.validate_act_arguments("drag", "a", True, None, None)["reason"] == "invalid_drag_target"
    assert cd.validate_act_arguments("drag", "a", "   ", None, None)["reason"] == "invalid_drag_target"
    assert cd.validate_act_arguments("adjust", 1, None, "bad", None)["reason"] == "invalid_adjustment_value"

    fp_a = {"id": "a"}
    fp_b = {"id": "b"}
    raw_drag_cache = {
        "args": {
            "operation": "drag",
            "id": "a",
            "target_id": "b",
            "source_selector": "a",
            "target_selector": "b",
            "expected_interaction": fp_a,
            "expected_target_interaction": fp_b,
        }
    }
    assert cd.validate_cached_act_command(
        raw_drag_cache, nonce="n", operation="drag", target="a", value=None,
        drag_target="b", drag_selectors=None, drag_mode="auto",
        expected_interaction=None, expected_target_interaction=fp_b,
    ) is None
    assert cd.validate_cached_act_command(
        raw_drag_cache, nonce="n", operation="drag", target="a", value=None,
        drag_target="b", drag_selectors=None, drag_mode="auto",
        expected_interaction=None, expected_target_interaction={"id": "wrong"},
    )["reason"] == "nonce_payload_mismatch"
    assert cd.validate_cached_act_command(
        {"args": {"operation": "act", "index": 1}}, nonce="n", operation="act",
        target=2, value=None, drag_target=None, drag_selectors=None, drag_mode="auto",
        expected_interaction=None, expected_target_interaction=None,
    )["reason"] == "nonce_payload_mismatch"
    assert cd.validate_cached_act_command(
        {"args": {"operation": "act", "label": "Talk"}}, nonce="n", operation="act",
        target="Talk", value=None, drag_target=None, drag_selectors=None, drag_mode="auto",
        expected_interaction=None, expected_target_interaction=None,
    ) is None
    assert cd.validate_cached_act_command(
        {"args": {"operation": "act", "label": "Talk"}}, nonce="n", operation="act",
        target="Leave", value=None, drag_target=None, drag_selectors=None, drag_mode="auto",
        expected_interaction=None, expected_target_interaction=None,
    )["reason"] == "nonce_payload_mismatch"
    assert cd.validate_cached_act_command(
        {"args": {"operation": "adjust", "index": 1, "value": 0.5}}, nonce="n", operation="adjust",
        target=1, value=0.8, drag_target=None, drag_selectors=None, drag_mode="auto",
        expected_interaction=None, expected_target_interaction=None,
    )["reason"] == "nonce_payload_mismatch"


def test_ct25_act_bridgeclient_pending_decide() -> None:
    bkw: dict[str, Any] = dict(nonce="n1", target="src", operation="drag", drag_target="dst", now_wall=10.0)
    cl_i = BridgeClient("http://127.0.0.1:8385")
    cl_i.instance_id = "old"
    assert cd.decide_act_preflight(cl_i, {"instance_id": "new"}, **bkw)[0]["pending"] is False
    cl = BridgeClient("http://127.0.0.1:8385")
    assert cd.decide_act_preflight(
        cl, {"decision": {"request_id": "r2"}},
        **dict(bkw, expected_decision={"request_id": "r1"}),
    )[0]["pending"] is False
    assert cd.decide_act_preflight(cl, {}, **dict(bkw, expected_snapshot={"x": 1}))[0]["pending"] is False
    assert cd.decide_act_preflight(
        cl, {"game_state": {"interactions": []}},
        **dict(bkw, operation="act", drag_target=None, expected_interaction={"id": "a"}),
    )[0]["pending"] is False
    assert cd.decide_act_preflight(
        cl, {"game_state": {"interactions": [{"index": 2, "id": ""}]}},
        **dict(bkw, target=1, drag_target=2),
    )[0]["reason"] == "drag_target_unavailable"
    assert cd.decide_act_preflight(
        cl, {"game_state": {"interactions": [{"id": "dst", "disabled": True, "operations": ["drop_target"]}]}},
        **bkw,
    )[0]["reason"] == "unsupported_operation"
    assert cd.decide_act_preflight(
        cl,
        {"game_state": {"interactions": [
            {"id": "src", "type": "drag", "disabled": True, "operations": ["drag_source"]},
            {"id": "dst", "type": "drag", "operations": ["drop_target"]},
        ]}},
        **bkw,
    )[0]["reason"] == "unsupported_operation"
    assert cd.decide_act_preflight(
        cl, {"game_state": {"interactions": [{"id": "dst", "type": "drag", "operations": ["drop_target"]}]}},
        **bkw,
    )[0]["reason"] == "drag_source_unavailable"
    _, ok_cmd = cd.decide_act_preflight(
        cl,
        {"decision": {"id": "d"}, "game_state": {"interactions": [
            {"id": "src", "type": "drag", "operations": ["drag_source"], "_request_only": True},
            {"id": "dst", "type": "drag", "operations": ["drop_target"]},
        ]}},
        **bkw,
    )
    assert ok_cmd is not None and "expected_interaction" not in ok_cmd["args"]
    assert ok_cmd["args"]["decision_kind"] == "target"
    assert ok_cmd["args"]["source_selector"] == "src"
    assert cd.decide_act_preflight(
        cl, {"game_state": {"interactions": [{"index": 1, "id": ""}]}},
        **dict(bkw, operation="adjust", target=1, drag_target=None, value=1.0),
    )[0]["reason"] == "adjust_target_unavailable"


def test_ct25b_act_submission_outcome_branches() -> None:
    cmd = {"name": "act", "nonce": "n1", "reset_generation": 0, "args": {"index": 1}}
    cl_ok = BridgeClient("http://127.0.0.1:8385")
    rep_ok = cd.decide_act_submission_outcome(
        cl_ok, 409, {"action_nonce": "n1", "deduplicated": True, "transaction_state": "rejected"},
        command=cmd, nonce="n1", operation="act", target=1, uncertain_before=False,
        attempt_not_sent=False, retried=False, previously_refused=None,
    )
    assert "_retried_after_transport_timeout" not in rep_ok and "n1" in cl_ok._accepted_act_commands

    for bad_rep in (
        {"action_nonce": "other", "deduplicated": True, "transaction_state": "rejected"},
        {"action_nonce": "n1", "deduplicated": False, "transaction_state": "rejected"},
        {"action_nonce": "n1", "deduplicated": True, "transaction_state": "applied"},
    ):
        cl_bad = BridgeClient("http://127.0.0.1:8385")
        cl_bad._act_decision_deadlines["n1"] = (10.0, 10.0)
        out = cd.decide_act_submission_outcome(
            cl_bad, 409, bad_rep, command=cmd, nonce="n1", operation="act", target=1,
            uncertain_before=False, attempt_not_sent=False, retried=False, previously_refused=None,
        )
        assert out == bad_rep and "n1" not in cl_bad._act_decision_deadlines

    cl_d1 = BridgeClient("http://127.0.0.1:8385")
    cl_d1._act_decision_deadlines["n1"] = (10.0, 10.0)
    cd.decide_act_submission_outcome(
        cl_d1, 409, {"reason": "action_in_flight"}, command=cmd, nonce="n1", operation="drag",
        target=1, uncertain_before=False, attempt_not_sent=False, retried=False, previously_refused=None,
    )
    assert "n1" in cl_d1._retained_drag_commands and "n1" not in cl_d1._act_decision_deadlines
    cl_d2 = BridgeClient("http://127.0.0.1:8385")
    cd.decide_act_submission_outcome(
        cl_d2, 409, {"reason": "stale_surface"}, command=cmd, nonce="n1", operation="drag",
        target=1, uncertain_before=False, attempt_not_sent=False, retried=False, previously_refused=None,
    )
    assert "n1" not in cl_d2._retained_drag_commands

    cl_ns = BridgeClient("http://127.0.0.1:8385")
    ns_cancel = cd.decide_act_submission_outcome(
        cl_ns, 0, {"request_not_sent": True, "reason": "call_cancelled"}, command=cmd, nonce="n1",
        operation="act", target=1, uncertain_before=False, attempt_not_sent=True, retried=False,
        previously_refused=None,
    )
    assert (
        ns_cancel["reason"] == "call_cancelled_before_submission"
        and ns_cancel["pending"] is False
        and ns_cancel["accepted"] is False
        and ns_cancel["not_applied"] is True
        and ns_cancel["acceptance_unknown"] is False
        and "n1" not in cl_ns._retained_drag_commands
    )

    cl_busy = BridgeClient("http://127.0.0.1:8385")
    cl_busy._act_decision_deadlines["n1"] = (10.0, 10.0)
    busy = cd.decide_act_submission_outcome(
        cl_busy, 503, {"error": "reservation_busy", "retryable": True}, command=cmd, nonce="n1",
        operation="act", target=1, uncertain_before=False, attempt_not_sent=False, retried=False,
        previously_refused=None,
    )
    assert (
        "n1" not in cl_busy._act_decision_deadlines
        and "n1" not in cl_busy._retained_drag_commands
        and busy["pending"] is False
        and busy["retry_safe"] is True
        and busy["acceptance_unknown"] is False
        and busy["mutation_may_have_applied"] is False
    )

    cl_404 = BridgeClient("http://127.0.0.1:8385")
    cl_404._act_decision_deadlines["n1"] = (10.0, 10.0)
    h404 = cd.decide_act_submission_outcome(
        cl_404, 404, {}, command=cmd, nonce="n1", operation="act", target=1,
        uncertain_before=False, attempt_not_sent=False, retried=False, previously_refused=None,
    )
    assert "n1" not in cl_404._act_decision_deadlines and h404["success"] is False and "HTTP 404" in h404["error"]

    for code_u, unc_b in ((0, False), (500, False), (403, True)):
        cl_u = BridgeClient("http://127.0.0.1:8385")
        u = cd.decide_act_submission_outcome(
            cl_u, code_u, {}, command=cmd, nonce="n1", operation="act", target=1,
            uncertain_before=unc_b, attempt_not_sent=False, retried=False, previously_refused=None,
        )
        assert u["pending"] is True and u["retry_safe"] is False and "n1" in cl_u._uncertain_act_commands


def test_ct26_input_preflight_masked_and_poll_outcome_full_matrix() -> None:
    unav = cd.build_input_unavailable_reply("r1")
    assert (
        unav["ok"] is False
        and unav["success"] is False
        and unav["confirmed"] is False
        and unav["input_pending"] is False
        and unav["retry_safe"] is False
        and unav["outcome_unconfirmed"] is True
    )

    m_fail = cd.build_masked_input_observation({
        "request_id": "r1", "status": "resolved", "success": False, "text_altered": True,
    })
    assert m_fail["previous_input_confirmed"] is False and "different value" not in m_fail["message"]
    assert m_fail["masked"] is True and "Read state before submitting" in m_fail["message"]
    m_canc = cd.build_masked_input_observation({
        "request_id": "r1", "status": "cancelled", "outcome_unconfirmed": False,
    })
    assert m_canc["previous_input_outcome_unconfirmed"] is False
    m_link = cd.build_masked_input_observation({
        "request_id": "r1", "status": "pending", "external_link_returned": True,
    })
    assert m_link["external_link_returned"] is True and m_link["opened"] is False

    r_out, _ = cd.decide_new_input_preflight(
        {}, is_outage=True, request_id=None, expected_request_id=None,
        wanted_text="a", attempt_id="a1", act_tool_name="act", wait_tool_name="wait",
    )
    assert r_out["confirmed"] is False and r_out["accepted"] is False and r_out["retry_safe"] is True
    r_ch, _ = cd.decide_new_input_preflight(
        {"pending_request": {"type": "choice_request", "id": "c1"}}, is_outage=False,
        request_id="c1", expected_request_id=None, wanted_text="a", attempt_id="a1",
        act_tool_name="act", wait_tool_name="wait",
    )
    assert r_ch["accepted"] is False and r_ch["retry_safe"] is False
    _, b_old = cd.decide_new_input_preflight(
        {"pending_request": {"type": "choice_request", "id": "c1"}, "instance_id": "i1", "reset_generation": 0},
        is_outage=False, request_id="r-old", expected_request_id=None, wanted_text="a",
        attempt_id="a1", act_tool_name="act", wait_tool_name="wait",
    )
    assert b_old is not None and b_old["request_id"] == "r-old"
    for bad_st in ({"instance_id": "", "reset_generation": 0}, {"instance_id": "i1", "reset_generation": None}):
        r_id, _ = cd.decide_new_input_preflight(
            bad_st, is_outage=False, request_id="r1", expected_request_id=None,
            wanted_text="a", attempt_id="a1", act_tool_name="act", wait_tool_name="wait",
        )
        assert r_id["reason"] == "input_identity_unavailable" and r_id["confirmed"] is False


def test_ct26b_input_poll_outcome_terminal_branches() -> None:
    body = {"request_id": "r1", "instance_id": "i1", "reset_generation": 0}
    cl_mm = BridgeClient("http://127.0.0.1:8385")
    cl_mm._pending_input = {"submitted": False, "body": body}
    _, mm = cd.decide_input_poll_outcome(
        cl_mm, {"request_id": "r2", "status": "pending"}, continuation=cl_mm._pending_input,
        body=body, wanted_text="x", payload_known=True, created_here=True,
    )
    assert cl_mm._pending_input is None and mm["ok"] is False and mm["confirmed"] is False and mm["input_pending"] is True

    cl_att = BridgeClient("http://127.0.0.1:8385")
    cl_att._pending_input = {"submitted": False, "body": body}
    _, att_mm = cd.decide_input_poll_outcome(
        cl_att,
        {"request_id": "r1", "status": "pending", "masked": True, "input_nonce": "in1", "resolved_by": "external"},
        continuation=cl_att._pending_input, body=body, wanted_text="x", payload_known=True, created_here=True,
    )
    assert cl_att._pending_input is None and att_mm["reason"] == "input_attempt_mismatch" and att_mm["input_pending"] is True

    cl_del = BridgeClient("http://127.0.0.1:8385")
    cl_del._delivered_input_results = ["in1"]
    cont_del: dict[str, Any] = {"submitted": False, "body": body}
    act_del, _ = cd.decide_input_poll_outcome(
        cl_del,
        {"request_id": "r1", "status": "pending", "masked": True, "input_nonce": "in1", "resolved_by": "external"},
        continuation=cont_del, body=body, wanted_text="x", payload_known=True,
    )
    assert act_del == "continue_pending" and cont_del["submitted"] is True

    for sup_out in (
        {"request_id": "r1", "status": "resolved", "instance_id": "i2", "reset_generation": 0},
        {"request_id": "r1", "status": "resolved", "instance_id": "i1", "reset_generation": 1},
    ):
        cl_sup = BridgeClient("http://127.0.0.1:8385")
        cl_sup._pending_input = {"submitted": True, "body": body}
        _, sup = cd.decide_input_poll_outcome(
            cl_sup, sup_out, continuation=cl_sup._pending_input, body=body,
            wanted_text="x", payload_known=True,
        )
        assert cl_sup._pending_input is None and sup["ok"] is False and sup["confirmed"] is False

    _, usr = cd.decide_input_poll_outcome(
        BridgeClient("http://127.0.0.1:8385"),
        {"request_id": "r1", "status": "resolved", "success": True, "resolved_by": "user", "value": "Ren\u00e9", "instance_id": "i1", "reset_generation": 0},
        continuation={"submitted": True}, body=body, wanted_text="x", payload_known=True,
    )
    assert usr["ok"] is False and usr["confirmed"] is True and usr["input_applied"] is False and "Ren\u00e9" in usr["message"]
    _, usr_masked = cd.decide_input_poll_outcome(
        BridgeClient("http://127.0.0.1:8385"),
        {"request_id": "r1", "status": "resolved", "success": True, "resolved_by": "user", "value": "sec", "masked": True, "instance_id": "i1", "reset_generation": 0},
        continuation={"submitted": True}, body=body, wanted_text="x", payload_known=True,
    )
    assert "sec" not in usr_masked["message"]


def test_ct26c_input_poll_outcome_unverified_pending_and_unknown_branches() -> None:
    body = {"request_id": "r1", "instance_id": "i1", "reset_generation": 0}
    for unv_out in (
        {"request_id": "r1", "status": "resolved", "success": True, "resolved_by": "external", "instance_id": "i1", "reset_generation": 0},
        {"request_id": "r1", "status": "resolved", "success": True, "input_nonce": "n", "resolved_by": "other", "instance_id": "i1", "reset_generation": 0},
    ):
        cl_unv = BridgeClient("http://127.0.0.1:8385")
        cl_unv._pending_input = {"submitted": True}
        _, unv = cd.decide_input_poll_outcome(
            cl_unv, unv_out, continuation=cl_unv._pending_input, body=body,
            wanted_text="x", payload_known=True,
        )
        assert cl_unv._pending_input is None and unv["ok"] is False and unv["confirmed"] is False

    cl_c = BridgeClient("http://127.0.0.1:8385")
    cl_c._pending_input = {"submitted": True}
    _, canc = cd.decide_input_poll_outcome(
        cl_c,
        {"request_id": "r1", "status": "cancelled", "reason": "Enter ran", "instance_id": "i1", "reset_generation": 0},
        continuation=cl_c._pending_input, body=body, wanted_text="x", payload_known=True,
    )
    assert cl_c._pending_input is None and canc["error"] == "Enter ran"
    _, sup_term = cd.decide_input_poll_outcome(
        BridgeClient("http://127.0.0.1:8385"),
        {"request_id": "r1", "status": "superseded", "reason": "menu", "instance_id": "i1", "reset_generation": 0},
        continuation={"submitted": True}, body=body, wanted_text="x", payload_known=True,
    )
    assert "error" not in sup_term

    cl_end = BridgeClient("http://127.0.0.1:8385")
    cl_end._pending_input = {"submitted": True}
    _, end_p = cd.decide_input_poll_outcome(
        cl_end, {"request_id": "r1", "status": "pending", "reservation_ended": True},
        continuation=cl_end._pending_input, body=body, wanted_text="x", payload_known=True,
    )
    assert cl_end._pending_input is None and end_p["reason"] == "input_outcome_unknown"

    for cur_sup in (
        {"request_id": "r1", "status": "pending", "current_instance_id": "i2", "current_reset_generation": None},
        {"request_id": "r1", "status": "pending", "current_instance_id": None, "current_reset_generation": 3},
    ):
        cl_cs = BridgeClient("http://127.0.0.1:8385")
        cl_cs._pending_input = {"submitted": True}
        _, cs = cd.decide_input_poll_outcome(
            cl_cs, cur_sup, continuation=cl_cs._pending_input, body=body,
            wanted_text="x", payload_known=True,
        )
        assert cl_cs._pending_input is None and cs["ok"] is False and cs["confirmed"] is False

    cont_blk: dict[str, Any] = {"submitted": False}
    _, blk = cd.decide_input_poll_outcome(
        BridgeClient("http://127.0.0.1:8385"),
        {"request_id": "r1", "status": "pending", "blocked": "Modal active", "current_instance_id": None, "current_reset_generation": None},
        continuation=cont_blk, body=body, wanted_text="x", payload_known=True,
    )
    assert cont_blk["submitted"] is True and blk["ok"] is True and blk["accepted"] is True and blk["input_pending"] is True

    cont_mp: dict[str, Any] = {"submitted": False}
    _, m_pend = cd.decide_input_poll_outcome(
        BridgeClient("http://127.0.0.1:8385"),
        {"request_id": "r1", "status": "pending", "masked": True, "attempt_matches": True},
        continuation=cont_mp, body=body, wanted_text="x", payload_known=False,
    )
    assert cont_mp["submitted"] is True and m_pend["masked"] is True

    cl_uu = BridgeClient("http://127.0.0.1:8385")
    cl_uu._pending_input = {"submitted": False}
    _, unk_unsent = cd.decide_input_poll_outcome(
        cl_uu, {"request_id": "r1", "status": "unknown", "reservation_ended": "no"},
        continuation=cl_uu._pending_input, body=body, wanted_text="x", payload_known=True,
    )
    assert cl_uu._pending_input is None and unk_unsent["input_pending"] is False and unk_unsent["retry_safe"] is True

    cl_us = BridgeClient("http://127.0.0.1:8385")
    cl_us._pending_input = {"submitted": True}
    _, unk_sent = cd.decide_input_poll_outcome(
        cl_us, {"request_id": "r1", "status": "unknown"},
        continuation=cl_us._pending_input, body=body, wanted_text="x", payload_known=True,
    )
    assert cl_us._pending_input is not None and unk_sent["input_pending"] is True


def test_ct27_load_build_pending_success() -> None:
    lp_unapplied = cd.build_load_pending_result("ln1", {}, read_failed=False)
    assert (
        lp_unapplied["ok"] is False
        and lp_unapplied["success"] is False
        and lp_unapplied["confirmed"] is False
        and "_tool_error" not in lp_unapplied
        and lp_unapplied["applied"] is False
        and lp_unapplied["presentation_ready"] is False
        and lp_unapplied["pending"] is True
        and lp_unapplied["retry_safe"] is False
        and lp_unapplied["acceptance_unknown"] is True
        and lp_unapplied["mutation_may_have_applied"] is True
    )
    lp_applied = cd.build_load_pending_result("ln1", {"applied": True}, read_failed=True)
    assert lp_applied["_tool_error"] is True and lp_applied["acceptance_unknown"] is False

    exc = RuntimeError("boom")
    r_ref = cd.recover_command_exception(
        exc, cmd_name="save", original_command={"nonce": "n1"}, prior_nonce=None,
        response={"accepted": False, "mutation_may_have_applied": False},
    )
    assert r_ref["ok"] is False and r_ref["success"] is False
    r_unc = cd.recover_command_exception(
        exc, cmd_name="save", original_command={"nonce": "n1"}, prior_nonce=None,
        response={"accepted": False, "mutation_may_have_applied": True},
    )
    assert (
        r_unc["reason"] == "command_observation_failed"
        and r_unc["ok"] is False
        and r_unc["success"] is False
        and r_unc["outcome_unconfirmed"] is True
        and r_unc["mutation_may_have_applied"] is True
        and r_unc["retry_safe"] is False
    )

    assert cd.update_command_receipt_watches(
        {}, cmd_name="set", args={}, result={"command_nonce": "n1", "outcome_unconfirmed": True}
    ) == {}
    assert "n1" in cd.update_command_receipt_watches(
        {}, cmd_name="set", args={"value": 1}, result={"command_nonce": "n1", "outcome_unconfirmed": True}
    )
    assert "n1" in cd.update_command_receipt_watches(
        {}, cmd_name="set", args={"changes": {}}, result={"command_nonce": "n1", "outcome_unconfirmed": True}
    )
    assert cd.update_command_receipt_watches(
        {}, cmd_name="save", args={}, result={"command_nonce": 123, "outcome_unconfirmed": True}
    ) == {}
    full_128 = {f"w{i}": "save" for i in range(128)}
    evicted = cd.update_command_receipt_watches(
        full_128, cmd_name="save", args={}, result={"command_nonce": "w_new", "outcome_unconfirmed": True}
    )
    assert len(evicted) == 128 and "w0" not in evicted and "w_new" in evicted


def test_ct27_load_compute_late_command_receipt() -> None:
    tagged, _, watches_after = cd.compute_late_command_receipt_tags(
        [
            {"type": "load_ready", "command_nonce": "ln1"},
            {"type": "load_ready", "command_nonce": "sn1"},
            {"type": "command_result", "command": "load", "nonce": "ln2", "success": True},
            {"type": "command_result", "command": "load", "nonce": "ln2", "success": False, "delivery": "sent", "execution_applied": False},
        ],
        pending_load=None,
        watches={"ln1": "load", "sn1": "save", "ln2": "load"},
    )
    assert "ln1" not in watches_after and watches_after.get("sn1") == "save"
    assert "late_command_result" not in tagged[2] and tagged[3]["late_command_result"] is True

    assert cd.should_prefetch_during_command_wait(
        {"type": "choice_request", "_seq": 9}, command="act", after_seq=1, matched_result_seq=5
    ) is False
    assert cd.should_prefetch_during_command_wait(
        {"type": "choice_request", "_seq": 5}, command="save", after_seq=1, matched_result_seq=5
    ) is False
    assert cd.should_prefetch_during_command_wait(
        {"type": "dialogue", "_seq": 5}, command="load", after_seq=5
    ) is False
    assert cd.should_prefetch_during_command_wait(
        {"type": "dialogue", "_seq": 6}, command="load", after_seq=5
    ) is True


def test_ct27b_load_preflight_supersession_and_readiness_step_branches() -> None:
    cl = BridgeClient("http://127.0.0.1:8385")
    cl.instance_id, cl.cursor = "i1", 6
    invs = ["bad", {"command_nonce": "other"}, {"command_nonce": "ln1", "requested_slot": "1-1"}]
    assert cd.decide_load_command_preflight(
        cl, nonce_arg="ln1", args={"slot": "1-1"}, state={"restoration_invalidations": invs},
    )[1]["reason"] == "load_superseded"
    assert cd.decide_load_command_preflight(
        cl, nonce_arg="ln1", args={"slot": "1-2"}, state={"restoration_invalidations": invs},
    )[1]["reason"] == "load_retry_payload_mismatch"

    rest_base = {
        "command_nonce": "ln1", "restore_id": "r1", "instance_id": "i1",
        "reset_generation": 1, "ready": True, "applied": True, "boundary_seq": 4, "ready_seq": 6,
    }
    assert cd.decide_load_command_preflight(
        cl, nonce_arg="ln1", args={}, state={"reset_generation": 1, "restoration": dict(rest_base, boundary_seq=0)},
    )[0] == "wait_load"
    cl.cursor = 5
    assert cd.decide_load_command_preflight(
        cl, nonce_arg="ln1", args={}, state={"reset_generation": 1, "restoration": rest_base},
    )[0] == "wait_load"
    cl.cursor = 6
    _, obs_unapplied = cd.decide_load_command_preflight(
        cl, nonce_arg="ln1", args={}, state={"reset_generation": 1, "restoration": dict(rest_base, applied=False)},
    )
    assert obs_unapplied["_load_observed"] is True and obs_unapplied["pending"] is True
    _, obs_ready = cd.decide_load_command_preflight(
        cl, nonce_arg="ln1", args={}, state={"reset_generation": 1, "restoration": rest_base},
    )
    assert obs_ready["success"] is True and obs_ready["confirmed"] is True and obs_ready["applied"] is True

    assert cd.load_superseded_after_seq(None, [{"type": "game_started", "_seq": 5}]) is False
    assert cd.load_superseded_after_seq(5, [{"type": "game_started", "_seq": 5}]) is False
    assert cd.load_superseded_after_seq(5, [{"type": "game_started", "_seq": 6}]) is True
    assert cd.load_superseded_after_seq(5, [{"type": "left_to_title", "replay": True, "_seq": 6}]) is False
    assert cd.load_superseded_after_seq(5, [{"type": "left_to_title", "replay": False, "_seq": 6}]) is True
    assert cd.load_superseded_after_seq(5, [{"type": "game_resumed", "reason": "load", "_seq": 6}]) is False
    assert cd.load_superseded_after_seq(5, [{"type": "game_resumed", "reason": "rollback", "_seq": 6}]) is True

    cl_f = BridgeClient("http://127.0.0.1:8385")
    cl_f._pending_load = {"nonce": "ln1"}
    fail_step = cd.decide_load_readiness_step(
        cl_f, nonce="ln1", state={"instance_id": "i1"}, continuation={}, rows=[],
        receipts=[{"execution_pending": True, "success": False}, {"success": False, "reason": "missing"}],
        left=None,
    )
    assert cl_f._pending_load is None and fail_step["reason"] == "missing"

    cl_l = BridgeClient("http://127.0.0.1:8385")
    cl_l._pending_load = {"nonce": "ln1"}
    left_ready = cd.decide_load_readiness_step(
        cl_l, nonce="ln1", state={"instance_id": "i1", "reset_generation": 2}, continuation={}, rows=[],
        receipts=[{"success": True, "restore_id": "r1"}],
        left={"restore_id": "r1", "boundary_seq": 4, "ready": True},
    )
    assert (
        cl_l._pending_load is None
        and left_ready["left_after_ready"] == "superseded"
        and left_ready["confirmed"] is True
        and left_ready["applied"] is True
        and left_ready["presentation_ready"] is False
    )
    left_seq = cd.decide_load_readiness_step(
        cl_l, nonce="ln1", state={}, continuation={}, rows=[], receipts=[],
        left={"restore_id": "r1", "boundary_seq": 4, "ready": False, "ready_seq": 7, "superseded_by": "quit"},
    )
    assert left_seq["left_after_ready"] == "quit"
    left_before = cd.decide_load_readiness_step(
        cl_l, nonce="ln1", state={}, continuation={}, rows=[], receipts=[],
        left={"restore_id": "r1", "boundary_seq": 4},
    )
    assert left_before["left_before_ready"] == "superseded"


def test_ct27c_load_readiness_matching_competing_and_ended_branches() -> None:
    cl = BridgeClient("http://127.0.0.1:8385")
    cl._pending_load = {"nonce": "ln1"}
    sup_obs = cd.decide_load_readiness_step(
        cl, nonce="ln1",
        state={"restoration": {"restore_id": "r2", "command_nonce": "other"}},
        continuation={"observed_restoration": True},
        rows=[], receipts=[], left=None,
    )
    assert cl._pending_load is None and sup_obs["reason"] == "load_superseded"

    cl._pending_load = {"nonce": "ln1"}
    id_chg = cd.decide_load_readiness_step(
        cl, nonce="ln1",
        state={"restoration": {"restore_id": "r2", "command_nonce": "ln1"}},
        continuation={"restore_id": "r1"},
        rows=[], receipts=[], left=None,
    )
    assert (
        cl._pending_load is None
        and id_chg["reason"] == "load_identity_changed"
        and id_chg["ok"] is False
        and id_chg["outcome_unconfirmed"] is True
        and id_chg["mutation_may_have_applied"] is True
    )

    c_match: dict[str, Any] = {"receipt": {"old": 1}, "receipt_generation": 0}
    step_unapplied = cd.decide_load_readiness_step(
        cl, nonce="ln1",
        state={"instance_id": "i1", "reset_generation": 1, "restoration": {"restore_id": "r1", "command_nonce": "ln1", "applied": False, "boundary_seq": 0}},
        continuation=c_match, rows=[], receipts=[], left=None,
    )
    assert step_unapplied is None and c_match["observed_restoration"] is True and "receipt" not in c_match

    cl._pending_load = {"nonce": "ln1"}
    cl._prefetched_events = [{"_seq": 3, "type": "dialogue", "text": "drop"}, {"_seq": 6, "type": "dialogue", "text": "keep"}]
    step_ready = cd.decide_load_readiness_step(
        cl, nonce="ln1",
        state={"instance_id": "i1", "reset_generation": 1, "restoration": {"restore_id": "r1", "command_nonce": "ln1", "instance_id": "i1", "reset_generation": 1, "applied": True, "ready": True, "boundary_seq": 5}},
        continuation=c_match, rows=[], receipts=[], left=None,
    )
    assert (
        cl._pending_load is None
        and [e["_seq"] for e in cl._prefetched_events] == [6]
        and step_ready["confirmed"] is True
        and step_ready["applied"] is True
        and step_ready["presentation_ready"] is True
    )

    assert cd.decide_load_readiness_step(
        cl, nonce="ln1",
        state={"restoration": {"restore_id": "r0", "command_nonce": "other", "boundary_seq": 9}},
        continuation={"prior_restore_id": "r0", "start_seq": 2},
        rows=[], receipts=[], left=None,
    ) is None
    assert cd.decide_load_readiness_step(
        cl, nonce="ln1",
        state={"restoration": {"restore_id": "r2", "command_nonce": "other", "boundary_seq": 5}},
        continuation={"prior_restore_id": "r0", "start_seq": 5},
        rows=[], receipts=[], left=None,
    ) is None
    cl._pending_load = {"nonce": "ln1"}
    comp_sup = cd.decide_load_readiness_step(
        cl, nonce="ln1",
        state={"restoration": {"restore_id": "r2", "command_nonce": "other", "boundary_seq": 6}},
        continuation={"prior_restore_id": "r0", "start_seq": 5},
        rows=[], receipts=[], left=None,
    )
    assert cl._pending_load is None and comp_sup["reason"] == "load_superseded"

    cl._pending_load = {"nonce": "ln1"}
    ended = cd.decide_load_readiness_step(
        cl, nonce="ln1", state={"reservation_ended": True}, continuation={"applied": True},
        rows=[], receipts=[], left=None,
    )
    assert cl._pending_load is None and ended["presentation_ready"] is False

    perm = cd.decide_load_readiness_step(
        cl, nonce="ln1", state={"context": {"save_permission": "unknown_token"}},
        continuation={}, rows=[], receipts=[], left=None,
    )
    assert perm["ok"] is False and perm["pending"] is True and perm["presentation_ready"] is False


def test_ct28_client_caller_seams_reset_gap_and_observe_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct28").install(monkeypatch)
    try:
        client, shim, _ = transport.provision_slot("owned-seams-1")
        client._remember_reset_gap(
            True, 6, [{"_seq": 3, "type": "screen_content"}, {"_seq": 4, "type": "dialogue"}]
        )
        assert (
            client._reset_gap_cursor == 6
            and client._reset_read_held_min == 3
            and client._reset_gap_held_min == 4
        )

        client.instance_id = "inst-1"
        client._instance_reset_generation = 1
        client.cursor = 8
        client.see_visuals = True
        client._see_visuals_observed = True
        client._reading_position_lost = True
        client._prefetched_events = [{"_seq": 4, "type": "dialogue", "text": "abandoned"}]
        client._pending_load = {"nonce": "L1", "instance_id": "inst-1"}
        assert client._observe_instance({
            "instance_id": "inst-1",
            "reset_generation": 2,
            "restoration": {"instance_id": "inst-1", "reset_generation": 2, "boundary_seq": 7, "command_nonce": "other"},
        }) is True
        assert (
            client._reset_gap_held_min == 4
            and client.see_visuals is True
            and client._see_visuals_observed is True
            and client._reading_position_lost is True
            and client._load_parked_unread == [4]
        )

        assert client._observe_instance({
            "instance_id": "inst-1",
            "reset_generation": 2,
            "restoration": {
                "instance_id": "inst-1", "reset_generation": 2, "restore_id": "r1",
                "command_nonce": "L1", "ready": True, "applied": True, "boundary_seq": 7,
            },
        }) is False
        assert client._pending_load is None

        client._pending_load = {"nonce": "L-fail"}
        client._tag_late_command_receipts([
            {"type": "command_result", "command": "load", "nonce": "L-fail", "success": False}
        ])
        assert client._pending_load is None
        _ = shim
    finally:
        transport.close()


def test_ct28b_client_caller_seam_scoped_transaction_source_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct28b").install(monkeypatch)
    try:
        client, _shim, _ = transport.provision_slot("owned-seams-1b")
        client._hold_events([
            {"_seq": 11, "type": "narration", "text": "before", "_source_id": "s1", "_source_seq": 2},
            {"_seq": 12, "type": "narration", "text": "in-window", "_source_id": "s1", "_source_seq": 4},
            {"_seq": 13, "type": "narration", "text": "after", "_source_id": "s1", "_source_seq": 7},
            {"_seq": 14, "type": "narration", "text": "other-src", "_source_id": "s2", "_source_seq": 4},
        ])
        client.cursor = 20
        monkeypatch.setattr(
            client,
            "_get",
            lambda path, params=None, timeout=3.0: (
                (
                    200,
                    {
                        "transaction": {
                            "action_nonce": "n-win",
                            "action_id": 5,
                            "transaction_state": "settled",
                            "_source_id": "s1",
                            "_source_seq": 2,
                            "delivery_end": 1,
                            "events": [{
                                "_seq": 15, "type": "dialogue", "text": "owned",
                                "action_id": 5, "_source_id": "s1", "_source_seq": 5,
                            }],
                        }
                    },
                )
                if not (params or {}).get("ack")
                else (200, {"ok": True})
            ),
        )
        wr = client._wait_action_transaction("n-win", timeout=1.0, include_unowned_prefetch=False)
        assert [e.get("text") for e in wr.events] == ["in-window", "owned"]
    finally:
        transport.close()


def test_ct29_client_caller_seams_action_in_flight_input_probe_and_load_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct29").install(monkeypatch)
    try:
        client, shim, gs = transport.provision_slot("owned-seams-2")
        assert gs is not None
        shim.push_request({"id": "req-1", "type": "choice_request", "choices": [{"label": "Go"}, {"label": "Stay"}]})
        shim.push_event({
            "type": "game_state",
            "interactions": [
                {"id": "c0", "index": 1, "type": "choice", "display_label": "Go", "action_strs": ["Return(0)"]},
                {"id": "c1", "index": 2, "type": "choice", "display_label": "Stay", "action_strs": ["Return(1)"]},
            ],
        })

        transport.add_fault(
            "custom_http", method="POST", path_endswith="/command", status=409,
            payload={"reason": "action_in_flight", "blocking_action_nonce": "ghost-blocker", "admission_retry_after": 0.05},
            count=1,
        )
        ack = client.act_transaction(1, action_nonce="act-after-blocker")
        assert ack["transaction_state"] == "accepted" and ack["action_nonce"] == "act-after-blocker"
        assert "act-after-blocker" in client._active_action_nonces
        assert "act-after-blocker" in client._accepted_act_commands
        _ = shim.poll_command()
        gs.reset()

        shim.push_request({"id": "inp-old", "type": "input_request", "prompt": "Old?"})
        first_inp = client.input_text("First", expected_request_id="inp-old", wait=False, timeout=1.0)
        assert first_inp["request_id"] == "inp-old" and first_inp["input_pending"] is True
        act_old = shim.poll_action("inp-old")
        assert act_old is not None
        shim.push_event({
            "type": "input_resolved",
            "request_id": "inp-old",
            "input_nonce": act_old["input_nonce"],
            "success": True,
            "resolved_by": "external",
            "value": "First",
        })
        shim.push_request({"id": "inp-new", "type": "input_request", "prompt": "New?"})
        client.last_request_id = "inp-new"
        # A question that no read returned is not this answer's target.
        unseen = client.input_text("Fresh", wait=False, timeout=1.0)
        assert unseen.get("accepted") is not True and not unseen.get("input_pending"), unseen
        assert shim.poll_action("inp-new") is None
        assert client.pending()["id"] == "inp-new"
        res_probe = client.input_text("Fresh", wait=False, timeout=1.0)
        assert res_probe["request_id"] == "inp-new" and res_probe["input_pending"] is True

        client._pending_load = None
        monkeypatch.setattr(
            client, "_get",
            lambda path, params=None, timeout=2.0: (
                200,
                {
                    "instance_id": "inst-ov", "reset_generation": 1, "command_replay_epoch": 0,
                    "restoration": {"command_nonce": "ln-ov", "restore_id": "r-ov", "requested_slot": "1-4", "ready": False},
                },
            ),
        )
        captured_pending: list[Any] = []
        monkeypatch.setattr(
            client, "_wait_load_ready",
            lambda n, t: (captured_pending.append(dict(client._pending_load or {})) or {"ok": True, "nonce": n}),
        )
        out_load = client.command("load", _nonce="ln-ov")
        assert out_load["ok"] is True
        assert captured_pending == [{"nonce": "ln-ov", "instance_id": client.instance_id, "args": {"slot": "1-4"}}]
    finally:
        transport.close()


def test_ct30_standalone_decision_completeness_edges() -> None:
    assert cd.client_notice("gap", "txt", 3)["event_gap"] is True
    assert cd.WaitResult(events=["raw", {"type": "narration"}]).stream_closed is False
    assert cd.filter_rendered_action_receipt_events([
        {"type": "command_result", "late_command_result": False},
        {"type": "narration", "text": "keep"},
    ]) == [{"type": "narration", "text": "keep"}]
    hb_app = cd.hold_back_unprefetched_receipt({"transaction_state": "applied"})
    assert hb_app["pending"] is True and hb_app["story_prefix_unavailable"] is True
    assert cd.compute_receipt_source_window(
        {"_source_id": "s1", "_source_seq": None}, [{"_source_id": "s1", "_source_seq": 4}]
    ) == ("s1", None, 4)

    _, tx404_np, _ = cd.classify_transaction_poll_error(
        BridgeClient("http://127.0.0.1:8385"), 404, {}, action_nonce="n", latest=None,
        unknown_is_pending=False,
    )
    assert tx404_np["pending"] is False

    cmd = {"name": "act", "nonce": "n1", "reset_generation": 0}
    ns = cd.decide_act_submission_outcome(
        BridgeClient("http://127.0.0.1:8385"), 0, {"request_not_sent": True, "reason": "cancelled"},
        command=cmd, nonce="n1", operation="act", target=1, uncertain_before=False,
        attempt_not_sent=True, retried=False, previously_refused=None,
    )
    assert ns["mutation_may_have_applied"] is False
    unc = cd.decide_act_submission_outcome(
        BridgeClient("http://127.0.0.1:8385"), 500, {}, command=cmd, nonce="n1",
        operation="act", target=1, uncertain_before=False, attempt_not_sent=False,
        retried=False, previously_refused=None,
    )
    assert unc["mutation_may_have_applied"] is True

    assert cd.select_input_request_id(
        request_id=None, continuation={"body": {"request_id": "r1", "text": "same"}},
        expected_request_id="r2", last_request_id="r1", wanted_text="same",
    ) == ("r1", False)
    assert cd.select_input_request_id(
        request_id=None, continuation={"body": {"request_id": "r1", "text": "same"}},
        expected_request_id="r2", last_request_id="r2", wanted_text="same",
    ) == ("r2", False)

    m_obs = cd.build_masked_input_observation({"request_id": "r1", "status": "pending"})
    assert (
        m_obs["ok"] is False
        and m_obs["success"] is False
        and m_obs["confirmed"] is False
        and m_obs["accepted"] is False
        and m_obs["execution_applied"] is False
        and m_obs["retry_safe"] is False
    )
    r_ch, _ = cd.decide_new_input_preflight(
        {"pending_request": {"type": "choice_request", "id": "c1"}}, is_outage=False,
        request_id=None, expected_request_id=None, wanted_text="a", attempt_id="a1",
        act_tool_name="act", wait_tool_name="wait",
    )
    assert r_ch["confirmed"] is False
    r_chg, _ = cd.decide_new_input_preflight(
        {"pending_request": {"type": "input_request", "id": "r2"}, "instance_id": "i1", "reset_generation": 0},
        is_outage=False, request_id=None, expected_request_id="r1", wanted_text="a",
        attempt_id="a1", act_tool_name="act", wait_tool_name="wait",
    )
    assert (
        r_chg["confirmed"] is False
        and r_chg["accepted"] is False
        and r_chg["retry_safe"] is True
        and r_chg["mutation_may_have_applied"] is False
    )


def test_ct30b_standalone_input_and_watch_edges() -> None:
    body = {"request_id": "r1", "instance_id": "i1", "reset_generation": 0}
    cl_pm = BridgeClient("http://127.0.0.1:8385")
    cl_pm._pending_input = {"submitted": False}
    _, pm = cd.decide_input_poll_outcome(
        cl_pm, {"request_id": "r1", "status": "pending", "submitted_text": "other"},
        continuation=cl_pm._pending_input, body=body, wanted_text="mine", payload_known=True,
        created_here=True,
    )
    assert cl_pm._pending_input is None and pm["reason"] == "input_payload_mismatch"

    cl_ef = BridgeClient("http://127.0.0.1:8385")
    cl_ef._pending_input = {"submitted": True}
    _, ext_first = cd.decide_input_poll_outcome(
        cl_ef,
        {"request_id": "r1", "status": "resolved", "success": True, "resolved_by": "external", "input_nonce": "in1", "masked": True, "attempt_matches": True, "instance_id": "i1", "reset_generation": 0},
        continuation=cl_ef._pending_input, body=body, wanted_text="x", payload_known=False,
    )
    assert (
        cl_ef._pending_input is None
        and cl_ef._delivered_input_results == ["in1"]
        and cl_ef._acted_request_id == "r1"
        and ext_first["reason"] == "input_continuation_observed"
        and ext_first["_input_outcome_replayed"] is False
    )
    _, ext_known = cd.decide_input_poll_outcome(
        BridgeClient("http://127.0.0.1:8385"),
        {"request_id": "r1", "status": "resolved", "success": True, "resolved_by": "external", "input_nonce": "in1", "masked": True, "attempt_matches": True, "instance_id": "i1", "reset_generation": 0},
        continuation={"submitted": True}, body=body, wanted_text="x", payload_known=True,
    )
    assert ext_known["reason"] == "input_resolved" and ext_known["ok"] is True
    assert cd.validate_act_arguments(
        operation="adjust", target=1, value=10**400, drag_target=None, action_nonce=None,
    )["reason"] == "invalid_adjustment_value"
    _, ext_rep = cd.decide_input_poll_outcome(
        cl_ef,
        {"request_id": "r1", "status": "resolved", "success": True, "resolved_by": "external", "input_nonce": "in1", "masked": True, "instance_id": "i1", "reset_generation": 0},
        continuation={"submitted": True}, body=body, wanted_text="x", payload_known=False,
    )
    assert cl_ef._delivered_input_results == ["in1"] and ext_rep["_input_outcome_replayed"] is True

    assert cd.update_command_receipt_watches(
        {"n1": "save"}, cmd_name="save", args={},
        result={"command_nonce": "n1", "type": "command_result", "ok": True},
    ) == {}
    assert cd.update_command_receipt_watches(
        {"n1": "save"}, cmd_name="save", args={},
        result={"command_nonce": "n1", "type": "other", "ok": True},
    ) == {"n1": "save"}

    t1, cl1, w1 = cd.compute_late_command_receipt_tags(
        [{"type": "command_result", "command": "save", "nonce": "sn1", "outcome_unconfirmed": True, "command_retired": True, "pending": False}],
        pending_load=None,
        watches={"sn1": "save"},
    )
    assert cl1 is False and t1[0]["late_command_result"] is True and w1["sn1"] == "save#unconfirmed-shown"
    t2, _, _ = cd.compute_late_command_receipt_tags(
        [{"type": "command_result", "command": "save", "nonce": "sn1", "outcome_unconfirmed": True, "command_retired": True, "pending": False}],
        pending_load=None,
        watches=w1,
    )
    assert "late_command_result" not in t2[0]


def test_ct30c_standalone_load_preflight_and_readiness_edges() -> None:
    cl_lp = BridgeClient("http://127.0.0.1:8385")
    cl_lp.instance_id, cl_lp.cursor = "i1", 6
    assert cd.decide_load_command_preflight(
        cl_lp, nonce_arg=None, args={"slot": "1-1"},
        state={"restoration": {"restore_id": "r1", "ready": True}},
    )[0] == "proceed"
    _, obs_match = cd.decide_load_command_preflight(
        cl_lp, nonce_arg="ln1", args={"slot": "1-1"},
        state={"reset_generation": 1, "restoration": {
            "command_nonce": "ln1", "restore_id": "r1", "requested_slot": "1-1",
            "instance_id": "i1", "reset_generation": 1, "ready": True, "applied": True,
            "boundary_seq": 4, "ready_seq": 6,
        }},
    )
    assert obs_match["_load_observed"] is True

    c_app: dict[str, Any] = {}
    assert cd.decide_load_readiness_step(
        cl_lp, nonce="ln1", state={"instance_id": "i1"}, continuation=c_app,
        rows=[], receipts=[{"success": True}], left=None,
    ) is None and c_app["applied"] is True
    assert cd.decide_load_readiness_step(
        cl_lp, nonce="ln1",
        state={
            "instance_id": "i1", "reset_generation": 1, "status": "running", "transcript": [{"_seq": 1}],
            "restoration": {"restore_id": "r1", "command_nonce": "ln1", "instance_id": "i1", "reset_generation": 1, "applied": True, "ready": True},
        },
        continuation={}, rows=[], receipts=[], left=None,
    ) is None
    r_done = cd.decide_load_readiness_step(
        cl_lp, nonce="ln1",
        state={
            "instance_id": "i1", "reset_generation": 1, "status": "running", "transcript": [{"_seq": 1}],
            "restoration": {"restore_id": "r1", "command_nonce": "ln1", "instance_id": "i1", "reset_generation": 1, "applied": True, "ready": True, "boundary_seq": 3},
        },
        continuation={}, rows=[], receipts=[], left=None,
    )
    assert "transcript" not in r_done["_load_state"] and r_done["_load_state"]["status"] == "running"


def test_ct31_standalone_client_caller_seams_completeness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct31").install(monkeypatch)
    try:
        client, shim, _ = transport.provision_slot("owned-seams-3")

        # 1. _transcript_gap_notices unpacks both (gap, trimmed)
        client.cursor = 2
        client._abandoned_story_floor = 6
        notices = client._transcript_gap_notices({"transcript_floor": 9})
        assert len(notices) == 2 and "before the load" in notices[0]["text"] and "transcript gap" in notices[1]["text"]

        # 2. _observe_instance unpacks _reset_gap_cursor, _reset_read_held_min, cursor, _abandoned_story_floor
        client.instance_id = "inst-1"
        client._instance_reset_generation = 1
        client.cursor = 8
        client._abandoned_story_floor = None
        client._prefetched_events = [{"_seq": 3, "type": "screen_content"}, {"_seq": 4, "type": "dialogue"}]
        client._observe_instance({
            "instance_id": "inst-1",
            "reset_generation": 2,
            "restoration": {"instance_id": "inst-1", "reset_generation": 2, "boundary_seq": 7},
        })
        assert (
            client._reset_gap_cursor == 8
            and client._reset_read_held_min == 3
            and client.cursor == 6
            and client._abandoned_story_floor == 7
        )

        # 3. input_text unpacks selected_id and preflight_refusal
        client.reset_binding()
        ref_no_prompt = client.input_text("Hello", timeout=1.0)
        assert ref_no_prompt["reason"] == "input_not_requested"
        shim.push_request({"id": "inp-sel", "type": "input_request", "prompt": "Name?"})
        sent_sel = client.input_text("Hello", request_id="inp-sel", wait=False, timeout=1.0)
        assert sent_sel["request_id"] == "inp-sel" and sent_sel["input_pending"] is True
        assert client.input_text("Hello", request_id="inp-other", wait=False, timeout=0.5)["reason"] == "input_in_progress"

        # 4. command() assigns updated _command_receipt_watches
        client._pending_input = None
        unconf_save = client.command("save", slot="owned-s1", _deadline=transport.clock.monotonic() + 0.25)
        s_nonce = unconf_save["command_nonce"]
        assert client._command_receipt_watches.get(s_nonce) == "save"

        # 5. discard_rendered_action_transaction unpacks (remaining_prefetch, delivered_keys) and filters receipt.events
        client._hold_events([
            {"action_id": 9, "_seq": 30, "type": "screen_text", "text": "drop"},
            {"action_id": 9, "_seq": 31, "type": "dialogue", "text": "keep-prefetch"},
        ])
        monkeypatch.setattr(
            client,
            "_wait_action_transaction",
            lambda *a, **kw: cd.WaitResult(
                events=[
                    {"type": "screen_text", "text": "panel"},
                    {"type": "narration", "text": "keep-receipt"},
                ],
                transaction={"action_nonce": "n-disc", "transaction_state": "settled"},
            ),
        )
        disc = client.discard_rendered_action_transaction("n-disc", action_id=9)
        assert (9, 30) in client._delivered_action_events
        assert [e.get("text") for e in client._prefetched_events] == ["keep-prefetch"]
        assert disc.events == [{"type": "narration", "text": "keep-receipt"}]
    finally:
        transport.close()


def test_ct32_masked_input_blocked_link_retains_unconfirmed_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    obs_link_uncertain = cd.build_masked_input_observation({
        "request_id": "mask-link-1",
        "status": "cancelled",
        "outcome_unconfirmed": True,
        "external_link_returned": True,
    })
    assert (
        "An external link was blocked during the previous masked input. "
        "Its result is unconfirmed, so do not resend it unless the game asks again."
        in obs_link_uncertain["message"]
    )
    assert obs_link_uncertain["previous_input_outcome_unconfirmed"] is True
    assert obs_link_uncertain["external_link_returned"] is True
    assert obs_link_uncertain["urls"] == ["[masked]"]

    obs_link_confirmed_cancel = cd.build_masked_input_observation({
        "request_id": "mask-link-2",
        "status": "cancelled",
        "outcome_unconfirmed": False,
        "external_link_returned": True,
    })
    assert "An external link was blocked during the previous masked input." in obs_link_confirmed_cancel["message"]
    assert "Its result is unconfirmed" not in obs_link_confirmed_cancel["message"]

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct32").install(monkeypatch)
    try:
        client, shim, _ = transport.provision_slot("owned-masked-link")
        shim.push_request({"id": "inp-mask", "type": "input_request", "prompt": "Code?", "masked": True})
        sent = client.input_text("secret123", expected_request_id="inp-mask", wait=False, timeout=1.0)
        assert sent["input_pending"] is True
        act_in = shim.poll_action("inp-mask")
        assert act_in is not None
        shim.push_event({
            "type": "input_resolved",
            "request_id": "inp-mask",
            "input_nonce": act_in["input_nonce"],
            "success": False,
            "masked": True,
            "external_link_returned": True,
            "opened": False,
            "urls": ["https://example.invalid/auth"],
            "outcome_unconfirmed": True,
        })
        resumed = BridgeClient(
            client.bridge_url,
            slot_prefix=client.slot_prefix,
            credential=client.credential,
        )
        resumed._pending_input = cd.input_continuation_metadata(client._pending_input)
        observed = resumed.input_text("ignored", timeout=1.0)
        assert observed["reason"] == "input_continuation_observed"
        assert observed["previous_input_outcome_unconfirmed"] is True
        assert (
            "An external link was blocked during the previous masked input. "
            "Its result is unconfirmed, so do not resend it unless the game asks again."
            in observed["message"]
        )
    finally:
        transport.close()


def test_ct33_retained_stringio_diagnosticlog_log_diagnosticline() -> None:
    import io
    from vnflight.diagnostics import DiagnosticLine, DiagnosticLog

    diag_buf = io.StringIO()
    dlog = DiagnosticLog(capacity=16, start=False)
    dlog.log(DiagnosticLine("probe-line", stream=diag_buf))
    dlog.closed.set()
    dlog._run()
    assert "probe-line" in diag_buf.getvalue()


def test_ct33_wrong_family_nonce_wait_and_superseded_action_guidance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.handlers import HandlerContext, _note_superseded_action, handle_tool

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct33").install(monkeypatch)
    try:
        for idx, phase in enumerate(("queued", "dispatched", "completed", "receipt_only")):
            original, shim, gs = transport.provision_slot(f"owned-family-{idx}")
            assert gs is not None
            pending = original.command(
                "advance",
                _deadline=transport.clock.monotonic() + 0.1,
            )
            nonce = pending["command_nonce"]
            assert gs.command_name_for_nonce("unknown-nonce") is None
            assert gs.command_name_for_nonce(nonce) == "advance"
            if phase != "queued":
                polled = shim.poll_command()
                assert polled is not None and polled["nonce"] == nonce
            if phase in ("completed", "receipt_only"):
                assert shim.push_event({
                    "type": "command_result",
                    "command": "advance",
                    "nonce": nonce,
                    "success": True,
                })[0] == 200
            if phase == "receipt_only":
                with gs._lock:
                    gs._recent_command_nonces.pop(nonce, None)

            observer = BridgeClient(original.bridge_url, credential=original.credential)
            monkeypatch.setattr(
                observer,
                "_post_continuation",
                lambda *_a, **_kw: pytest.fail("Wrong-family wait submitted work"),
            )
            before = list(gs.pending_commands)
            res = observer.wait(timeout=0, action_nonce=nonce)
            assert res.transaction["reason"] == "nonce_family_mismatch"
            assert res.transaction["command"] == "advance"
            assert res.transaction["pending"] is False
            assert "command_nonce" in res.transaction["error"]
            assert list(gs.pending_commands) == before and not gs._act_transactions
            c404, rep404 = observer._get("/transaction", params={"action_nonce": "never-seen"})
            assert c404 == 404 and rep404["error_reason"] == "unknown_action_nonce"

        cl_g, shim_g, gs_g = transport.provision_slot("owned-family-guidance")
        assert gs_g is not None
        shim_g.push_request({"type": "choice_request", "id": "m-act", "choices": ["One"]})
        st_g = cl_g.state()
        assert cl_g._post("/command", {
            "name": "act",
            "nonce": "act-nonce-1",
            "instance_id": st_g["instance_id"],
            "reset_generation": st_g["reset_generation"],
            "args": {"index": 1, "decision": st_g["decision"]},
        })[0] == 200
        assert gs_g.command_name_for_nonce("act-nonce-1") is None

        pend_g = cl_g.command("advance", _deadline=transport.clock.monotonic() + 0.1)
        out_g = handle_tool(
            HandlerContext(cl_g),
            "wait",
            {"timeout": 0, "action_nonce": pend_g["command_nonce"]},
        )
        assert "command nonce" in str(out_g) and "command_nonce" in str(out_g)

        pin_env = {
            "instance_id": st_g["instance_id"],
            "reset_generation": st_g["reset_generation"],
            "command_replay_epoch": int(st_g.get("command_replay_epoch", 0)),
        }
        cl_g._uncertain_command_submissions["u-1"] = {"name": "save", "nonce": "u-1", **pin_env, "args": {"slot": "1-a"}}
        mm_c, mm_r = cl_g._post_continuation("/command", {"name": "save", "nonce": "u-1", **pin_env, "args": {"slot": "1-b"}})
        assert mm_c == 409 and mm_r["reason"] == "command_retry_payload_mismatch" and mm_r["retry_safe"] is False

        cl_g._act_superseded = {"sup-1": "sup-2"}
        sup_res: dict[str, Any] = {"action_nonce": "sup-1"}
        _note_superseded_action(HandlerContext(cl_g), {"action_nonce": "sup-1"}, sup_res)
        assert sup_res.get("superseded_by") == "sup-2" and "sup-2" in sup_res.get("warning", "")
        untouched: dict[str, Any] = {"action_nonce": "other"}
        _note_superseded_action(HandlerContext(cl_g), {"action_nonce": "other"}, untouched)
        assert untouched == {"action_nonce": "other"}
    finally:
        transport.close()


def test_ct34_late_builtin_table() -> None:
    from shim_spec_helpers import _builtin_table
    from vnflight.shim_schema import SHIM_READ_COMMANDS

    assert SHIM_READ_COMMANDS == {
        name for name, kind in _builtin_table().items() if kind == "read"
    }


def test_ct34_late_command_receipt_watch_after_rollback_and_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.shim_schema import SHIM_READ_COMMANDS
    def _render_notes(cl: BridgeClient) -> tuple[Any, Any]:
        rendered = format_wait_text(build_wait_data(cl.wait(timeout=0).events), "text")
        return rendered.get("command_results"), rendered.get("command_result_note")

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct34").install(monkeypatch)
    try:
        client, _shim, gs = transport.provision_slot("owned-watch-1")
        assert gs is not None
        unconf = client.command("save", slot="owned-checkpoint", _deadline=transport.clock.monotonic() + 0.1)
        nonce = unconf["command_nonce"]
        polled = gs.consume_command()
        assert polled is not None and polled["nonce"] == nonce
        gs.push_event({"type": "game_resumed", "reason": "rollback"})
        _, note1 = _render_notes(client)
        assert note1 and "outcome unconfirmed" in note1
        gs.push_event({
            "type": "command_result",
            "command": "save",
            "nonce": nonce,
            "success": True,
            "slot": "owned-checkpoint",
        })
        _, note2 = _render_notes(client)
        assert note2 and "succeeded" in note2 and "unconfirmed" not in note2
        assert _render_notes(client) == (None, None)
        assert nonce not in client._command_receipt_watches

        client2, shim2, gs2 = transport.provision_slot("owned-watch-2")
        assert gs2 is not None

        def _auto_unconfirmed(method: str, path_q: str, status: int, _out: bytes) -> None:
            if method == "POST" and path_q.endswith("/command") and status == 200:
                cmd = shim2.poll_command()
                if cmd and cmd.get("name") == "save":
                    shim2.push_event({
                        "type": "command_result",
                        "command": "save",
                        "nonce": cmd["nonce"],
                        "success": False,
                        "slot": "owned-checkpoint",
                        "reason": "save_write_unconfirmed",
                        "outcome_unconfirmed": True,
                        "mutation_may_have_applied": True,
                        "command_retired": True,
                        "pending": False,
                        "execution_pending": False,
                        "retry_safe": False,
                        "error": "Native save failed; inspect the recovery files.",
                    })

        transport.after_dispatch_hooks.append(_auto_unconfirmed)
        res_u = client2.command("save", slot="owned-checkpoint", _deadline=transport.clock.monotonic() + 4.0)
        transport.after_dispatch_hooks.pop()
        assert res_u.get("reason") == "save_write_unconfirmed"
        assert _render_notes(client2) == (None, None)
        client2._wait_load_ready("unrelated-load-nonce", 0.3)
        assert not [e for e in client2._prefetched_events if e.get("late_command_result")]
        assert _render_notes(client2) == (None, None)

        for read_name in sorted(SHIM_READ_COMMANDS):
            rc = client2.command(read_name, _deadline=transport.clock.monotonic() + 0.1)
            rn = rc["command_nonce"]
            c_item = gs2.consume_command()
            assert c_item is not None and c_item["nonce"] == rn
            assert rn not in client2._command_receipt_watches
            gs2.push_event({"type": "command_result", "command": read_name, "nonce": rn, "success": True})
            assert _render_notes(client2) == (None, None)
    finally:
        transport.close()


@pytest.mark.parametrize("slot_init", ["1-first", "5", "1-5"])
def test_ct35_load_resume_identity_and_short_name_slot_distinction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slot_init: str,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / f"bridge_ct35_{slot_init}").install(monkeypatch)
    try:
        if slot_init == "1-first":
            for idx, (resume_args, explicit_nonce) in enumerate((
                ({}, False),
                ({}, True),
                ({"slot": "1-first"}, False),
                ({"slot": "1-first"}, True),
            )):
                orig, shim, gs = transport.provision_slot(f"owned-lr-{idx}")
                assert gs is not None
                cmd = {
                    "name": "load",
                    "nonce": "first-load",
                    "instance_id": gs.instance_id,
                    "reset_generation": gs.reset_generation,
                    "args": {"slot": "1-first"},
                }
                assert orig._post("/command", cmd)[0] == 200
                assert shim.poll_command()["nonce"] == "first-load"
                gs.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore", "command_nonce": "first-load"})
                gs.push_event({"type": "command_result", "command": "load", "nonce": "first-load", "success": True, "slot": "1-first", "restore_id": "restore", "presentation_ready": False})
                obs = BridgeClient(orig.bridge_url, credential=orig.credential)
                pend = obs.command("load", _nonce="first-load", _deadline=transport.clock.monotonic() + 0.25, **resume_args)
                assert pend["pending"] and pend["applied"]
                gs.push_event({"type": "load_ready", "restore_id": "restore", "command_nonce": "first-load", "screen_content": {"screens": [], "texts": ["First slot"], "main_menu": False, "buttons": []}, "game_state": {}, "pending_request": None})
                wrong = obs.command("load", slot="1-second", _deadline=transport.clock.monotonic() + 0.5, _nonce="first-load" if explicit_nonce else None)
                assert not wrong.get("success")
                if not explicit_nonce:
                    assert wrong["reason"] == "load_confirmation_pending"
                    deliv = shim.poll_command()
                    assert deliv is not None and deliv["args"] == {"slot": "1-second"} and deliv["nonce"] == wrong["command_nonce"] != "first-load"
                else:
                    assert wrong["reason"] == "load_in_progress" and not gs.pending_commands
                    rec = obs.command("load", slot="1-first", _nonce="first-load", _deadline=transport.clock.monotonic() + 0.5)
                    assert rec["success"] and rec["confirmed"] and rec["slot"] == "1-first" and not gs.pending_commands
        else:
            for already_pending in (False, True):
                orig, shim, gs = transport.provision_slot(f"owned-short-{slot_init}-{already_pending}")
                assert gs is not None
                assert orig._post("/command", {"name": "load", "nonce": "first-load", "instance_id": gs.instance_id, "reset_generation": gs.reset_generation, "args": {"slot": slot_init}})[0] == 200
                assert shim.poll_command()["nonce"] == "first-load"
                gs.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore", "command_nonce": "first-load"})
                gs.push_event({"type": "command_result", "command": "load", "nonce": "first-load", "success": True, "slot": slot_init, "restore_id": "restore", "presentation_ready": False})
                obs = BridgeClient(orig.bridge_url, credential=orig.credential)
                if already_pending:
                    assert obs.command("load", _nonce="first-load", _deadline=transport.clock.monotonic() + 0.1)["pending"]
                other_slot = "1-5" if slot_init == "5" else "5"
                wrong = obs.command("load", slot=other_slot, _nonce="first-load", _deadline=transport.clock.monotonic() + 0.1)
                assert wrong.get("success") is False and wrong["reason"] == ("load_in_progress" if already_pending else "load_retry_payload_mismatch")
                gs.push_event({"type": "load_ready", "restore_id": "restore", "command_nonce": "first-load", "screen_content": {"screens": [], "texts": ["Restored"], "main_menu": False, "buttons": []}, "game_state": {}, "pending_request": None})
                rec = obs.command("load", _nonce="first-load", _deadline=transport.clock.monotonic() + 0.5)
                assert rec["success"] and rec["confirmed"] and rec["slot"] == slot_init
    finally:
        transport.close()


@pytest.mark.parametrize("lost_ack", [False, True])
@pytest.mark.parametrize("boundary", ["before_admission", "after_admission"])
@pytest.mark.parametrize("poll_before_resume", [False, True])
def test_ct36_load_ack_loss_admission_boundary_and_supersession(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lost_ack: bool,
    boundary: str,
    poll_before_resume: bool,
) -> None:
    import copy
    from vnflight.handlers import HandlerContext, handle_tool

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct36").install(monkeypatch)
    try:
        peer, shim, _ = transport.provision_slot("owned-load-ack")
        client = BridgeClient(peer.bridge_url, credential=peer.credential)
        ctx = HandlerContext(client)
        orig_post = client._post
        submissions: list[dict[str, Any]] = []
        accepted: list[dict[str, Any]] = []

        def _intercept(path: str, body: dict[str, Any], **kwargs: Any) -> tuple[int, Any]:
            if path != "/command":
                return orig_post(path, body, **kwargs)
            first = not submissions
            submissions.append(copy.deepcopy(body))
            if first and boundary == "before_admission":
                assert shim.push_event({"type": "game_started"})[0] == 200
            code, reply = orig_post(path, body, **kwargs)
            if first:
                assert code == 200
                accepted.append(copy.deepcopy(reply))
                if boundary == "after_admission":
                    assert shim.push_event({"type": "game_started"})[0] == 200
                if lost_ack:
                    return 0, {"error": "Owned transport discarded the acceptance reply"}
            return code, reply

        monkeypatch.setattr(client, "_post", _intercept)
        initial = handle_tool(ctx, "load", {"slot": "1-owned", "_transport_deadline": transport.clock.monotonic() + 1.0})
        nonce = submissions[0]["nonce"]
        if lost_ack:
            assert initial["reason"] == "transport_timeout_after_submission" and initial["action_outcome"] == "unconfirmed"
        if poll_before_resume:
            client.poll(one_shot=True)
        res = handle_tool(ctx, "load", {"command_nonce": nonce, "_transport_deadline": transport.clock.monotonic() + 1.0})
        if boundary == "after_admission":
            assert res["reason"] == "load_superseded_before_dispatch"
            assert res["action_outcome"] == "refused" and res["retry_safe"] is True
            assert client._pending_load is None and shim.poll_command() is None
        else:
            assert res["pending"] and res["reason"] == "load_confirmation_pending" and res["action_outcome"] == "unconfirmed"
            assert client._pending_load["start_seq"] == accepted[0]["start_seq"]
            assert all(c == submissions[0] for c in submissions) and len(submissions) == (2 if lost_ack else 1)
            delivered = shim.poll_command()
            assert delivered == submissions[0] and shim.poll_command() is None
            assert shim.push_event({"type": "command_result", "command": "load", "nonce": nonce, "success": True, "slot": "1-owned", "restore_id": "r-ack", "presentation_ready": False})[0] == 200
            assert shim.push_event({"type": "game_resumed", "reason": "load", "restore_id": "r-ack", "command_nonce": nonce})[0] == 200
            assert shim.push_event({"type": "load_ready", "restore_id": "r-ack", "command_nonce": nonce, "screen_content": {"screens": ["say"], "texts": ["Loaded"], "buttons": []}, "game_state": {}, "pending_request": None})[0] == 200
            done = handle_tool(ctx, "load", {"command_nonce": nonce, "_transport_deadline": transport.clock.monotonic() + 1.0})
            assert done["success"] and done["presentation_ready"] and done["action_outcome"] == "applied"
            assert client._pending_load is None and shim.poll_command() is None
    finally:
        transport.close()


def _publish_ct37_restore(shim: Any, nonce: str, slot: str, *, receipt_first: bool = False) -> None:
    ev_begin = {"type": "game_resumed", "reason": "load", "restore_id": "restore", "command_nonce": nonce}
    ev_app = {"type": "command_result", "command": "load", "nonce": nonce, "success": True, "slot": slot, "restore_id": "restore", "presentation_ready": False}
    for ev in ([ev_app, ev_begin] if receipt_first else [ev_begin, ev_app]):
        assert shim.push_event(ev)[0] == 200
    assert shim.push_event({"type": "load_ready", "restore_id": "restore", "command_nonce": nonce, "screen_content": {"screens": [], "texts": ["Camp"], "main_menu": False, "buttons": []}, "game_state": {}, "pending_request": None})[0] == 200


def test_ct37a_load_retry_lost_submission_and_shared_permission_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.handlers import HandlerContext, handle_tool

    literal_args = {"slot": "named-camp"}
    physical_slot = "1-vnfabc123" + ("0" * 26) + "_named_camp"
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct37a").install(monkeypatch)

    def _run_load(cl: BridgeClient, budget: float = 0.4, **params: Any) -> dict[str, Any]:
        return handle_tool(HandlerContext(cl), "load", dict(params, _transport_deadline=transport.clock.monotonic() + budget))

    try:
        cl0, _, _ = transport.provision_slot("owned-load-argcheck")
        transport.after_dispatch_hooks.append(lambda m, p, _s, _b: transport.clock.advance(0.05) if m == "GET" and "/state" in p else None)
        assert cl0._wait_load_ready("unknown-obs", 0.02)["pending"] is True
        cl0._pending_load = None
        transport.after_dispatch_hooks.pop()
        assert _run_load(cl0, slot="1-a", other="not-bool")["reason"] == "invalid_load_arguments"
        dead_cl = BridgeClient(transport.base_url)
        monkeypatch.setattr(dead_cl, "_get", lambda *_a, **_kw: (503, {}))
        assert dead_cl.prepare_reset() is False and dead_cl.reset_bridge() is False
        monkeypatch.setattr(dead_cl, "_get", lambda *_a, **_kw: (200, {"instance_id": ""}))
        assert dead_cl.prepare_reset() is False

        for explicit in (False, True):
            cl1, shim1, gs1 = transport.provision_slot(f"owned-lost-named-{explicit}")
            assert gs1 is not None
            obs1 = BridgeClient(cl1.bridge_url, credential=cl1.credential)
            real_post1 = obs1._post
            subs1: list[dict[str, Any]] = []

            def _drop_first(path: str, body: dict[str, Any], **kw: Any) -> tuple[int, Any]:
                subs1.append(body)
                if len(subs1) == 1:
                    return 0, {"error": "Lost before admission"}
                resp = real_post1(path, body, **kw)
                deliv = shim1.poll_command()
                _publish_ct37_restore(shim1, deliv["nonce"], physical_slot if deliv["args"].get("name_derived") else "named-camp")
                return resp

            monkeypatch.setattr(obs1, "_post", _drop_first)
            f1 = _run_load(obs1, name="camp")
            assert f1["acceptance_unknown"] and not gs1.pending_commands
            chg = _run_load(obs1, **literal_args, **({"command_nonce": f1["command_nonce"]} if explicit else {}))
            assert len(subs1) == 1 and chg["reason"] == "load_in_progress"
            rec1 = _run_load(obs1, name="camp", command_nonce=f1["command_nonce"], budget=2.0)
            assert rec1["confirmed"] and rec1["slot"] == physical_slot and subs1 == [subs1[0]] * 2

        cl2, shim2, gs2 = transport.provision_slot("owned-withdraw-other")
        assert gs2 is not None
        obs2 = BridgeClient(cl2.bridge_url, credential=cl2.credential)
        posts2: list[dict[str, Any]] = []
        real_post2 = obs2._post
        monkeypatch.setattr(obs2, "_post", lambda p, b, **kw: (posts2.append(b), (0, {"error": "Lost"}) if len(posts2) <= 2 else real_post2(p, b, **kw))[1])
        f2 = _run_load(obs2, name="camp", other=True)
        n2 = f2["command_nonce"]
        assert _run_load(obs2, command_nonce=n2, other=False)["reason"] == "load_in_progress" and len(posts2) == 1
        still_lost = _run_load(obs2, command_nonce=n2)
        assert still_lost["pending"] is True and len(posts2) == 2 and posts2[1]["args"]["other"] is True
        assert _run_load(obs2, command_nonce=n2)["pending"] is True and len(posts2) == 3
        assert shim2.poll_command() is not None
        _publish_ct37_restore(shim2, n2, physical_slot)
        assert _run_load(BridgeClient(cl2.bridge_url, credential=cl2.credential), command_nonce=n2, other=False)["confirmed"]
    finally:
        transport.close()


def test_ct37b_load_stateless_retry_selector_binding_and_reset_supersession(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.handlers import HandlerContext, handle_tool

    named_args = {"slot": "named-camp", "name_derived": True, "display_name": "camp"}
    literal_args = {"slot": "named-camp"}
    physical_slot = "1-vnfabc123" + ("0" * 26) + "_named_camp"
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct37b").install(monkeypatch)

    def _run_load(cl: BridgeClient, budget: float = 0.4, **params: Any) -> dict[str, Any]:
        return handle_tool(HandlerContext(cl), "load", dict(params, _transport_deadline=transport.clock.monotonic() + budget))

    try:
        for named, receipt_first, superseded in ((True, False, False), (False, True, True)):
            cl3, shim3, _ = transport.provision_slot(f"owned-stateless-{named}-{superseded}")
            orig_sel, chg_sel = ({"name": "camp"}, literal_args) if named else (literal_args, {"name": "camp"})
            n3 = _run_load(cl3, other=True, **orig_sel)["command_nonce"]
            d3 = shim3.poll_command()
            res_slot = physical_slot if d3["args"].get("name_derived") else "named-camp"
            _publish_ct37_restore(shim3, n3, res_slot, receipt_first=receipt_first)
            if superseded:
                assert cl3.reset_bridge() is True
            for wrong_sel in (dict(chg_sel, other=True), orig_sel, {"slot": physical_slot, "other": True}):
                assert _run_load(BridgeClient(cl3.bridge_url, credential=cl3.credential), command_nonce=n3, **wrong_sel)["reason"] == "load_retry_payload_mismatch"
            for ok_sel in (dict(orig_sel, other=True), {}):
                ans = _run_load(BridgeClient(cl3.bridge_url, credential=cl3.credential), command_nonce=n3, **ok_sel)
                assert ans["success"] and ans["slot"] == res_slot

        cl4, shim4, _ = transport.provision_slot("owned-selector-bind")
        st4 = cl4.state()
        cmd4 = {"name": "load", "nonce": "camp-q", "args": named_args, "instance_id": st4["instance_id"], "reset_generation": st4["reset_generation"]}
        assert cl4._post("/command", cmd4)[0] == 200
        for route in ("/command", "/command-result"):
            assert cl4._post(route, cmd4)[0] == 200
            for bad_a in (literal_args, dict(named_args, other=True), dict(named_args, display_name="other")):
                c_b, r_b = cl4._post(route, dict(cmd4, args=bad_a))
                assert c_b == (400 if route == "/command" else 409) and r_b["reason"].endswith("retry_payload_mismatch")
        assert shim4.poll_command() == cmd4
    finally:
        transport.close()


def test_ct38a_cli_timeline_continuation_across_load_and_epoch_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argparse import Namespace
    from types import SimpleNamespace
    from vnflight import cli
    from vnflight.lib import ClientState

    cs_null = ClientState(str(tmp_path / "cs_null"))
    cs_null.set_delivered_action_events("k1", {"reset_generation": 1, "ownership": None})
    assert cs_null.get_delivered_action_events("k1") == {"reset_generation": 1, "ownership": []}
    assert cli._client_state_deferred_events(SimpleNamespace(), "k1") == []
    assert cli._client_state_deferred_events(SimpleNamespace(get_deferred_events=lambda _k: None), "k1") == []
    assert cli._cli_format(Namespace(json=True, quiet=False)) == "json"
    assert cli._cli_format(Namespace(json=False, quiet=True)) == "quiet"
    assert cli._cli_format(Namespace(json=False, quiet=False)) == "text"

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct38a").install(monkeypatch)
    try:
        for entry, dispatched in (("existing_client", False), ("new_cli", True)):
            cl, _shim, gs = transport.provision_slot(f"owned-cli-cont-{entry}")
            assert gs is not None
            gs.push_event({"type": "game_state", "interactions": [{"id": "c1", "source": "button", "type": "other", "index": 1, "display_label": "Go", "screen": "hub", "binding_revision": 1}]})
            assert cl.state()["instance_id"] == gs.instance_id
            assert cl.act_transaction("c1", action_nonce="in-flight")["transaction_state"] == "accepted"
            if dispatched:
                assert gs.consume_command()["nonce"] == "in-flight"
            cl.cursor = gs.event_counter
            cl._hold_events([{"type": "narration", "text": "Abandoned", "_seq": cl.cursor}])
            cl.last_request_id, cl.presented_decision = "old-req", {"request_id": "old-req"}
            cdir = str(tmp_path / f"cont_{entry}")
            cli._save_session(cl, Namespace(), ClientState(cdir))
            bnd = gs.push_event({"type": "game_resumed", "reason": "load", "restore_id": "r1"})
            gs.push_event({"type": "load_ready", "restore_id": "r1", "command_nonce": None, "screen_content": {"screens": ["say"], "texts": [], "buttons": []}, "game_state": {}, "pending_request": None})
            gs.push_event({"type": "narration", "text": "After load"})
            if entry == "new_cli":
                monkeypatch.setattr(cli, "_select_cli_session", lambda *_a, _c=cl: BridgeClient(_c.bridge_url, credential=_c.credential))
                cl = cli._make_session(Namespace(), ClientState(cdir))
            else:
                cl.state()
            assert cl._active_action_nonces == ["in-flight"] and cl.cursor == bnd - 1 and cl.last_request_id is None
            assert cl._wait_action_transaction("in-flight", timeout=0.2).transaction["transaction_state"] == "failed"

        for b_kind in ("reset", "new_instance", "mismatched_gen", "mismatched_inst", "null_live_gen"):
            cl_e, _, _ = transport.provision_slot(f"owned-epoch-{b_kind}")
            cl_e.state()
            cl_e._track_action_nonce("old-act")
            cl_e._accepted_act_commands["old-act"] = {"name": "act"}
            cl_e.presented_decision = {"decision": {"instance_id": cl_e.instance_id, "reset_generation": 0, "surface": "s1"}, "controls": [{"number": 1, "label": "Go"}]}
            cl_e.cursor = 9
            edir = str(tmp_path / f"ep_{b_kind}")
            cli._save_session(cl_e, Namespace(), ClientState(edir))
            base_st = dict(cl_e.state(), reset_generation=2)
            if b_kind == "new_instance":
                base_st["instance_id"] = "replacement"
            elif b_kind == "mismatched_gen":
                base_st["timeline_boundary"] = {"instance_id": base_st["instance_id"], "reset_generation": 1, "boundary_seq": 20}
            elif b_kind == "mismatched_inst":
                base_st["timeline_boundary"] = {"instance_id": "other-inst", "reset_generation": 2, "boundary_seq": 20}
            elif b_kind == "null_live_gen":
                base_st["reset_generation"] = None
            fr = BridgeClient(cl_e.bridge_url, credential=cl_e.credential)
            monkeypatch.setattr(fr, "_get", lambda *_a, _s=base_st, **_kw: (200, _s))
            monkeypatch.setattr(cli, "_select_cli_session", lambda *_a, _f=fr: _f)
            rest = cli._make_session(Namespace(), ClientState(edir))
            if b_kind == "null_live_gen":
                assert rest._active_action_nonces == ["old-act"]
            else:
                assert not rest._active_action_nonces and not rest._accepted_act_commands and rest.cursor == 0 and rest.presented_decision is None
    finally:
        transport.close()


def test_ct38b_cli_rollback_parked_story_and_launch_opening_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argparse import Namespace
    from vnflight import cli
    from vnflight.client import preserve_prefetched_events
    from vnflight.handlers import _latest_fresh_timeline_boundary, handle_tool
    from vnflight.lib import ClientState

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct38b").install(monkeypatch)
    try:
        cl_rb, _, gs_rb = transport.provision_slot("owned-rb-parked")
        assert gs_rb is not None
        rdir = str(tmp_path / "rb_cont")
        gs_rb.push_event({"type": "game_started", "game": "owned-rb-parked"})
        monkeypatch.setattr(cli, "_select_cli_session", lambda *_a: BridgeClient(cl_rb.bridge_url, credential=cl_rb.credential))
        s0 = cli._make_session(Namespace(), ClientState(rdir))
        handle_tool(cli._cli_context(s0, Namespace()), "wait", {"timeout": 0.2, "_min_wait": 0})
        cli._save_session(s0, Namespace(), ClientState(rdir))
        gs_rb.push_event({"type": "narration", "text": "Before rollback"})
        gs_rb.push_event({"type": "game_resumed", "reason": "rollback"})
        gs_rb.push_event({"type": "narration", "text": "Landing line"})
        s1 = cli._make_session(Namespace(), ClientState(rdir))
        preserve_prefetched_events(s1, s1.poll(timeout=0))
        cli._save_session(s1, Namespace(), ClientState(rdir))
        s2 = cli._make_session(Namespace(), ClientState(rdir))
        handle_tool(cli._cli_context(s2, Namespace()), "state", {})
        cli._save_session(s2, Namespace(), ClientState(rdir))
        s3 = cli._make_session(Namespace(), ClientState(rdir))
        assert _latest_fresh_timeline_boundary(cli._cli_context(s3), s3._prefetched_events) is None
        txt = handle_tool(cli._cli_context(s3, Namespace()), "wait", {"timeout": 0.2, "_min_wait": 0}).get("text", "")
        assert txt.index("Before rollback") < txt.index("Landing line")

        for slow_mode, slot_returned in ((False, True), (True, True), (True, False)):
            cl_l, _, gs_l = transport.provision_slot(f"owned-launch-{slow_mode}-{slot_returned}")
            assert gs_l is not None
            slot_s = str(cl_l.credential.binding.slot_id)
            ldir = str(tmp_path / f"ln_{slow_mode}_{slot_returned}")
            monkeypatch.setattr(cli, "_select_cli_session", lambda *_a, _c=cl_l: BridgeClient(_c.bridge_url, credential=_c.credential))
            if slow_mode:
                def _slow(*_a: Any, diagnostics: Any = None, **_kw: Any) -> tuple[bool, str, str | None]:
                    if slot_returned:
                        diagnostics["slow_start"] = {"slot_id": slot_s, "timeout": 1, "registered": False}
                    return False, "Not registered yet.", (slot_s if slot_returned else None)
                monkeypatch.setattr(cli, "launch_game", _slow)
            else:
                monkeypatch.setattr(cli, "launch_game", lambda *_a, **_kw: (True, "Launched", slot_s))
            l_args = Namespace(game="owned", bridge=cl_l.bridge_url, games_dir=None, fast_forward=False, auto=False, timeout=None, save_slot=None, quiet=True, json=slow_mode, wait=False, target_slot=None, token=None, defer_default_profile=True)
            assert cli.cmd_launch(l_args, ClientState(ldir)) == (1 if slow_mode else 0)
            if slot_returned:
                gs_l.push_event({"type": "game_started", "game": "owned"})
                gs_l.push_event({"type": "narration", "text": "Opening story"})
                s_open = cli._make_session(Namespace(target_slot=slot_s), ClientState(ldir))
                cli._mark_current_events_seen_for_explicit_wait(s_open, Namespace(target_slot=slot_s))
                assert "Opening story" in [e.get("text") for e in s_open.poll(timeout=0)]
    finally:
        transport.close()


def test_ct39a_malformed_command_nonce_refusal_and_unknown_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.bridge import GameState
    from vnflight.handlers import HandlerContext, handle_tool
    from vnflight.mcp import normalize_tool_arguments

    invalid_nonces: list[Any] = ["", None, 123, 0, True, 1.5, " \t", [], {}]
    for entry in ("submit_command", "submit_command_with_ack"):
        gs_d = GameState()
        try:
            sub = getattr(gs_d, entry)
            for bad in invalid_nonces:
                assert sub({"name": "save", "nonce": bad})[0] is False and not gs_d.pending_commands
            assert sub({"name": "save"})[0] is True and isinstance(gs_d.consume_command()["nonce"], str)
        finally:
            gs_d._durability.close()
            gs_d._close_log()

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct39a").install(monkeypatch)
    try:
        cl_n, shim_n, gs_n = transport.provision_slot("owned-nonce-val")
        assert gs_n is not None
        shim_n.push_request({"type": "choice_request", "id": "menu", "choices": ["Continue"]})
        st_n = cl_n.state()
        for fam in ("act", "save", "load"):
            body = {
                "name": fam,
                "instance_id": st_n["instance_id"],
                "reset_generation": st_n["reset_generation"],
                "args": {"index": 1, "decision": st_n["decision"]} if fam == "act" else {"slot": "1-owned"},
            }
            for bad in invalid_nonces:
                c_bad, r_bad = cl_n._post("/command", dict(body, nonce=bad))
                assert c_bad == 400 and "action_id" not in r_bad and not gs_n.pending_commands
            c_ok, r_ok = cl_n._post("/command", dict(body, nonce="123-" + fam))
            assert c_ok == 200 and shim_n.poll_command()["nonce"] == "123-" + fam
            shim_n.push_event({"type": "command_result", "command": fam, "nonce": "123-" + fam, "success": False, "error": "done"})
            c_rep, r_rep = cl_n._post("/command", dict(body, nonce="123-" + fam))
            assert c_rep == (400 if fam == "act" else 200)
            if fam == "act":
                assert r_rep["action_id"] == r_ok["action_id"]

        for tool_entry in ("named", "generic-load", "generic-command"):
            for bad in invalid_nonces:
                norm = normalize_tool_arguments({"command_nonce": bad})
                params = dict(norm, _transport_deadline=transport.clock.monotonic() + 0.1)
                t_name = "load" if tool_entry == "named" else "command"
                if t_name == "command":
                    params.update(name="load" if tool_entry == "generic-load" else "owned_noop", args={})
                res_bad = handle_tool(HandlerContext(cl_n), t_name, params)
                assert res_bad["reason"] == "invalid_command_nonce" and res_bad["submission_attempted"] is False

        for fld in ("_nonce", "_fresh_nonce"):
            for bad in [v for v in invalid_nonces if v is not None]:
                r_dir = cl_n.command("load", **{fld: bad})
                assert r_dir["reason"] == "invalid_command_nonce" and not r_dir["submission_attempted"]

        unk = handle_tool(HandlerContext(cl_n), "load", {"command_nonce": "unknown-n", "_transport_deadline": transport.clock.monotonic() + 0.2})
        assert unk["action_outcome"] == "unconfirmed" and unk["pending"] is False and not gs_n.pending_commands
        fr_l = handle_tool(HandlerContext(cl_n), "load", {"_transport_deadline": transport.clock.monotonic() + 0.1})
        assert fr_l["pending"] and shim_n.poll_command()["nonce"] == fr_l["command_nonce"]
    finally:
        transport.close()


def test_ct39b_save_retry_payload_isolation_and_signature_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.action_outcome import action_outcome
    from vnflight.handlers import HandlerContext, handle_tool

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct39b").install(monkeypatch)
    try:
        cl_s, shim_s, gs_s = transport.provision_slot("owned-save-retry")
        assert gs_s is not None
        s_args = {"slot": "1-original", "name": "Original", "overwrite": False}
        ctx_s = HandlerContext(cl_s)
        real_post_s = cl_s._post
        with monkeypatch.context() as mp:
            mp.setattr(cl_s, "_post", lambda p, b, **kw: (0, {"error": "Lost ack"}) if (real_post_s(p, b, **kw)[0] == 200 and p == "/command") else (500, {}))
            first_s = handle_tool(ctx_s, "save", s_args)
        s_nonce = first_s["command_nonce"]
        assert first_s["action_outcome"] == "unconfirmed" and shim_s.poll_command()["nonce"] == s_nonce
        shim_s.push_event({"type": "command_result", "command": "save", "nonce": s_nonce, "success": True, "slot": s_args["slot"], "name": s_args["name"], "overwritten": False})
        for s_entry in ("client", "named", "generic"):
            for chg_k in (None, "slot", "name", "overwrite"):
                a_try = dict(s_args)
                if chg_k:
                    a_try[chg_k] = {"slot": "1-diff", "name": "Diff", "overwrite": True}[chg_k]
                res_s = (
                    cl_s.command("save", _nonce=s_nonce, **a_try)
                    if s_entry == "client"
                    else handle_tool(ctx_s, "save", dict(a_try, command_nonce=s_nonce))
                    if s_entry == "named"
                    else handle_tool(ctx_s, "command", {"name": "save", "args": a_try, "command_nonce": s_nonce})
                )
                assert (res_s["success"] is True and action_outcome(res_s) == "applied") if chg_k is None else (res_s["success"] is False and "different command or argument" in res_s["error"])
        assert handle_tool(ctx_s, "save", {"command_nonce": s_nonce})["action_outcome"] == "applied"

        other_cl, _, _ = transport.provision_slot("other-save-slot")
        assert shim_s.transport.dispatch_json("POST", f"/{shim_s.slot_id}/command-result", {"name": "save", "nonce": s_nonce, "args": s_args}, headers=shim_s._headers())[0] == 403
        assert other_cl._request("POST", f"{cl_s.bridge_url}/{shim_s.slot_id}/command-result", data={"name": "save", "nonce": s_nonce, "args": s_args})[0] == 403
        assert cl_s._post("/command-result", {"name": "save", "nonce": "unknown"})[0] == 409
        assert cl_s._post("/command", {"name": "save", "nonce": "wait-s", "args": {"slot": "1-w"}})[0] == 200
        assert cl_s._post("/command-result", {"name": "save", "nonce": "wait-s", "args": {"slot": "1-w"}})[1]["pending"] is True
        assert shim_s.poll_command()["nonce"] == "wait-s"
        shim_s.push_event({"type": "command_result", "command": "save", "nonce": "wait-s", "success": True, "slot": "1-w"})

        monkeypatch.setattr(gs_s, "_MAX_COMMAND_NONCES", 1)
        monkeypatch.setattr(gs_s, "_MAX_COMMAND_RESULT_NONCES", 1)
        for ix in range(2):
            ln = f"later-{ix}"
            assert cl_s._post("/command", {"name": "save", "nonce": ln, "args": {"slot": "1-l"}})[0] == 200
            assert shim_s.poll_command()["nonce"] == ln
            shim_s.push_event({"type": "command_result", "command": "save", "nonce": ln, "success": True, "slot": "1-l"})
        shim_s.push_event({"type": "command_result", "command": "save", "nonce": s_nonce, "success": True, "slot": s_args["slot"], "name": s_args["name"], "overwritten": False})
        assert handle_tool(ctx_s, "save", dict(s_args, command_nonce=s_nonce))["reason"] == "save_retry_identity_unavailable"
        st_s = cl_s.state()
        cl_s._uncertain_command_submissions[s_nonce] = {"name": "save", "nonce": s_nonce, "instance_id": st_s["instance_id"], "reset_generation": st_s["reset_generation"], "args": s_args}
        assert handle_tool(ctx_s, "save", dict(s_args, slot="1-diff", command_nonce=s_nonce))["reason"] == "command_retry_payload_mismatch"
    finally:
        transport.close()


def test_ct40a_act_refusal_retry_distinction_and_restored_input_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import types

    raw_http = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"
    for dl in (None, transport_dl := (client_mod.time.monotonic() + 100.0)):
        _ = transport_dl
        fake_sock = types.SimpleNamespace(makefile=lambda *_a, **_kw: io.BufferedReader(io.BytesIO(raw_http)), settimeout=lambda _t: None)
        resp_obj = client_mod._BridgeHTTPResponse(fake_sock, deadline=dl)
        resp_obj.begin()
        assert resp_obj.read() == b"{}"

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct40a").install(monkeypatch)
    try:
        cl, _shim, gs = transport.provision_slot("owned-act-input")
        assert gs is not None
        gs.push_event({"type": "context", "context": "in_game"})
        gs.push_event({"type": "game_state", "interactions": [{"id": "go", "type": "other", "source": "button", "index": 1, "screen": "hub", "display_label": "Go", "label": "Go"}]})
        gs.push_event({"type": "screen_content", "screens": ["hub"], "buttons": [{"label": "Go", "screen": "hub"}]})
        cl.poll()
        seq_posts = iter([(429, {"error": "busy"}), (0, {"reason": "request_timeout", "request_not_sent": True})])
        with monkeypatch.context() as mp:
            mp.setattr(cl, "_post_continuation", lambda *_a, **_kw: next(seq_posts))
            out_429 = cl.act("Go")
        assert out_429["submission_attempted"] and out_429["not_applied"]
        assert "busy" in out_429["error"] and "retry was not sent" in out_429["error"]
        for status_code in (401, 403, 422):
            with monkeypatch.context() as mp:
                mp.setattr(cl, "_post_continuation", lambda *_a, _sc=status_code, **_kw: (_sc, {"error": "Not accepted."}))
                assert cl.act("Go")["error"] == "Not accepted."

        for late in (True, False):
            cl_in, _, gs_in = transport.provision_slot(f"owned-restored-in-{late}")
            assert gs_in is not None
            gs_in.set_pending_request({"type": "input_request", "id": "pin", "masked": True, "prompt": "PIN?"})
            inflight: list[dict[str, Any]] = []
            with monkeypatch.context() as mp:
                mp.setattr(cl_in, "_post", lambda _p, d, **_kw: (inflight.append(dict(d)), (0, {"reason": "request_timeout"}))[1])
                cl_in.input_text("old", wait=False)
            assert len(inflight) == 1
            retry_in = BridgeClient(cl_in.bridge_url, credential=cl_in.credential)
            retry_in._pending_input = cd.input_continuation_metadata(cl_in._pending_input)
            assert "text" not in retry_in._pending_input["body"]
            real_post_in = retry_in._post
            delivered_texts: list[str] = []

            def _post_in(p: str, d: dict[str, Any], **kw: Any) -> tuple[int, Any]:
                assert d.get("attempt_id") != inflight[0].get("attempt_id")
                if late:
                    assert gs_in.submit_action(inflight[0])[0]
                code, rep = real_post_in(p, d, **kw)
                act = gs_in.consume_action("pin")
                if act:
                    delivered_texts.append(act["text"])
                    gs_in.push_event({"type": "input_resolved", "request_id": "pin", "input_nonce": act["input_nonce"], "success": True, "resolved_by": "external", "masked": True})
                return code, rep

            monkeypatch.setattr(retry_in, "_post", _post_in)
            res_in = retry_in.input_text("new", request_id="pin", timeout=0.6)
            assert delivered_texts == (["old"] if late else ["new"])
            assert res_in["confirmed"] is (not late)

        with monkeypatch.context() as mp:
            mp.setattr(cl, "_post", lambda *_a, **_kw: (409, {"reason": "custom_reject"}))
            gs.set_pending_request({"type": "input_request", "id": "rej-1", "prompt": "P?"})
            rej_in = cl.input_text("val", request_id="rej-1", wait=False)
            assert rej_in["confirmed"] is False and rej_in["reason"] == "custom_reject"
    finally:
        transport.close()


def test_ct40b_command_recovery_archive_outcomes_and_mcp_reservation_privacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import sys
    import types
    from vnflight import mcp
    from vnflight.handlers import HandlerContext, handle_tool

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct40b").install(monkeypatch)
    try:
        for retained in (True, False):
            cl_c, shim_c, gs_c = transport.provision_slot(f"owned-cmd-rec-{retained}")
            assert gs_c is not None
            assert cl_c._post("/command", {"name": "owned_counter", "nonce": "orig-c", "args": {"amount": 1}})[0] == 200
            assert shim_c.poll_command()["nonce"] == "orig-c"
            shim_c.push_event({"type": "command_result", "command": "owned_counter", "nonce": "orig-c", "success": True, "owned_effect_count": 1})
            exp_r = handle_tool(HandlerContext(cl_c), "command", {"name": "owned_counter", "args": {"amount": 1}, "command_nonce": "orig-c", "_transport_deadline": transport.clock.monotonic() - 1.0})
            assert exp_r["action_outcome"] == "unconfirmed" and exp_r["mutation_may_have_applied"] is True
            shim_c.push_event({"type": "process_exiting", "reason": "quit"})
            assert cl_c._get("/state")[1]["reservation_ended"] is True
            if not retained:
                transport.manager._MAX_TRANSACTION_ARCHIVES = 0
                transport.manager._prune_transaction_archives()
            ret_r = handle_tool(HandlerContext(cl_c), "command", {"name": "owned_counter", "command_nonce": "orig-c"})
            assert ret_r["action_outcome"] == ("applied" if retained else "unconfirmed")

        owner_m, _, gs_om = transport.provision_slot("owned-mcp-res")
        other_m, _, gs_ot = transport.provision_slot("other-mcp-res")
        assert gs_om is not None and gs_ot is not None
        gs_om.push_event({"type": "narration", "text": "private owned story"})
        gs_ot.push_event({"type": "narration", "text": "private other story"})
        st_om = owner_m.state()
        captured_mcp: dict[str, Any] = {}

        class _FakeSrv:
            def __init__(self, *_a: Any, **_kw: Any) -> None:
                pass
            def list_tools(self) -> Any:
                return lambda fn: fn
            def call_tool(self) -> Any:
                return lambda fn: captured_mcp.setdefault("call_tool", fn)
            def create_initialization_options(self) -> dict[str, Any]:
                return {}
            async def run(self, *_a: Any) -> None:
                await captured_mcp["call_tool"]("set_format", {"format": "json"})
                captured_mcp["res"] = await captured_mcp["call_tool"]("bridge_connect", {"start": True})

        class _FakeStdio:
            async def __aenter__(self) -> tuple[object, object]:
                return object(), object()
            async def __aexit__(self, *_a: Any) -> bool:
                return False

        monkeypatch.setattr(
            mcp,
            "open_session",
            lambda **_kw: types.SimpleNamespace(
                path=tmp_path / "ag.json",
                binding=owner_m.credential.binding,
                document={"active_reservation": "r1", "reservations": {"r1": {"slot_id": owner_m.credential.binding.slot_id, "game_id": "owned-mcp-res", "status": "claimed"}}},
                credentials=types.SimpleNamespace(launcher=None),
                client=lambda **_c: owner_m,
            ),
        )
        monkeypatch.setattr(mcp.BridgeClient, "state", lambda _self, **_kw: st_om)
        monkeypatch.setitem(sys.modules, "anyio", types.SimpleNamespace(run=lambda fn: asyncio.run(fn()), to_thread=types.SimpleNamespace(run_sync=lambda fn, **_k: asyncio.sleep(0, result=fn()))))
        monkeypatch.setitem(sys.modules, "mcp.server", types.SimpleNamespace(Server=_FakeSrv))
        monkeypatch.setitem(sys.modules, "mcp.server.stdio", types.SimpleNamespace(stdio_server=lambda: _FakeStdio()))
        monkeypatch.setitem(sys.modules, "mcp.types", types.SimpleNamespace(ImageContent=types.SimpleNamespace, TextContent=types.SimpleNamespace, Tool=types.SimpleNamespace, CallToolResult=types.SimpleNamespace))
        mcp.run_server(bridge_url=owner_m.bridge_url, capabilities="all")
        txt_m = captured_mcp["res"].content[0].text
        parsed_m = json.loads(txt_m)
        assert parsed_m["reason"] == "bridge_has_reservations"
        assert parsed_m["reservations"] == [{"slot_id": owner_m.credential.binding.slot_id, "game_id": "owned-mcp-res", "status": st_om["status"]}]
        assert "private owned story" not in txt_m and "other-mcp-res" not in txt_m
    finally:
        transport.close()


def test_ct40c_act_nonce_max_age_override_propagates_to_submitted_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct40c").install(monkeypatch)
    try:
        cl, shim, _ = transport.provision_slot("owned-max-age-override")
        assert shim.push_event({
            "type": "choice_request",
            "id": "m-age",
            "choices": [{"id": "c1", "label": "Proceed"}],
            "interactions": [{"id": "c1", "source": "choice", "type": "choice", "display_label": "Proceed", "index": 1}],
        })[0] == 200
        cl.state()
        monkeypatch.setattr(client_mod, "_AUTO_ACTION_NONCE_MAX_AGE_SECONDS", 42.0)
        t_before = transport.clock.time()
        ack = cl.act_transaction(1)
        assert ack["ok"] is True
        cmd = shim.poll_command()
        assert cmd is not None and cmd["decision_expires_at"] == pytest.approx(t_before + 42.0)

        assert shim.post_reset({})[0] == 200
        cl_g = BridgeClient(cl.bridge_url, credential=cl.credential)
        ref_stale = cl_g.act_transaction("missing", expected_epoch=("wrong-inst", 0))
        assert ref_stale["reason"] == "stale_game_instance" and getattr(cl_g, "_action_delivery_reset_generation", None) is None
        ref_adj = cl_g.act_transaction("missing", operation="adjust", value=10)
        assert ref_adj["reason"] == "adjust_target_unavailable" and cl_g._action_delivery_reset_generation == 1

        cl_s = BridgeClient(cl.bridge_url, credential=cl.credential)
        cl_s._track_action_nonce("ghost-auto-1")
        monkeypatch.setattr(client_mod, "_AUTO_ACTION_NONCE_UNKNOWN_STREAK", 1)
        cl_s._wait_action_transaction("ghost-auto-1", timeout=0.05, unknown_is_pending=True)
        assert cl_s._auto_action_nonce_retired.get("ghost-auto-1") == "unknown_streak"
    finally:
        transport.close()


def test_ct41_unclaimed_reservation_startup_message_and_restarted_instance_attach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.handlers import HandlerContext, handle_tool

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct41").install(monkeypatch)
    try:
        for tool_name, budget in (("state", 30), ("wait", 2)):
            cl_u, _, _ = transport.provision_slot(f"booting-{tool_name}", claim=False)
            reqs: list[Any] = []
            orig_req = cl_u._request
            monkeypatch.setattr(cl_u, "_request", lambda *a, _r=reqs, _o=orig_req, **kw: (_r.append(a), _o(*a, **kw))[1])
            t0 = transport.clock.monotonic()
            res_u = handle_tool(HandlerContext(client=cl_u), tool_name, {"timeout": budget})
            dt = transport.clock.monotonic() - t0
            assert dt < 10.0 and (tool_name == "state" or dt >= budget - 0.75)
            assert res_u.get("ok") is False or res_u.get("error")
            txt_u = res_u.get("text", "")
            assert "Reservation still pending" in txt_u and "not registered" in txt_u and "restart" in txt_u
            assert cl_u._bridge_up and len(reqs) <= (3 if tool_name == "state" else 3 * (budget / 0.5 + 1))

        cl_a, shim_a, gs_a = transport.provision_slot("owned-restarted-attach")
        assert gs_a is not None
        gs_a.instance_id = "before"
        for idx in range(1, 301):
            assert shim_a.push_event({"type": "narration", "text": f"old-{idx}"})[0] == 200
        cl_a.poll(timeout=0)
        assert cl_a.instance_id == "before" and cl_a.cursor == 300
        gs_a.instance_id = "after"
        assert cl_a.attach_to_running_slot() is True
        assert cl_a.instance_id == "after" and cl_a.cursor == 300 and cl_a.poll(timeout=0) == []
    finally:
        transport.close()


def test_ct42_later_receipt_read_failure_preserves_last_observed_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.action_outcome import action_outcome

    clock = SimulatedTransportClock()
    monkeypatch.setattr(client_mod, "time", clock)

    for tx_state in ("accepted", "applied", "settled", "failed", "rejected"):
        for failure in ("timeout", "disconnect", 401, 403, 410, 503):
            cl = BridgeClient("http://127.0.0.1:1")
            observed: dict[str, Any] = {
                "action_nonce": "same",
                "action_id": 1,
                "transaction_state": tx_state,
                "pending": tx_state in ("accepted", "applied"),
            }
            if tx_state in ("failed", "rejected"):
                observed["error"] = "Native refusal"
            calls: list[Any] = []

            def _get(path: str, params: Any = None, timeout: float = 0.0, _c: list[Any] = calls, _f: Any = failure, _obs: dict[str, Any] = observed, _cl: BridgeClient = cl) -> tuple[int, Any]:
                assert path == "/transaction"
                _c.append(params)
                if len(_c) == 1:
                    return 200, {"transaction": dict(_obs)}
                clock.advance(max(0.05, float(timeout)))
                if _f == "timeout":
                    return 0, {"error": "timed out", "reason": "request_timeout"}
                if _f == "disconnect":
                    _cl._bridge_up = False
                    return 0, {"error": "owned disconnect"}
                return int(_f), {"error": "owned HTTP failure"}

            cl._get = _get
            res = cl._wait_action_transaction("same", timeout=1, min_wait=1)
            assert len(calls) >= 2 and res.transaction["transaction_state"] == tx_state
            assert res.transaction["action_nonce"] == "same" and res.transaction.get("error") == observed.get("error")
            diag = res.transaction["receipt_read_error"]
            if failure == "timeout":
                assert diag["reason"] == "request_timeout"
            elif failure == "disconnect":
                assert diag["reason"] == "bridge_unreachable"
            else:
                assert diag["http_status"] == failure
            assert action_outcome({"transaction": res.transaction}) == {
                "accepted": "pending", "applied": "applied", "settled": "applied", "failed": "failed", "rejected": "refused"
            }[tx_state]

    for code, rsn in ((0, "request_timeout"), (0, "disconnect"), (503, "busy")):
        cl_u = BridgeClient("http://127.0.0.1:1")
        cl_u._get = lambda *_a, _cd=code, _rs=rsn, **_kw: (_cd, {"error": "owned failed read", "reason": _rs})
        res_u = cl_u._wait_action_transaction("unknown", timeout=0)
        assert res_u.transaction["transaction_state"] == "acceptance_unknown"
        if rsn == "request_timeout":
            assert res_u.transaction["reason"] == "transaction_read_timeout"
        elif rsn == "disconnect":
            assert res_u.transaction["reason"] == "bridge_unreachable"
        else:
            assert res_u.transaction["http_status"] == code
        assert action_outcome({"transaction": res_u.transaction}) == "unconfirmed"


def test_ct43_profile_recovery_preserves_receipt_rejects_mismatch_and_expired_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.handlers import HandlerContext, handle_tool

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct43").install(monkeypatch)
    try:
        for idx, prof_settings in enumerate((
            {"auto_advance": True, "auto_advance_delay": 0.5},
            {"auto_advance": False, "auto_advance_delay": 0.5},
            {"auto_advance_delay": 0.5},
        )):
            peer, shim, _ = transport.provision_slot(f"owned-prof-rec-{idx}")
            ctx = HandlerContext(peer, config={"profiles": {"owned": dict(prof_settings)}})
            init = handle_tool(ctx, "set_profile", {"profile": "owned", "_transport_deadline": transport.clock.monotonic() + 0.2})
            assert init["action_outcome"] == "unconfirmed" and init["acceptance_unknown"]
            nonce = init["command_nonce"]
            cmd = shim.poll_command()
            assert cmd is not None and cmd["nonce"] == nonce and cmd["name"] == "set" and cmd["args"]["changes"] == prof_settings
            assert shim.poll_command() is None
            applied = [{"key": k, "value": v, "old_value": False if k == "auto_advance" else 1.0} for k, v in prof_settings.items()]
            assert shim.push_event({"type": "command_result", "command": "set", "nonce": nonce, "success": True, "applied": applied})[0] == 200
            recovered = [handle_tool(ctx, "set_profile", {"profile": "owned", "command_nonce": nonce, "_transport_deadline": transport.clock.monotonic() + 0.15}) for _ in range(9)]
            assert peer.state()["pending_command_count"] == 0 and shim.poll_command() is None
            for rec in recovered:
                assert rec["action_outcome"] == "applied" and rec["ok"] and rec["applied"] == applied and rec["nonce"] == nonce and not rec.get("warning")
            assert peer._post("/command", {"name": "progress", "nonce": "owned-after-profile-obs"})[0] == 200
            assert shim.poll_command()["nonce"] == "owned-after-profile-obs"

        peer_m, shim_m, _ = transport.provision_slot("owned-prof-mismatch")
        ctx_m = HandlerContext(peer_m, config={"profiles": {"owned": {"auto_advance": False}}})
        res_m = handle_tool(ctx_m, "set_profile", {"profile": "owned", "_transport_deadline": transport.clock.monotonic() + 0.15})
        orig_m = shim_m.poll_command()
        ctx_m.config["profiles"]["owned"]["auto_advance"] = True
        ref_m = handle_tool(ctx_m, "set_profile", {"profile": "owned", "command_nonce": res_m["command_nonce"], "_transport_deadline": transport.clock.monotonic() + 5.0})
        assert ref_m["ok"] is False and ref_m["action_outcome"] == "failed" and "different command or argument set" in ref_m["error"]
        assert orig_m["args"]["changes"] == {"auto_advance": False} and shim_m.poll_command() is None

        peer_e, shim_e, _ = transport.provision_slot("owned-prof-expired")
        ctx_e = HandlerContext(peer_e, config={"profiles": {"owned": {"auto_advance": False}}})
        res_e = handle_tool(ctx_e, "set_profile", {"profile": "owned", "_transport_deadline": transport.clock.monotonic() + 0.15})
        assert shim_e.poll_command()["nonce"] == res_e["command_nonce"]
        monkeypatch.setattr(peer_e, "command", lambda *_a, **_kw: pytest.fail("Expired observation must not submit or observe"))
        obs_e = handle_tool(ctx_e, "set_profile", {"profile": "owned", "command_nonce": res_e["command_nonce"], "_transport_deadline": transport.clock.monotonic() - 1.0})
        assert obs_e["ok"] is False and obs_e["action_outcome"] == "unconfirmed" and shim_e.poll_command() is None
    finally:
        transport.close()


def test_ct44_missing_identity_and_unresolved_control_pairs_refuse_without_submission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy

    clock = SimulatedTransportClock()
    monkeypatch.setattr(client_mod, "time", clock)

    for missing_field in ("instance_id", "reset_generation"):
        cl_in = BridgeClient("http://127.0.0.1:1")
        st_in: dict[str, Any] = {"instance_id": "game", "reset_generation": 1, "pending_request": {"type": "input_request", "id": "name", "prompt": "Name?"}}
        st_in.pop(missing_field)
        rec_in = {"instance_id": "game", "reset_generation": 1, "current_instance_id": "game", "current_reset_generation": 1, "request_id": "name", "status": "resolved", "success": True, "value": "earlier answer"}
        posts_in: list[Any] = []
        cl_in._get = lambda p, params=None, _s=st_in, _r=rec_in, **_kw: (200, copy.deepcopy(_s if p == "/state" else _r))
        cl_in._post = lambda *_a, _p=posts_in, **_kw: (_p.append(_a), (200, {"ok": True}))[1]
        r_in = cl_in.input_text("new answer", wait=False)
        assert r_in["reason"] == "input_identity_unavailable" and r_in["success"] is False and r_in["confirmed"] is False
        assert posts_in == [] and not cl_in._pending_input

        cl_ld = BridgeClient("http://127.0.0.1:1")
        st_ld: dict[str, Any] = {"instance_id": "owned", "reset_generation": 1, "status": "playing", "transcript": [], "event_counter": 0, "command_replay_epoch": 0}
        st_ld.pop(missing_field)
        posts_ld: list[Any] = []
        cl_ld._get = lambda *_a, _s=st_ld, **_kw: (200, copy.deepcopy(_s))
        cl_ld._post = lambda *_a, _p=posts_ld, **_kw: _p.append(_a)
        r_ld = cl_ld.command("load", slot="owned-checkpoint")
        assert r_ld["reason"] == "command_replay_protocol_mismatch" and r_ld["success"] is False and r_ld["submission_attempted"] is False
        assert posts_ld == [] and not cl_ld._pending_load

    cl_w = BridgeClient("http://127.0.0.1:1")
    reads_w: list[Any] = []
    cl_w._get = lambda *_a, **_kw: reads_w.append(_a)
    r_w = cl_w._wait_command_result("load")
    assert r_w["reason"] == "load_identity_required" and r_w["success"] is False and reads_w == []

    monkeypatch.setattr(BridgeClient, "_drag_history_path", lambda _self: tmp_path / "drag.sqlite3")
    for case_name, exp_rsn in (
        ("missing_adjust", "adjust_target_unavailable"),
        ("missing_drag_source", "drag_source_unavailable"),
        ("same_drag_endpoint", "drag_same_endpoint"),
    ):
        cl_c = BridgeClient("http://127.0.0.1:1")
        gem_ops = ["drag_source", "drop_target"] if case_name == "same_drag_endpoint" else ["drag_source"]
        interactions = [
            {"id": "bar:power", "display_label": "Power", "screen": "hud", "source": "input", "type": "adjust", "control_id": "bar:power", "operations": ["adjust"], "binding_revision": 1},
            {"id": "drag:gem", "display_label": "Gem", "screen": "puzzle", "source": "input", "type": "drag", "control_id": "input:gem", "operations": gem_ops, "binding_revision": 1, "binding_support": "snapshot"},
            {"id": "drag:socket", "display_label": "Socket", "screen": "puzzle", "source": "input", "type": "drag", "control_id": "input:socket", "operations": ["drop_target"], "binding_revision": 1, "binding_support": "snapshot"},
        ]
        st_c = {"instance_id": "game", "reset_generation": 1, "status": "running", "decision": {"surface": "s1"}, "game_state": {"interactions": interactions}}
        posts_c: list[Any] = []
        cl_c._get = lambda *_a, _s=st_c, **_kw: (200, copy.deepcopy(_s))
        cl_c._post = lambda *_a, _p=posts_c, **_kw: _p.append(_a)
        if case_name == "missing_adjust":
            res_c = cl_c.act_transaction("missing", operation="adjust", value=60)
        elif case_name == "missing_drag_source":
            res_c = cl_c.act_transaction("missing", operation="drag", drag_target="drag:socket")
        else:
            res_c = cl_c.act_transaction("drag:gem", operation="drag", drag_target="drag:gem")
        assert res_c["reason"] == exp_rsn and res_c["execution_applied"] is False
        assert not posts_c and not cl_c._active_action_nonces and not cl_c._uncertain_act_commands


def test_ct45_caller_boundary_rebind_act_verdict_and_input_poll_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy

    clock = SimulatedTransportClock()
    monkeypatch.setattr(client_mod, "time", clock)
    monkeypatch.setattr(BridgeClient, "_drag_history_path", lambda _self: tmp_path / "drag_ct45.sqlite3")

    interactions = [
        {"id": "drag:gem", "display_label": "Gem", "screen": "puzzle", "source": "input", "type": "drag", "control_id": "input:gem", "operations": ["drag_source"], "binding_revision": 1, "binding_support": "snapshot"},
        {"id": "drag:socket", "display_label": "Socket", "screen": "puzzle", "source": "input", "type": "drag", "control_id": "input:socket", "operations": ["drop_target"], "binding_revision": 1, "binding_support": "snapshot"},
    ]
    base_state = {
        "instance_id": "inst-1", "reset_generation": 1, "status": "running",
        "decision": {"surface": "s1", "timeline_serial": 1, "interaction_serial": 1},
        "game_state": {"interactions": interactions, "timeline_serial": 1, "interaction_serial": 1},
    }

    # 1. act_transaction caller mutations across refused drag -> uncertain retry -> accepted
    cl_drag = BridgeClient("http://127.0.0.1:1")
    writer_calls: list[int] = []
    cl_drag._continuation_writer = lambda: writer_calls.append(1)  # type: ignore[attr-defined]
    cl_drag._get = lambda *_a, **_kw: (200, copy.deepcopy(base_state))
    post_queue: list[tuple[int, dict[str, Any]]] = [
        (0, {"request_not_sent": True, "reason": "request_timeout"}),
        (503, {"error": "Temporary outage"}),
        (503, {"error": "Temporary outage"}),
        (200, {"ok": True, "action_nonce": "dn-accept", "action_id": 7, "transaction_state": "accepted"}),
    ]
    cl_drag._post_continuation = lambda *_a, **_kw: post_queue.pop(0)  # type: ignore[method-assign]

    ref = cl_drag.act_transaction("drag:gem", operation="drag", drag_target="drag:socket", action_nonce="dn-refused")
    assert ref["transaction_state"] == "rejected" and ref["reason"] == "request_timeout" and "dn-refused" in cl_drag._retained_drag_commands
    assert "dn-refused" not in cl_drag._act_decision_deadlines and "dn-refused" not in cl_drag._active_action_nonces
    assert len(writer_calls) == 1

    unc = cl_drag.act_transaction("drag:gem", operation="drag", drag_target="drag:socket", action_nonce="dn-unc")
    assert unc["transaction_state"] == "acceptance_unknown" and "dn-unc" in cl_drag._uncertain_act_commands
    assert "dn-unc" in cl_drag._active_action_nonces and "dn-unc" not in cl_drag._retained_drag_commands

    acc = cl_drag.act_transaction("drag:gem", operation="drag", drag_target="drag:socket", action_nonce="dn-accept")
    assert acc["transaction_state"] == "accepted" and "dn-accept" in cl_drag._accepted_act_commands
    assert cl_drag._action_ids_by_nonce["dn-accept"] == 7 and "dn-accept" not in cl_drag._uncertain_act_commands

    # 2. _observe_instance caller mutations across restoration vs full instance replacement
    cl_reb = BridgeClient("http://127.0.0.1:1")
    cl_reb.instance_id, cl_reb._instance_reset_generation, cl_reb.cursor = "inst-1", 1, 12
    cl_reb._command_receipt_watches = {"sv-1": "save"}
    cl_reb._active_action_nonces.append("act-keep")
    cl_reb._action_ids_by_nonce["act-keep"] = 3
    cl_reb._prefetched_events = [
        {"type": "narration", "text": "Abandoned unread", "_seq": 9},
        {"type": "left_to_title", "_seq": 11},
    ]
    assert cl_reb._observe_instance({
        "instance_id": "inst-1", "reset_generation": 2,
        "timeline_boundary": {"boundary_seq": 14, "instance_id": "inst-1", "reset_generation": 2},
    }) is True
    assert cl_reb._command_receipt_watches == {"sv-1": "save"}
    assert cl_reb._abandoned_story_floor == 14 and cl_reb._load_parked_unread == [9]
    assert [e["_seq"] for e in cl_reb._prefetched_events] == [11] and cl_reb._active_action_nonces == ["act-keep"]

    assert cl_reb._observe_instance({"instance_id": "inst-2", "reset_generation": 0, "see_visuals": True}) is True
    assert cl_reb.instance_id == "inst-2" and cl_reb._command_receipt_watches == {}
    assert cl_reb._active_action_nonces == [] and cl_reb.see_visuals is True

    # 3. input_text poll caller mutations: unsent retirement vs confirmed delivery bookkeeping
    cl_inp = BridgeClient("http://127.0.0.1:1")
    inp_state = {"instance_id": "inst-1", "reset_generation": 1, "pending_request": {"type": "input_request", "id": "req-i", "prompt": "Code?"}}
    cl_inp._get = lambda p, **_kw: (
        (200, copy.deepcopy(inp_state))
        if p == "/state"
        else (200, {"status": "resolved", "request_id": "req-i", "instance_id": "inst-1", "reset_generation": 1, "attempt_matches": False, "resolved_by": "user"})
    )
    unsent = cl_inp.input_text("alpha", wait=False)
    assert unsent["ok"] is False and cl_inp._pending_input is None and cl_inp._acted_request_id is None


def test_ct46_rejected_slot_token_isolation_proxy_bypass_and_abandoned_load_observer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import email.message
    import io
    import urllib.error
    import urllib.request
    from in_memory_bridge_transport import _InMemoryHTTPResponse
    from host_spec_helpers import begin_bridge_load as begin
    from vnflight.credentials import Credential, CredentialBinding

    # 1. A 403 rejected slot token never retries with another slot's or admin token
    seen_tokens: list[str | None] = []

    def _fake_auth_urlopen(req: urllib.request.Request, timeout: float = 3.0) -> Any:
        tok = req.get_header("X-slot-token")
        seen_tokens.append(tok)
        hdrs = email.message.Message()
        if tok == "other-agent":
            return _InMemoryHTTPResponse(200, b'{"success": true}', hdrs)
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", hdrs, io.BytesIO(b'{"success": false}'))

    with monkeypatch.context() as mp:
        mp.setattr(client_mod, "bridge_urlopen", _fake_auth_urlopen)
        url = "http://127.0.0.1:18385"
        binding = CredentialBinding(url, "test-bridge", "test-game", 1)
        rejected_cl = BridgeClient(url, credential=Credential("slot", binding, "old-agent"))
        code_rej, _ = rejected_cl._request("POST", url + "/1/command", {"name": "act"})
        assert code_rej == 403 and rejected_cl.token == "old-agent" and seen_tokens == ["old-agent"]
        other_cl = BridgeClient(url, credential=Credential("slot", binding, "other-agent"))
        assert other_cl._request("POST", url + "/1/command", {"name": "act"})[0] == 200

    # 2. bridge_urlopen bypasses configured HTTP proxies so X-Slot-Token never leaks to a proxy
    captured_http: list[tuple[str, str | None, str | None]] = []

    def _fake_do_open(_self: Any, _http_class: Any, req: urllib.request.Request, **_kw: Any) -> Any:
        captured_http.append((req.host, getattr(req, "_tunnel_host", None), req.get_header("X-slot-token")))
        out_resp: Any = _InMemoryHTTPResponse(200, b"{}", email.message.Message())
        out_resp.msg = "OK"
        out_resp.info = lambda: out_resp.headers
        return out_resp

    with monkeypatch.context() as mp:
        mp.setattr(urllib.request, "getproxies", lambda: {"http": "http://127.0.0.1:9999"})
        mp.setattr(urllib.request, "proxy_bypass", lambda _host: False)
        mp.setattr(client_mod, "_BRIDGE_OPENER", client_mod._make_bridge_opener())
        mp.setattr(client_mod._BridgeHTTPHandler, "do_open", _fake_do_open)
        req = urllib.request.Request("http://127.0.0.1:18385/state", headers={"X-Slot-Token": "secret"})
        with client_mod.bridge_urlopen(req, timeout=2) as resp:
            assert json.load(resp) == {}
        assert captured_http == [("127.0.0.1:18385", None, "secret")]

    # 3. Late observer skips abandoned unread story after an unfinished load followed by game_started
    transport = InMemoryBridgeTransport(tmp_path / "bridge_ct46").install(monkeypatch)
    try:
        peer, _shim, gs = transport.provision_slot("owned-abandoned-load")
        assert gs is not None
        observer = BridgeClient(peer.bridge_url, credential=peer.credential)
        gs.push_event({"type": "narration", "text": "Old read row"})
        observer.poll()
        gs.push_event({"type": "narration", "text": "Abandoned unread row"})
        begin(gs, nonce=None)
        gs.push_event({"type": "narration", "text": "Restored but left behind"})
        gs.push_event({"type": "game_started"})
        gs.push_event({"type": "narration", "text": "New run"})
        rows = observer.poll()
        assert [r["text"] for r in rows if r.get("type") == "narration" and not r.get("event_gap")] == ["New run"]
    finally:
        transport.close()








def test_ct_uncertain_submission_survives_404s_and_cli_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from types import SimpleNamespace as NS
    from vnflight import cli
    from vnflight.lib import ClientState

    transport = InMemoryBridgeTransport(tmp_path / "ct_late_post").install(monkeypatch)
    try:
        client, _shim_peer, gs = transport.provision_slot("late-post")
        assert gs is not None
        gs.set_pending_request(dict(type="choice_request", id="menu", choices=["A", "B"]))
        posts: list[dict[str, Any]] = []

        def lost(_path: str, body: dict[str, Any], **_kwargs: Any):
            posts.append(copy.deepcopy(body))
            return 0, None

        monkeypatch.setattr(client, "_post", lost)
        submitted = client.act_transaction(1, action_nonce="late", accept_timeout=1)
        assert submitted["transaction_state"] == "acceptance_unknown"
        result = client._wait_action_transaction("late", timeout=0.8, unknown_is_pending=False)
        assert result.transaction["transaction_state"] == "acceptance_unknown"
        assert "late" in client._active_action_nonces
        assert "late" not in client._auto_action_nonce_retired
        assert len(posts) == 3 and all(post == posts[0] for post in posts)
        state = ClientState(tmp_path / "client.json")
        cli._save_session(client, NS(), state)
        fresh = type(client)(client.bridge_url, credential=client.credential)
        monkeypatch.setattr(cli, "_select_cli_session", lambda *_args: fresh)
        restored = cli._make_session(NS(), state)
        assert restored._uncertain_act_commands == {"late": posts[0]}
        assert gs.submit_command_with_ack(posts[0])[0]
        view = restored._wait_action_transaction("late", timeout=0.1)
        assert view.transaction["transaction_state"] == "accepted"
        assert not restored._uncertain_act_commands
    finally:
        transport.close()


_MALFORMED_COMMAND_NONCES = ("", None, 123, 0, True, 1.5, " \t", [], {})


@pytest.mark.parametrize("entry", ["submit_command", "submit_command_with_ack"])
def test_malformed_nonces_do_not_pollute_bridge_nonce_cache_or_queue(entry: str) -> None:
    from vnflight.bridge import GameState

    state = GameState()
    try:
        submit = getattr(state, entry)
        for nonce in _MALFORMED_COMMAND_NONCES:
            result = submit(dict(name="save", nonce=nonce))
            assert result[0] is False and "nonempty string" in result[1]
            assert not state.pending_commands and not state._recent_command_nonces
        assert submit(dict(name="save"))[0] is True
        command = state.consume_command()
        assert isinstance(command["nonce"], str) and command["nonce"]
    finally:
        state._durability.close()
        state._close_log()


@pytest.mark.parametrize("family", ["act", "save", "load"])
def test_http_malformed_nonce_rejection_allows_fresh_string_123_and_replays_failed_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / f"nonce-{family}").install(monkeypatch)
    try:
        client, shim_peer, gs = transport.provision_slot(f"nonce-{family}")
        assert gs is not None
        assert shim_peer.push_request({"type": "choice_request", "id": "menu", "choices": ["Continue"]})[0] == 200
        state = client.state()
        assert state is not None
        body: dict[str, Any] = {
            "name": family,
            "instance_id": state["instance_id"],
            "reset_generation": state["reset_generation"],
            "args": {"index": 1, "decision": state["decision"]} if family == "act" else {"slot": "1-owned"},
        }
        for nonce in _MALFORMED_COMMAND_NONCES:
            code, result = client._post("/command", dict(body, nonce=nonce))
            assert code == 400 and "action_id" not in result, (nonce, code, result)
            assert not gs.pending_commands and not gs._recent_command_nonces
            assert not gs._act_transactions and gs._active_action_nonce is None
            assert shim_peer.poll_command() is None

        valid = dict(body, nonce="123")
        code, admitted = client._post("/command", valid)
        assert code == 200, admitted
        delivered = shim_peer.poll_command()
        assert delivered is not None and delivered["name"] == family and delivered["nonce"] == "123"
        assert shim_peer.push_event(
            {"type": "command_result", "command": family, "nonce": "123", "success": False, "error": "Owned control completion"}
        )[0] == 200
        code, replay = client._post("/command", valid)
        assert code == (400 if family == "act" else 200)
        if family == "act":
            assert replay["action_id"] == admitted["action_id"] and replay["transaction_state"] == "failed"
        assert shim_peer.poll_command() is None
    finally:
        transport.close()


def test_wait_reports_reservation_pending_only_after_own_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    import vnflight.client as client_module
    from vnflight.client import BridgeClient, RESERVATION_PENDING_MESSAGE

    client = BridgeClient("http://127.0.0.1:1")
    client._bridge_up = True
    now = [100.0]
    polls: list[Any] = []

    def sleep(seconds: float) -> None:
        now[0] += seconds

    def poll(*, timeout: float = 0, **kwargs: Any) -> list[dict[str, Any]]:
        polls.append(timeout)
        now[0] += 0.01
        client.last_http_status, client.last_http_error = 409, "reservation_not_claimed"
        return []

    monkeypatch.setattr(
        client_module,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0],
            sleep=sleep,
            strftime=lambda *a: "00:00:00",
            time=lambda: now[0],
        ),
    )
    monkeypatch.setattr(client, "poll", poll)
    monkeypatch.setattr(client, "_get", lambda path, **kwargs: (200, {}))
    result = client.wait(timeout=5)
    assert result.transaction["reason"] == "reservation_pending"
    assert result.transaction["error"] == RESERVATION_PENDING_MESSAGE
    assert now[0] - 100.0 >= 5 - 0.6 and len(polls) > 1
