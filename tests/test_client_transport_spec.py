"""BridgeClient Decision Kernel & In-Memory Transport Specification.

Covers ``src/vnflight/client_decisions.py`` pure zero-callback decision helpers,
``src/vnflight/client.py`` caller seams, and ``BridgeClient`` <-> ``BridgeHandler``
end-to-end transport behavior via ``tests/in_memory_bridge_transport.py``.

Zero OS sockets and zero positive real sleeps are permitted anywhere in this suite.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from in_memory_bridge_transport import InMemoryBridgeTransport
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
