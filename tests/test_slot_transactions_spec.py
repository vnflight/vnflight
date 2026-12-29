"""Contract & Stateful Property Specification: Slot Transactions & Receipts.

Consolidates and expands contracts for ``src/vnflight/slot_transactions.py`` and
in-memory ``GameState`` / ``SlotManager`` transaction, clock, command-nonce, and
queue/load recovery lifecycles with zero HTTP servers and zero ``time.sleep()``:

- TX1: Process-clock isolation, wire deadline translation, command replay
  signatures, delivery derivation, error copying, and invocation sanitization.
- TX2: Transaction retirement, public view projection, post-settle trailing
  attribution window, dispatch exit errors, and provisional gate revocation.
- TX3: Unified live & retired-instance act receipt classification, application,
  envelope protection, and 4-mode live-vs-replaced parity sequences.
- TX4: Unconfirmed click failure semantics and monotonic drag receipt validation
  and application.
- TX5: Settlement grace, first-outcome admission holds, two-tier idle gate
  release, quiet finalization, and tombstone compaction.
- TX6: Per-nonce rewind landing capture state machine and bounded retention.
- TX7: Bridge monotonic vs wall-clock invariance, journal/registration health
  clocks, command nonce family isolation, receipt identity churn, and queue/load
  recovery.
- TX8: ``SlotTransactionStateMachine`` Hypothesis stateful verification across
  interleaved acts, receipts, shim replacements, clock advances, drains, and
  resets.
"""
from __future__ import annotations
from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
from vnflight import navigation_handlers

from collections import OrderedDict
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from vnflight.action_outcome import (
    DELIVERY_NOT_SENT,
    DELIVERY_QUEUED,
    DELIVERY_SENT,
    DELIVERY_UNKNOWN,
    action_outcome,
)
import vnflight.bridge as bridge_module
from vnflight.bridge import GameState, SlotManager
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.jsonl_store import JsonlStore
from vnflight.shim_schema import DRAG_PHASES
from vnflight.slot_transactions import (
    ACT_PROCESS_CLOCK_FIELDS,
    ACT_RESULT_ENVELOPE_KEYS,
    ACTION_OUTCOME_EVENT_TYPES,
    ActReceiptDecision,
    FAILED_RECEIPT_FIELDS,
    MAX_REWIND_LANDINGS,
    REWIND_LANDING_ROWS,
    TOMBSTONE_KEYS,
    abandon_rewind_landing,
    act_receipt_mode,
    act_record_delivery,
    admission_hold_expiry,
    apply_drag_receipt_record,
    bridge_expiry_deadline,
    build_transaction_view,
    capture_rewind_landing,
    check_post_settle_attribution,
    click_render_failure,
    click_render_unconfirmed,
    command_replay_args,
    command_replay_signature,
    compact_transaction_record,
    copy_failed_receipt_fields,
    copy_receipt_error,
    decide_act_receipt,
    dispatch_exit_error,
    drag_receipt_matches,
    fail_click_observation_record,
    fail_drag_observation_record,
    finalize_transaction_if_quiet,
    is_final_act_receipt,
    keep_rewind_landing,
    mark_settled_window,
    receipt_position,
    release_idle_admission_record,
    retire_act_record,
    revoke_released_admission_record,
    sanitize_act_invocation,
    settle_transaction_record,
    shim_heartbeat_alive,
    touch_transaction,
    transaction_holds_admission,
    transaction_pending,
    transaction_settle_grace,
    transaction_without_process_clocks,
)


class VirtualClock:
    """Deterministic independent monotonic and wall-clock double."""

    def __init__(self, elapsed: float = 0.0, epoch: float = 1_700_000_000.0) -> None:
        self.elapsed = float(elapsed)
        self.epoch = float(epoch)

    def monotonic(self) -> float:
        return self.elapsed

    def time(self) -> float:
        return self.epoch

    def advance(self, seconds: float) -> None:
        self.elapsed += seconds
        self.epoch += seconds


def _claim_shim(gs: GameState, instance: str, replaces: str | list[str] | None = None) -> None:
    with gs._lock:
        if gs._shim_transport.claim(instance, replaces):
            gs._shim_timeline_serial = None
            gs._shim_interaction_owner = None


def _deliver_shim_post(gs: GameState, route: str, body: dict[str, Any]) -> tuple[str, str | None]:
    """In-memory equivalent of ``BridgeHandler._sequenced_shim_POST``."""
    payload = dict(body)
    with gs._lock:
        reason = gs._shim_transport.check(route, payload)
    if reason in {"retired_shim_instance", "duplicate_shim_position", "stale_screenshot_position"}:
        if reason == "retired_shim_instance" and route == "/event" and gs._is_final_act_receipt(payload):
            gs.confirm_retired_instance_act(payload)
        return "ignored", reason
    if reason:
        return "rejected", reason
    if route == "/event":
        gs.push_event(payload)
    elif route == "/reset":
        assert gs.reset()
    else:
        raise AssertionError(f"unexpected route {route}")
    with gs._lock:
        gs._shim_transport.commit(route, payload)
    return "ok", None


# ---------------------------------------------------------------------------
# TX1: Process-clock isolation, deadlines, replay signatures & sanitization
# ---------------------------------------------------------------------------


def test_tx1_deadlines_bridge_expiry_deadline_act():
    # 1. bridge_expiry_deadline
    assert bridge_expiry_deadline(None, now_mono=50.0, now_wall=1000.0) is None
    assert bridge_expiry_deadline(1012.5, now_mono=50.0, now_wall=1000.0) == 62.5
    assert bridge_expiry_deadline(1000.0, now_mono=50.0, now_wall=1000.0) == 50.0
    assert bridge_expiry_deadline(990.0, now_mono=50.0, now_wall=1000.0) == 50.0
    assert bridge_expiry_deadline(1015, now_mono=50.0, now_wall=1000.0) == 65.0
    for bad in (True, False, "1020", [], {}, float("nan"), float("inf"), float("-inf"), 10**400, -(10**400)):
        assert bridge_expiry_deadline(bad, now_mono=50.0, now_wall=1000.0) == 50.0

    # 2. act_record_delivery
    assert act_record_delivery({"delivery": "custom_delivery", "transaction_state": "rejected"}) == "custom_delivery"
    assert act_record_delivery({"transaction_state": "rejected", "dispatched": True}) == DELIVERY_NOT_SENT
    assert act_record_delivery({"transaction_state": "applied", "dispatched": False}) == DELIVERY_SENT
    assert act_record_delivery({"transaction_state": "settled", "dispatched": False}) == DELIVERY_SENT
    assert act_record_delivery({"transaction_state": "accepted", "dispatched": True}) == DELIVERY_UNKNOWN
    assert act_record_delivery({"transaction_state": "failed", "dispatched": True}) == DELIVERY_UNKNOWN
    assert act_record_delivery({"transaction_state": "failed", "dispatched": False}) == DELIVERY_NOT_SENT
    assert act_record_delivery({"transaction_state": "accepted", "dispatched": False}) == DELIVERY_QUEUED
    assert act_record_delivery({"transaction_state": "acceptance_unknown"}) == DELIVERY_QUEUED

    # 3. copy_receipt_error & copy_failed_receipt_fields
    rec: dict[str, Any] = {"error_cli": "stale_cli"}
    copy_receipt_error(rec, {"error": "Primary error", "message": "Fallback", "error_cli": "CLI wording"})
    assert rec == {"error": "Primary error", "error_cli": "CLI wording"}

    # error_cli requires both str type AND truthy event["error"] (not message-only)
    copy_receipt_error(rec, {"message": "Message only", "error_cli": "Should drop"})
    assert rec == {"error": "Message only"}

    rec["error_cli"] = "stale_cli"
    copy_receipt_error(rec, {"error": "Has error", "error_cli": 123})
    assert rec == {"error": "Has error"}

    failed_rec: dict[str, Any] = {"untouched": True}
    copy_failed_receipt_fields(
        failed_rec,
        {
            "click_executed": True,
            "retry_safe": False,
            "observation_reason": "click_scope_lost",
            "unlisted_field": "ignored",
            "error": "Click lost",
            "error_cli": "CLI click lost",
        },
    )
    assert failed_rec["click_executed"] is True
    assert failed_rec["retry_safe"] is False
    assert failed_rec["observation_reason"] == "click_scope_lost"
    assert "unlisted_field" not in failed_rec
    assert "target_hovered" not in failed_rec
    assert failed_rec["error"] == "Click lost" and failed_rec["error_cli"] == "CLI click lost"
    assert all(isinstance(k, str) for k in FAILED_RECEIPT_FIELDS)

    # 4. transaction_without_process_clocks
    with_clocks = {k: idx for idx, k in enumerate(ACT_PROCESS_CLOCK_FIELDS)}
    with_clocks.update(action_nonce="n1", accepted_at=100.0, applied_at=101.0)
    stripped = transaction_without_process_clocks(with_clocks)
    assert stripped == {"action_nonce": "n1", "accepted_at": 100.0, "applied_at": 101.0}


def test_tx1_deadlines_command_replay_args_command_replay_signature():
    # 5. command_replay_args & command_replay_signature
    named_args = {"slot": "named-camp", "name_derived": True, "display_name": "camp"}
    assert command_replay_args("save", named_args) == named_args
    assert command_replay_args("load", named_args) == {"slot": "named-camp", "name_derived": True}
    assert command_replay_args("load", {"slot": "   "}) == {"slot": "   "}
    assert command_replay_signature({"name": "back", "nonce": "b-1"}) == '{"name":"back"}'
    assert "café" in command_replay_signature({"name": "say", "nonce": "u-1", "args": {"text": "café"}})
    sig_a = command_replay_signature({"name": "set", "nonce": "n-1", "args": {"b": 2, "a": 1}})
    sig_b = command_replay_signature({"nonce": "n-2", "args": {"a": 1, "b": 2}, "name": "set"})
    assert sig_a == sig_b == '{"args":{"a":1,"b":2},"name":"set"}'
    load_sig_1 = command_replay_signature({"name": "load", "nonce": "l1", "args": {"slot": "1-1", "confirm": True}})
    load_sig_2 = command_replay_signature({"name": "load", "nonce": "l2", "args": {"slot": "1-1"}})
    assert load_sig_1 != command_replay_signature({"name": "load", "nonce": "l3", "args": {"slot": "1-2"}})
    assert isinstance(load_sig_2, str)

    # 6. sanitize_act_invocation
    for invalid in (None, "str", [], {}, {"server_instance_id": "s"}, {"call_id": "c"},
                    {"server_instance_id": "", "call_id": "c"}, {"server_instance_id": "s", "call_id": ""},
                    {"server_instance_id": 1, "call_id": "c"}, {"server_instance_id": "s", "call_id": 2}):
        assert sanitize_act_invocation(invalid) is None


def test_tx1_deadlines_sanitize_act_invocation_attempt():
    long_s = "s" * 200
    long_c = "c" * 200
    long_t = "t" * 600
    san = sanitize_act_invocation({
        "server_instance_id": long_s,
        "call_id": long_c,
        "attempt_kind": "bogus",
        "original_target": long_t,
        "extra": "dropped",
    })
    assert san == {
        "server_instance_id": "s" * 128,
        "call_id": "c" * 128,
        "attempt_kind": "unknown",
        "original_target": "t" * 512,
    }
    for kind in ("initial", "transport_retry", "resync_retry"):
        assert sanitize_act_invocation({"server_instance_id": "s", "call_id": "c", "attempt_kind": kind})["attempt_kind"] == kind
    for scalar in (42, 3.5, True, False, None):
        assert sanitize_act_invocation({"server_instance_id": "s", "call_id": "c", "original_target": scalar})["original_target"] is scalar
    for container in ([1], {"a": 1}):
        assert sanitize_act_invocation({"server_instance_id": "s", "call_id": "c", "original_target": container})["original_target"] is None


# ---------------------------------------------------------------------------
# TX2: Retirement, view projection, post-settle attribution & gate revocation
# ---------------------------------------------------------------------------


def test_tx2_retirement_transaction_pending_touch_transaction():
    # 1. transaction_pending & touch_transaction
    for st_name in ("acceptance_unknown", "accepted", "applied"):
        assert transaction_pending(st_name) is True
    for st_name in ("settled", "failed", "rejected", "other"):
        assert transaction_pending(st_name) is False

    r_touch: dict[str, Any] = {}
    touch_transaction(r_touch)
    assert r_touch["revision"] == 1
    touch_transaction(r_touch)
    assert r_touch["revision"] == 2

    # 2. retire_act_record
    r_not_sent = {"action_nonce": "n1", "transaction_state": "accepted", "dispatched": False, "execution_applied": True, "error_cli": "old"}
    snap1 = retire_act_record(r_not_sent, "failed", reason="expired", error="Expired")
    assert snap1["transaction_state"] == "failed"
    assert snap1["delivery"] == DELIVERY_NOT_SENT
    assert snap1["execution_applied"] is False
    assert snap1["reason"] == "expired"
    assert snap1["error"] == "Expired" and "error_cli" not in snap1
    assert snap1["revision"] == 1 and snap1 is not r_not_sent

    # When delivery != DELIVERY_NOT_SENT and error is None, execution_applied and error_cli stay intact
    r_sent = {"action_nonce": "n2", "transaction_state": "applied", "execution_applied": True, "error_cli": "keep_cli", "revision": 3}
    snap2 = retire_act_record(r_sent, "settled", extra_flag=99)
    assert snap2["delivery"] == DELIVERY_SENT
    assert snap2["execution_applied"] is True
    assert snap2["error_cli"] == "keep_cli"
    assert snap2["extra_flag"] == 99 and snap2["revision"] == 4

    # 3. build_transaction_view
    base_rec = {
        "action_nonce": "v1",
        "transaction_state": "applied",
        "dispatched": True,
        "last_event_at": 10.0,
        "settle_observed_at": 11.0,
        "events": [{"type": "narration"}],
        "drain_index": 1,
        "payload_signature": "sig",
        "revision": 5,
        "gate_released": True,
        "gate_released_by": "abandoned_shim",
        "gate_released_at": 100.0,
        "accepted_at": 90.0,
    }
    view = build_transaction_view(base_rec, deduplicated=True)
    assert view["pending"] is True
    assert view["delivery"] == DELIVERY_SENT
    assert view["ok"] is True and view["success"] is True
    assert view["admission_open"] is True and view["released_by"] == "abandoned_shim"
    assert view["deduplicated"] is True
    assert "last_event_at" not in view and "events" not in view and "gate_released" not in view
    assert "deduplicated" not in build_transaction_view(base_rec, deduplicated=False)

    for bad_state in ("failed", "rejected"):
        v_bad = build_transaction_view({"transaction_state": bad_state})
        assert v_bad["ok"] is False and v_bad["success"] is False and v_bad["pending"] is False


def test_tx2_retirement_build_transaction_view_success():
    v_unconf = build_transaction_view({"transaction_state": "accepted", "dispatched": True, "reason": "shim_result_unconfirmed"})
    assert v_unconf["ok"] is False and v_unconf["success"] is False
    assert v_unconf["outcome_unconfirmed"] is True and v_unconf["recovery_required"] is True
    assert v_unconf["retry_safe"] is False and "Do not submit another act" in v_unconf["error"]
    assert build_transaction_view({"transaction_state": "accepted", "reason": "other"})["ok"] is True
    assert build_transaction_view({"transaction_state": "settled", "reason": "shim_result_unconfirmed"})["ok"] is True

    # 4. mark_settled_window & check_post_settle_attribution
    assert mark_settled_window(None, 5.0, now_mono=10.0) == (None, None, 0)
    assert mark_settled_window("n1", None, now_mono=10.0) == ("n1", 10.0, 0)
    assert mark_settled_window("n1", 8.5, now_mono=10.0) == ("n1", 8.5, 0)
    assert mark_settled_window("n1", 12.0, now_mono=10.0) == ("n1", 10.0, 0)

    assert check_post_settle_attribution(None, 10.0, 0, now_mono=11.0) == (None, None, 10.0, 0)
    assert check_post_settle_attribution("n1", None, 0, now_mono=11.0) == (None, None, None, 0)
    # Exact boundary: post_events == max_events - 1 and elapsed == grace are ACCEPTED
    assert check_post_settle_attribution("n1", 10.0, 24, now_mono=15.0, max_events=25, grace=5.0) == ("n1", "n1", 10.0, 25)
    # Exceeding max_events or grace EXPIRES the window
    assert check_post_settle_attribution("n1", 10.0, 25, now_mono=12.0, max_events=25, grace=5.0) == (None, None, None, 0)
    assert check_post_settle_attribution("n1", 10.0, 0, now_mono=15.001, max_events=25, grace=5.0) == (None, None, None, 0)

    # 5. dispatch_exit_error & revoke_released_admission_record
    assert dispatch_exit_error("gone") == "The game exited before this action could be sent."
    assert dispatch_exit_error("exiting") == "The game is exiting. This action was cancelled before dispatch."
    assert dispatch_exit_error("alive") is None and dispatch_exit_error(None) is None

    r_gate = {"revision": 2}
    assert revoke_released_admission_record(r_gate, now_mono=44.0) is False
    assert r_gate == {"revision": 2}
    r_gate.update(gate_released=True, gate_released_by="abandoned_shim", gate_released_at=90.0)
    assert revoke_released_admission_record(r_gate, now_mono=44.0) is True
    assert r_gate == {"revision": 3, "last_event_at": 44.0}


# ---------------------------------------------------------------------------
# TX3: Unified live & retired-instance act receipts + 4-mode parity
# ---------------------------------------------------------------------------


def test_tx3_act_is_final_act_receipt_receipt_position():
    # 1. is_final_act_receipt & receipt_position
    assert is_final_act_receipt({"type": "command_result", "command": "act", "success": True}) is True
    assert is_final_act_receipt({"type": "command_result", "command": "act", "success": False, "execution_pending": False}) is True
    for non_final in (
        {"type": "narration", "command": "act", "success": True},
        {"type": "command_result", "command": "save", "success": True},
        {"type": "command_result", "command": "act", "success": 1},
        {"type": "command_result", "command": "act", "success": None},
        {"type": "command_result", "command": "act", "success": True, "execution_pending": True},
    ):
        assert is_final_act_receipt(non_final) is False

    assert receipt_position({"_shim_instance": "inst-1", "_source_seq": 7}) == ["inst-1", 7]
    assert receipt_position({"_shim_instance": "inst-1", "_source_seq": True}) is None
    assert receipt_position({"_shim_instance": None, "_source_seq": 7}) is None

    # 2. act_receipt_mode exhaustive branch checks
    ev_ok = {"type": "command_result", "command": "act", "nonce": "a1", "success": True, "_shim_instance": "s1", "_source_seq": 5}
    ev_pending = dict(ev_ok, execution_pending=True)
    ev_fail = dict(ev_ok, success=False)

    assert act_receipt_mode(None, ev_ok, retired_instance=False, current_generation=0) is None
    assert act_receipt_mode({"dispatched": False, "transaction_state": "accepted", "reset_generation": 0}, ev_ok, retired_instance=False, current_generation=0) is None
    assert act_receipt_mode({"dispatched": True, "transaction_state": "accepted", "reset_generation": 0}, dict(ev_ok, type="other"), retired_instance=False, current_generation=0) is None
    assert act_receipt_mode({"dispatched": True, "transaction_state": "accepted", "reset_generation": 0}, dict(ev_ok, command="save"), retired_instance=False, current_generation=0) is None

    # Position dedup: same instance <= prior rejected; > prior or new instance accepted
    rec_pos = {"action_nonce": "a1", "dispatched": True, "transaction_state": "accepted", "reset_generation": 0, "receipt_position": ["s1", 5]}
    assert act_receipt_mode(rec_pos, dict(ev_ok, _source_seq=5), retired_instance=False, current_generation=0) is None
    assert act_receipt_mode(rec_pos, dict(ev_ok, _source_seq=4), retired_instance=False, current_generation=0) is None
    assert act_receipt_mode(rec_pos, dict(ev_ok, _source_seq=6), retired_instance=False, current_generation=0) == "live"
    assert act_receipt_mode(rec_pos, dict(ev_ok, _shim_instance="s2", _source_seq=1), retired_instance=False, current_generation=0) == "live"

    # Live pending vs retired pending
    rec_acc = {"action_nonce": "a1", "dispatched": True, "transaction_state": "accepted", "reset_generation": 0}
    assert act_receipt_mode(rec_acc, ev_pending, retired_instance=False, current_generation=0) == "live"
    assert act_receipt_mode(rec_acc, ev_pending, retired_instance=True, current_generation=0) is None
    assert act_receipt_mode(rec_acc, ev_ok, retired_instance=True, current_generation=0) == "late"
    # Stale generation without retired_instance and state=="accepted" -> None
    assert act_receipt_mode(rec_acc, ev_ok, retired_instance=False, current_generation=1) is None

    # Correction branches on applied & settled
    for st_name in ("applied", "settled"):
        rec_c = {"action_nonce": "a1", "dispatched": True, "transaction_state": st_name, "reset_generation": 0}
        assert act_receipt_mode(rec_c, ev_fail, retired_instance=False, current_generation=0) == "live"
        assert act_receipt_mode(rec_c, ev_fail, retired_instance=True, current_generation=0) == "late"
        assert act_receipt_mode(rec_c, dict(ev_fail, nonce="other"), retired_instance=False, current_generation=0) is None
        assert act_receipt_mode(rec_c, ev_ok, retired_instance=False, current_generation=0) is None

    # Settled non-pending-click ignores late observation_unconfirmed failure, EXCEPT when click_render_pending is True
    rec_settled = {"action_nonce": "a1", "dispatched": True, "transaction_state": "settled", "reset_generation": 0}
    ev_obs_fail = dict(ev_fail, observation_unconfirmed=True)
    assert act_receipt_mode(rec_settled, ev_obs_fail, retired_instance=False, current_generation=0) is None
    assert act_receipt_mode(dict(rec_settled, click_render_pending=True), ev_obs_fail, retired_instance=False, current_generation=0) == "live"
    assert act_receipt_mode(dict(rec_settled, transaction_state="applied"), ev_obs_fail, retired_instance=False, current_generation=0) == "live"

    # Failed + outcome_unconfirmed vs timeline_retired
    rec_unconf = {"action_nonce": "a1", "dispatched": True, "transaction_state": "failed", "reset_generation": 0, "outcome_unconfirmed": True}
    assert act_receipt_mode(rec_unconf, ev_ok, retired_instance=False, current_generation=1) == "late"
    rec_tl = {"action_nonce": "a1", "dispatched": True, "transaction_state": "failed", "reset_generation": 0, "observation_reason": "timeline_retired"}
    assert act_receipt_mode(rec_tl, ev_fail, retired_instance=True, current_generation=1) == "late"
    assert act_receipt_mode(rec_tl, ev_ok, retired_instance=True, current_generation=1) is None


def test_tx3_act_decide_receipt_transaction():
    live_rec: dict[str, Any] = {
        "action_nonce": "a1",
        "action_id": 7,
        "transaction_state": "accepted",
        "dispatched": True,
        "reason": "shim_result_unconfirmed",
        "resolved_as": "choice",
        "initial_request_id": "req-1",
        "events": [{"type": "narration", "text": "Output arrived while pending"}],
    }
    dec_a = decide_act_receipt(
        live_rec,
        {"type": "command_result", "command": "act", "nonce": "a1", "success": True, "execution_pending": True,
         "_shim_instance": "s1", "_source_id": "s1", "_source_seq": 1},
        late=False, active_action_nonce="a1", now_wall=100.0, now_mono=10.0,
    )
    assert isinstance(dec_a, ActReceiptDecision)
    assert "reason" in live_rec  # Input record is never mutated in place.
    assert dec_a.dequeue_act_nonce == "a1"
    assert dec_a.next_active_nonce == "a1"
    assert dec_a.stamped_action_id is None
    assert "reason" not in dec_a.record
    assert dec_a.record["transaction_state"] == "accepted"
    assert "settle_observed" not in dec_a.record
    assert "_applied_source_id" not in dec_a.record

    dec_a2 = decide_act_receipt(
        dec_a.record,
        {"type": "command_result", "command": "act", "nonce": "a1", "success": True, "execution_pending": True,
         "_shim_instance": "s1", "_source_id": "s1", "_source_seq": 1},
        late=False, active_action_nonce="a1", now_wall=101.0, now_mono=11.0,
    )
    assert "settle_observed" not in dec_a2.record

    dec_b = decide_act_receipt(
        dec_a2.record,
        {"type": "command_result", "command": "act", "nonce": "a1", "success": True, "execution_pending": False,
         "navigation_entered": True, "resolved_as": "choice", "story_entry": True,
         "_shim_instance": "s1", "_source_id": "s1", "_source_seq": 2,
         "_source_lane": "story", "timeline_serial": 4, "receipt_position": ["forged", 99]},
        late=False, active_action_nonce="a1", now_wall=102.0, now_mono=12.0,
        shim_instance="s1", shim_timeline_serial=4,
        initial_screen=("scr", "ch", "btn", 11),
    )
    snap_b = dec_b.record
    assert snap_b["transaction_state"] == "applied"
    assert dec_b.next_active_nonce == "a1"
    assert dec_b.retire_story_entry is False
    assert dec_b.observe_pending_settle is False
    assert snap_b["settle_observed"] is True
    assert snap_b["settle_observed_by"] == "execution_completed_after_output"
    assert snap_b["choice_render_floor"] == ("s1", 2, 4)
    assert "click_render_floor" not in snap_b
    assert snap_b["initial_screen_signature"] == "scr"
    assert snap_b["initial_screen_choice_content_signature"] == "ch"
    assert snap_b["initial_button_content_signature"] == "btn"
    assert snap_b["initial_interaction_serial"] == 11
    assert snap_b["receipt_position"] == ["s1", 2]
    assert snap_b["_applied_source_id"] == "s1"
    assert snap_b["_applied_source_seq"] == 2


def test_tx3_act_story_entry_and_observe_settle_flags():
    click_rec: dict[str, Any] = {
        "action_nonce": "c1", "action_id": 8, "transaction_state": "accepted", "dispatched": True,
        "execution_pending": True, "initial_request_id": "req-9",
        "events": [{"type": "observation_progress"}],
        "settle_observed": True, "settle_observed_by": "attributed_state_change", "settle_observed_first_at": 9.0,
    }
    dec_click = decide_act_receipt(
        click_rec,
        {"type": "command_result", "command": "act", "nonce": "c1", "success": True, "execution_pending": False,
         "resolved_as": "button", "_story_entry": True,
         "click_executed": True, "navigation_entered": True, "_shim_instance": "s1", "_source_id": "s1",
         "_source_seq": 3, "_source_lane": "story", "timeline_serial": 4},
        late=False, active_action_nonce="c1", now_wall=103.0, now_mono=13.0,
        shim_instance="s1", shim_timeline_serial=4,
    )
    assert dec_click.retire_story_entry is True
    assert dec_click.record["settle_observed_by"] == "navigation_entered"
    assert dec_click.record["settle_observed_at"] == 13.0
    assert dec_click.record["settle_observed_first_at"] == 9.0
    assert dec_click.record["click_render_floor"] == ("s1", 3, 4)

    no_req_dec = decide_act_receipt(
        {"action_nonce": "nr", "action_id": 8, "transaction_state": "accepted", "dispatched": True},
        {"type": "command_result", "command": "act", "nonce": "nr", "success": True,
         "resolved_as": "button", "story_entry": True},
        late=False, active_action_nonce="nr", now_wall=100.0, now_mono=10.0,
    )
    assert no_req_dec.retire_story_entry is False
    assert no_req_dec.observe_pending_settle is True

    for p_pending, p_active in ((True, "p2"), (False, "other")):
        dec_no_obs = decide_act_receipt(
            {"action_nonce": "p2", "action_id": 9, "transaction_state": "accepted", "dispatched": True},
            {"type": "command_result", "command": "act", "nonce": "p2", "success": True, "execution_pending": p_pending},
            late=False, active_action_nonce=p_active, now_wall=100.0, now_mono=10.0,
        )
        assert dec_no_obs.observe_pending_settle is False


def test_tx3_act_decide_receipt_settle():
    dec_nav = decide_act_receipt(
        {"action_nonce": "nf", "action_id": 9, "transaction_state": "accepted", "dispatched": True},
        {"type": "command_result", "command": "act", "nonce": "nf", "success": True, "navigation_entered": True},
        late=False, active_action_nonce="nf", now_wall=100.0, now_mono=10.0,
    )
    assert dec_nav.record["settle_observed"] is True
    assert dec_nav.record["settle_observed_by"] == "navigation_entered"

    for bad_floor_ev in (
        {"_shim_instance": "other", "_source_id": "s1", "_source_lane": "story", "_source_seq": 3, "timeline_serial": 4},
        {"_shim_instance": "s1", "_source_id": "s1", "_source_lane": "screenshot", "_source_seq": 3, "timeline_serial": 4},
        {"_shim_instance": "s1", "_source_id": "s1", "_source_lane": "story", "_source_seq": True, "timeline_serial": 4},
        {"_shim_instance": "s1", "_source_id": "s1", "_source_lane": "story", "_source_seq": 3, "timeline_serial": 99},
    ):
        bf_rec = {"action_nonce": "bf", "action_id": 9, "transaction_state": "accepted", "dispatched": True, "execution_pending": True}
        dec_bf = decide_act_receipt(
            bf_rec,
            dict(type="command_result", command="act", nonce="bf", success=True, execution_pending=False, click_executed=True, **bad_floor_ev),
            late=False, active_action_nonce="bf", now_wall=100.0, now_mono=10.0,
            shim_instance="s1", shim_timeline_serial=4,
        )
        assert "click_render_floor" not in dec_bf.record


def test_tx3_act_live_failure_and_external_link_decisions():
    for act_in, expected_act in (("f1", None), ("other", "other")):
        f_rec = {"action_nonce": "f1", "action_id": 9, "transaction_state": "accepted", "dispatched": True, "execution_pending": True}
        dec_f = decide_act_receipt(
            f_rec,
            {"type": "command_result", "command": "act", "nonce": "f1", "success": False, "error": "Boom"},
            late=False, active_action_nonce=act_in, now_wall=100.0, now_mono=10.0,
        )
        assert dec_f.record["execution_pending"] is False
        assert dec_f.next_active_nonce == expected_act

    for act_in, expected_act in (("df1", None), ("other", "other")):
        df_rec = {"action_nonce": "df1", "action_id": 9, "transaction_state": "accepted", "dispatched": True, "operation": "drag"}
        dec_df = decide_act_receipt(
            df_rec,
            {"type": "command_result", "command": "act", "nonce": "df1", "success": False, "error": "Drag failed"},
            late=False, active_action_nonce=act_in, now_wall=100.0, now_mono=10.0,
        )
        assert dec_df.next_active_nonce == expected_act

    dec_ext = decide_act_receipt(
        {"action_nonce": "e1", "action_id": 10, "transaction_state": "accepted", "dispatched": True},
        {"type": "command_result", "command": "act", "nonce": "e1", "success": True, "external_link_returned": True, "opened": False},
        late=False, active_action_nonce="e1", now_wall=100.0, now_mono=10.0,
    )
    assert dec_ext.record["transaction_state"] == "settled"
    assert dec_ext.record["settled_by"] == "external_link_returned"
    assert dec_ext.settled_nonce == "e1"
    assert dec_ext.next_active_nonce is None

    dec_ext_keep = decide_act_receipt(
        {"action_nonce": "e1", "action_id": 10, "transaction_state": "accepted", "dispatched": True},
        {"type": "command_result", "command": "act", "nonce": "e1", "success": True, "external_link_returned": True, "opened": False},
        late=False, active_action_nonce="other", now_wall=100.0, now_mono=10.0,
    )
    assert dec_ext_keep.next_active_nonce == "other"
    assert dec_ext_keep.settled_nonce == "e1"
    for ext_ev in ({"external_link_returned": True, "opened": True}, {"external_link_returned": False, "opened": False}):
        dec_ap = decide_act_receipt(
            {"action_nonce": "ea", "action_id": 10, "transaction_state": "accepted", "dispatched": True},
            dict(type="command_result", command="act", nonce="ea", success=True, **ext_ev),
            late=False, active_action_nonce="ea", now_wall=100.0, now_mono=10.0,
        )
        assert dec_ap.record["transaction_state"] == "applied"
        assert dec_ap.settled_nonce is None


def test_tx3_late_act_receipt_decisions():
    late_drag = {"action_nonce": "d1", "action_id": 11, "transaction_state": "accepted", "dispatched": True, "operation": "drag", "execution_pending": True, "compacted": True}
    raw_ev = {"type": "command_result", "command": "act", "nonce": "d1", "success": True}
    dec_drag = decide_act_receipt(
        late_drag,
        raw_ev,
        late=True, active_action_nonce="d1", now_wall=200.0, now_mono=20.0,
    )
    assert "action_id" not in raw_ev  # Input event is never mutated in place.
    assert dec_drag.stamped_action_id == 11
    assert dec_drag.next_active_nonce is None
    assert dec_drag.record["execution_pending"] is False
    assert dec_drag.record["transaction_state"] == "failed"
    assert dec_drag.record["reason"] == "drag_render_unconfirmed"
    assert dec_drag.record["observation_reason"] == "timeline_retired"
    assert dec_drag.record["late_outcome_confirmed"] is False
    assert "events" not in dec_drag.record

    for op_fields in (
        {"operation": "drag"},
        {"resolved_as": "button", "interaction_type": "other", "click_executed": True, "click_render_pending": True},
    ):
        for act_in, expected_act in (("lc", None), ("other", "other")):
            lr = {"action_nonce": "lc", "action_id": 12, "transaction_state": "applied", "dispatched": True, **op_fields}
            dec_l = decide_act_receipt(
                lr,
                {"type": "command_result", "command": "act", "nonce": "lc", "success": True},
                late=True, active_action_nonce=act_in, now_wall=200.0, now_mono=20.0,
            )
            assert dec_l.next_active_nonce == expected_act

    dec_keep_acc = decide_act_receipt(
        {"action_nonce": "la", "action_id": 13, "transaction_state": "accepted", "dispatched": True, "events": []},
        {"type": "command_result", "command": "act", "nonce": "la", "success": False, "error": "Err"},
        late=True, active_action_nonce="other", now_wall=200.0, now_mono=20.0,
    )
    assert dec_keep_acc.next_active_nonce == "other"
    assert dec_keep_acc.record["events"][-1]["action_id"] == 13
    dec_keep_app = decide_act_receipt(
        {"action_nonce": "la", "action_id": 13, "transaction_state": "applied", "dispatched": True},
        {"type": "command_result", "command": "act", "nonce": "la", "success": False, "error": "Err"},
        late=True, active_action_nonce="la", now_wall=200.0, now_mono=20.0,
    )
    assert dec_keep_app.next_active_nonce == "la"


def test_tx3_act_full_case_uncertain_late_outcome_confirmed_boole():
    for succ, out_u, mut_m, exp_uncertain in (
        (False, True, False, True),
        (False, False, True, True),
        (False, False, False, False),
        (True, False, True, False),
    ):
        um_rec = {"action_nonce": "um", "action_id": 14, "transaction_state": "accepted", "dispatched": True}
        dec_um = decide_act_receipt(
            um_rec,
            {"type": "command_result", "command": "act", "nonce": "um", "success": succ,
             "outcome_unconfirmed": out_u, "mutation_may_have_applied": mut_m},
            late=True, active_action_nonce=None, now_wall=200.0, now_mono=20.0,
        )
        assert dec_um.record["outcome_unconfirmed"] is exp_uncertain
        assert dec_um.record["late_outcome_confirmed"] is (not exp_uncertain)
    assert ACT_RESULT_ENVELOPE_KEYS >= ACT_PROCESS_CLOCK_FIELDS
    assert "command_result" not in ACTION_OUTCOME_EVENT_TYPES


_UNCERTAIN_CLICK = dict(
    success=False, execution_applied=True, reason="click_outcome_unconfirmed",
    outcome_unconfirmed=True, mutation_may_have_applied=True, retry_safe=False,
)
_RECEIPT_SEQUENCES = {
    "menu_opened_then_failed": [
        (2, dict(success=True, navigation_entered=True, resolved_as="button", interaction_type="nav")),
        (3, dict(success=False, reason="native_exception", error="Native menu failed on return.")),
    ],
    "uncertain_click_resent": [(2, _UNCERTAIN_CLICK), (2, _UNCERTAIN_CLICK)],
    "failed_after_hover": [
        (2, dict(success=False, reason="click_failed", error="The click did not complete.",
                 mutation_may_have_applied=True, target_hovered=True, retry_safe=False)),
    ],
    "frame_pending_then_lost": [
        (2, dict(success=True, interaction_type="other", resolved_as="button", execution_applied=True,
                 click_executed=True, click_render_pending=True)),
        (3, dict(success=False, execution_applied=True, click_executed=True, observation_unconfirmed=True,
                 retry_safe=False, click_render_pending=False, reason="click_render_unconfirmed",
                 observation_reason="click_scope_lost", error="Click ran; no confirming frame.")),
    ],
    "frame_pending_read_then_lost": [
        (2, dict(success=True, interaction_type="other", resolved_as="button", execution_applied=True,
                 click_executed=True, click_render_pending=True)),
        ("read", None),
        (3, dict(success=False, execution_applied=True, click_executed=True, observation_unconfirmed=True,
                 retry_safe=False, click_render_pending=False, reason="click_render_unconfirmed",
                 observation_reason="click_scope_lost", error="Click ran; no confirming frame.")),
    ],
    "frame_pending_only": [
        (2, dict(success=True, execution_pending=True, interaction_type="other", resolved_as="button")),
        (3, dict(success=True, interaction_type="other", resolved_as="button", execution_applied=True,
                 click_executed=True, click_render_pending=True)),
        ("no_frame", None),
    ],
}
_RECEIPT_COUNT_DIFFERS = {"frame_pending_only", "frame_pending_read_then_lost"}


def _run_parity_sequence(tmp_path: Path, tag: str, sequence: list[Any], mode: str) -> dict[str, Any]:
    mgr = SlotManager(storage_dir=str(tmp_path / tag))
    slot = mgr.assign("owned_parity")
    gs = mgr.get(slot)
    try:
        _claim_shim(gs, "previous")
        assert _deliver_shim_post(gs, "/reset", {"_shim_instance": "previous", "_source_seq": 1, "_source_lane": "story"})[0] == "ok"
        gs.set_pending_request({"type": "choice_request", "id": "m1", "choices": ["Open"]})
        ok, detail, _ = gs.submit_command_with_ack({
            "name": "act", "args": {"index": 1, "decision": gs.get_state()["decision"]},
            "nonce": "open-menu", "reset_generation": gs.reset_generation,
        })
        assert ok, detail
        assert gs.consume_command()["nonce"] == "open-menu"

        def replace() -> None:
            _claim_shim(gs, "replacement", "previous")

        def reset() -> None:
            assert _deliver_shim_post(gs, "/reset", {"_shim_instance": "replacement", "_source_seq": 1, "_source_lane": "story"})[0] == "ok"

        if mode in ("before_reset", "after_reset"):
            replace()
        if mode == "after_reset":
            reset()
        receipts_sent = 0
        for position, fields in sequence:
            if position == "read":
                rec = gs.get_action_transaction("open-menu")
                assert gs.acknowledge_action_events("open-menu", rec["delivery_end"]) == "ok"
                continue
            if position == "no_frame":
                gs._CLICK_RENDER_OBSERVATION_TIMEOUT = 0
                continue
            if mode == "between" and receipts_sent == 1:
                replace()
            receipts_sent += 1
            payload = dict(
                type="command_result", command="act", nonce="open-menu",
                _shim_instance="previous", _source_id="previous", _source_seq=position,
                _source_lane="story", timeline_serial=0, execution_pending=False,
            )
            payload.update(fields)
            _deliver_shim_post(gs, "/event", payload)
        if mode == "between" and receipts_sent == 1:
            replace()
        if mode in ("before_reset", "between"):
            reset()
        record = gs.get_action_transaction("open-menu")
        with gs._lock:
            receipts = sum(
                1 for row in gs._act_transactions["open-menu"].get("events", ())
                if row.get("type") == "command_result"
            )
        return dict(
            verdict=action_outcome(record),
            state=record["transaction_state"],
            error=record.get("error"),
            reason=record.get("reason"),
            click_render_pending=record.get("click_render_pending"),
            receipts=receipts,
        )
    finally:
        gs._durability.close(3)


@pytest.mark.parametrize("name", sorted(_RECEIPT_SEQUENCES))
def test_tx3_live_vs_replaced_instance_parity(tmp_path, name):
    seq = _RECEIPT_SEQUENCES[name]
    live = _run_parity_sequence(tmp_path, f"{name}_live", seq, "live")
    for mode in ("before_reset", "after_reset", "between"):
        replaced = _run_parity_sequence(tmp_path, f"{name}_{mode}", seq, mode)
        expected = dict(live)
        if name in _RECEIPT_COUNT_DIFFERS:
            expected.pop("receipts", None)
            replaced.pop("receipts", None)
        assert replaced == expected


def test_tx3_replaced_confirmed_late_success_survives_freeing(tmp_path):
    # 1. Confirmed late success survives freeing the slot into transaction archive; transcript untouched
    mgr = SlotManager(storage_dir=str(tmp_path / "arch"))
    slot = mgr.assign("owned_arch")
    gs = mgr.get(slot)
    _claim_shim(gs, "previous")
    _deliver_shim_post(gs, "/reset", {"_shim_instance": "previous", "_source_seq": 1, "_source_lane": "story"})
    gs.set_pending_request({"type": "choice_request", "id": "m", "choices": ["Go"]})
    assert gs.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "clicked-once", "reset_generation": gs.reset_generation})[0]
    assert gs.consume_command()["nonce"] == "clicked-once"
    _claim_shim(gs, "replacement", "previous")
    before_len = len(gs.transcript)
    status, reason = _deliver_shim_post(gs, "/event", {
        "type": "command_result", "command": "act", "nonce": "clicked-once",
        "_shim_instance": "previous", "_source_seq": 2, "_source_lane": "story",
        "success": True, "resolved_as": "choice",
        "receipt_position": ["forged", 99], "retired_reason": "forged", "late_outcome_confirmed": False,
    })
    assert (status, reason) == ("ignored", "retired_shim_instance")
    assert len(gs.transcript) == before_len
    rec = gs.get_action_transaction("clicked-once")
    assert rec["receipt_position"] == ["previous", 2] and rec["late_outcome_confirmed"] is True
    assert mgr.free(slot)
    archived = mgr.get_transaction_archive(slot).get_action_transaction("clicked-once")
    assert (archived["transaction_state"], archived.get("success"), archived.get("error")) == ("settled", True, None)

    # 2. Replaced-instance receipts are journalled in order & deduplicated on reload, and tombstones keep hover/mutation flags
    mgr2 = SlotManager(storage_dir=str(tmp_path / "jrn"))
    s2 = mgr2.assign("owned_jrn")
    gs2 = mgr2.get(s2)
    try:
        _claim_shim(gs2, "previous")
        _deliver_shim_post(gs2, "/reset", {"_shim_instance": "previous", "_source_seq": 1, "_source_lane": "story"})
        assert gs2.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "open-menu", "reset_generation": gs2.reset_generation})[0]
        assert gs2.consume_command()["nonce"] == "open-menu"
        _claim_shim(gs2, "replacement", "previous")
        for pos, fields in _RECEIPT_SEQUENCES["frame_pending_then_lost"]:
            _deliver_shim_post(gs2, "/event", dict(
                type="command_result", command="act", nonce="open-menu",
                _shim_instance="previous", _source_id="previous", _source_seq=pos,
                _source_lane="story", execution_pending=False, **fields,
            ))
        gs2._durability.barrier(3)
        rows = [json.loads(line) for line in Path(gs2._transaction_log_path).read_text(encoding="utf-8").splitlines() if line.strip()]
        receipts = [r["event"] for r in rows if r.get("journal_type") == "act_transaction_event" and r["event"].get("type") == "command_result"]
        assert [r["_source_seq"] for r in receipts] == [2, 3]
        story = {"type": "dialogue", "text": "Before.", "action_id": receipts[0]["action_id"], "_seq": 5}
        reloaded = gs2._deduplicate_journal_events([story] + receipts + receipts)
        assert [r.get("_source_seq") for r in reloaded] == [None, 2, 3]
    finally:
        gs2._durability.close(3)


def test_tx3_replaced_unobserved_click_ends_unconfirmed_across(tmp_path):
    # 3. Unobserved click ends unconfirmed across (ran_before_replacement x reset/free)
    for ran_before in (False, True):
        for ending in ("reset", "free"):
            m_end = SlotManager(storage_dir=str(tmp_path / f"end_{ran_before}_{ending}"))
            s_end = m_end.assign("owned_end")
            g_end = m_end.get(s_end)
            _claim_shim(g_end, "previous")
            _deliver_shim_post(g_end, "/reset", {"_shim_instance": "previous", "_source_seq": 1, "_source_lane": "story"})
            assert g_end.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "open-menu", "reset_generation": g_end.reset_generation})[0]
            assert g_end.consume_command()["nonce"] == "open-menu"
            _deliver_shim_post(g_end, "/event", {
                "type": "command_result", "command": "act", "nonce": "open-menu",
                "_shim_instance": "previous", "_source_id": "previous", "_source_seq": 2,
                "_source_lane": "story", "timeline_serial": 0,
                "success": True, "execution_pending": True, "resolved_as": "button", "interaction_type": "other",
            })
            click_ev = {
                "type": "command_result", "command": "act", "nonce": "open-menu",
                "_shim_instance": "previous", "_source_id": "previous", "_source_seq": 3,
                "_source_lane": "story", "timeline_serial": 0,
                "success": True, "execution_pending": False, "resolved_as": "button", "interaction_type": "other",
                "click_executed": True, "execution_applied": True, "click_render_pending": True,
            }
            if ran_before:
                _deliver_shim_post(g_end, "/event", click_ev)
            _claim_shim(g_end, "replacement", "previous")
            if not ran_before:
                _deliver_shim_post(g_end, "/event", click_ev)
            if ending == "reset":
                _deliver_shim_post(g_end, "/reset", {"_shim_instance": "replacement", "_source_seq": 1, "_source_lane": "story"})
                out_rec = g_end.get_action_transaction("open-menu")
                g_end._durability.close(3)
            else:
                assert m_end.free(s_end)
                out_rec = m_end.get_transaction_archive(s_end).get_action_transaction("open-menu")
            assert out_rec["click_executed"] is True
            assert (action_outcome(out_rec), out_rec.get("click_render_pending")) == ("unconfirmed", False)


# ---------------------------------------------------------------------------
# TX4: Unconfirmed clicks & monotonic drag receipt validation/application
# ---------------------------------------------------------------------------


def test_tx4_click_render_unconfirmed_fail():
    valid_click = {
        "click_render_pending": True,
        "click_executed": True,
        "resolved_as": "button",
        "interaction_type": "other",
        "story_entry": False,
        "settle_observed": False,
    }
    assert click_render_unconfirmed(valid_click) is True
    for override in (
        {"click_render_pending": False},
        {"click_render_pending": 1},
        {"click_executed": False},
        {"click_executed": 1},
        {"resolved_as": "choice"},
        {"interaction_type": "choice"},
        {"story_entry": True},
        {"settle_observed": True},
    ):
        assert click_render_unconfirmed(dict(valid_click, **override)) is False

    # 2. click_render_failure & fail_click_observation_record (adjust vs button)
    adj_rec: dict[str, Any] = dict(valid_click, operation="adjust", observed_value=0.5, transaction_state="applied")
    fail_click_observation_record(adj_rec, "render_observation_timeout")
    assert adj_rec["transaction_state"] == "failed" and adj_rec["delivery"] == DELIVERY_SENT
    assert adj_rec["readback_status"] == "unavailable" and adj_rec["readback_reason"] == "render_observation_timeout"
    assert "observed_value" not in adj_rec
    assert adj_rec["observation_unconfirmed"] is True and adj_rec["retry_safe"] is False
    assert adj_rec["click_render_pending"] is False and adj_rec["execution_pending"] is False
    assert adj_rec["execution_applied"] is True

    plain_click: dict[str, Any] = dict(valid_click, observed_value="keep_for_non_adjust")
    fields = click_render_failure(plain_click, "timeline_retired")
    assert plain_click["observed_value"] == "keep_for_non_adjust" and "readback_status" not in plain_click
    assert fields["observation_reason"] == "timeline_retired" and fields["execution_applied"] is True

    # 3. fail_drag_observation_record
    drag_rec_fail: dict[str, Any] = {"final_position": [10, 20], "click_executed": True, "transaction_state": "applied"}
    fail_drag_observation_record(drag_rec_fail, "render_observation_timeout")
    assert "final_position" not in drag_rec_fail and "click_executed" not in drag_rec_fail
    assert drag_rec_fail["transaction_state"] == "failed" and drag_rec_fail["reason"] == "drag_render_unconfirmed"
    assert drag_rec_fail["outcome"] == "observation_unconfirmed" and drag_rec_fail["readback_status"] == "unavailable"
    assert drag_rec_fail["execution_pending"] is False and drag_rec_fail["drag_render_pending"] is False
    assert drag_rec_fail["observation_unconfirmed"] is True and drag_rec_fail["retry_safe"] is False


def test_tx4_drag_receipt_monotonic_identity_checks_and_record_application():
    # 4. drag_receipt_matches: every monotonic & identity check
    first_phase = DRAG_PHASES[0]
    mid_phase = DRAG_PHASES[min(2, len(DRAG_PHASES) - 1)]
    last_phase = DRAG_PHASES[-1]
    cb1 = {"name": "dragging", "status": "returned", "source_control_ids": ["input:src-1"], "return_value": {"type": "none"}}
    cb2 = {"name": "dropped", "status": "returned", "source_control_ids": ["input:src-1"], "target_control_id": "input:dst-1", "return_value": {"type": "bool", "value": True}}
    cb_bad = {"name": "dragged", "status": "returned", "source_control_ids": ["input:src-1"], "return_value": {"type": "none"}}
    base_drag_rec = {
        "source_control_id": "input:src-1",
        "target_control_id": "input:dst-1",
        "drag_phase": mid_phase,
        "input_started": True,
        "press_delivered": True,
        "movement_observed": False,
        "coordinate_space": "draggroup_local",
        "initial_position": [100, 200],
        "callback_observation_status": "complete",
        "callback_observations": [cb1],
    }
    base_drag_ev = {
        "type": "command_result",
        "command": "act",
        "success": True,
        "operation": "drag",
        "resolved_as": "input",
        "interaction_type": "drag",
        "source_control_id": "input:src-1",
        "target_control_id": "input:dst-1",
        "drag_phase": last_phase,
        "input_started": True,
        "press_delivered": True,
        "movement_observed": True,
        "release_delivered": True,
        "execution_applied": True,
        "gesture_completed": True,
        "outcome": "completed",
        "coordinate_space": "draggroup_local",
        "initial_position": [100, 200],
        "final_position": [300, 400],
        "callback_observation_status": "complete",
        "callback_observations": [cb1, cb2],
    }
    assert drag_receipt_matches(base_drag_rec, base_drag_ev) is True
    # Same phase is allowed; regression is rejected
    assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, drag_phase=mid_phase)) is True
    if first_phase != mid_phase:
        assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, drag_phase=first_phase)) is False
    assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, drag_phase="unknown_phase")) is False
    assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, operation="click")) is False
    assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, resolved_as="button")) is False
    assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, interaction_type="other")) is False
    assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, source_control_id="input:other")) is False
    assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, target_control_id="input:other")) is False
    assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, initial_position=[101, 200])) is False
    assert drag_receipt_matches(base_drag_rec, dict(base_drag_ev, callback_observations=[cb_bad, cb2])) is False

    # Schema-valid pending events that specifically isolate each monotonic True -> False guard in drag_receipt_matches
    pending_drag_ev = dict(base_drag_ev, execution_pending=True)
    pending_drag_ev.pop("outcome", None)
    for mono_flag, consistent_false in (
        ("input_started", dict(input_started=False, press_delivered=False, movement_observed=False, release_delivered=False, execution_applied=False, gesture_completed=False)),
        ("press_delivered", dict(press_delivered=False, movement_observed=False, release_delivered=False, gesture_completed=False)),
        ("movement_observed", dict(movement_observed=False)),
        ("release_delivered", dict(release_delivered=False, gesture_completed=False)),
        ("execution_applied", dict(input_started=False, press_delivered=False, movement_observed=False, release_delivered=False, execution_applied=False, gesture_completed=False)),
        ("gesture_completed", dict(gesture_completed=False)),
    ):
        r_flag = dict(base_drag_rec, input_started=False, press_delivered=False, movement_observed=False, release_delivered=False, execution_applied=False, gesture_completed=False)
        r_flag[mono_flag] = True
        assert drag_receipt_matches(r_flag, dict(pending_drag_ev, **consistent_false)) is False

    # 5. apply_drag_receipt_record: pending, applied, and failed (retry_safe True vs False)
    d_rec: dict[str, Any] = {"action_nonce": "d1", "click_executed": True, "settle_observed": True, "settle_observed_at": 5.0, "settle_observed_by": "old", "settle_observed_first_at": 4.0}
    assert apply_drag_receipt_record(d_rec, dict(base_drag_ev, execution_pending=True), now_wall=100.0, now_mono=10.0) is False
    assert d_rec["transaction_state"] == "accepted" and "click_executed" not in d_rec and d_rec["retry_safe"] is False

    ev_applied_no_ep = dict(base_drag_ev, _source_id="s1", _source_seq=9, timeline_serial=2)
    ev_applied_no_ep.pop("execution_pending", None)
    assert apply_drag_receipt_record(d_rec, ev_applied_no_ep, now_wall=105.0, now_mono=15.0) is False
    assert d_rec["transaction_state"] == "applied" and d_rec["drag_render_pending"] is True
    assert d_rec["execution_pending"] is False and d_rec["retry_safe"] is False
    assert d_rec["drag_render_floor"] == ("s1", 9, 2)
    assert not any(k in d_rec for k in ("settle_observed", "settle_observed_at", "settle_observed_by", "settle_observed_first_at"))

    assert apply_drag_receipt_record(
        d_rec,
        dict(base_drag_ev, execution_pending=True, success=False, error="Blocked", retry_safe=True),
        now_wall=106.0, now_mono=16.0,
    ) is True
    assert d_rec["transaction_state"] == "failed" and d_rec["retry_safe"] is True
    assert d_rec["drag_render_pending"] is False and d_rec["execution_pending"] is False


# ---------------------------------------------------------------------------
# TX5: Settlement grace, admission hold, idle gate release & compaction
# ---------------------------------------------------------------------------


def test_tx5_settle_transaction_grace_admission():
    preview_rec = {
        "settle_observed_by": "choice_request",
        "settled_by": "native_choice_screen_successor",
        "settled_pending": False,
        "ended": False,
        "settled_screen": {
            "interactions": [
                "non_dict_ignored",
                {"source": "button", "type": "choice", "action_names": ["SetVariable", "ChoiceReturn"]},
            ]
        },
    }
    assert transaction_settle_grace(preview_rec) == 4.0
    for neg in (
        {"settled_by": "other"},
        {"settled_pending": True},
        {"ended": True},
        {"settled_screen": {"interactions": [{"source": "screen", "type": "choice", "action_names": ["ChoiceReturn"]}]}},
        {"settled_screen": {"interactions": [{"source": "button", "type": "nav", "action_names": ["ChoiceReturn"]}]}},
        {"settled_screen": {"interactions": [{"source": "button", "type": "choice", "action_names": ["Jump"]}]}},
        {"settled_screen": None},
    ):
        assert transaction_settle_grace(dict(preview_rec, **neg), structural_grace=0.75) == 0.75

    # attributed_state_change: interaction_type overrides resolved_as when non-empty!
    assert transaction_settle_grace({"settle_observed_by": "attributed_state_change", "interaction_type": "choice"}) == 15.0
    assert transaction_settle_grace({"settle_observed_by": "attributed_state_change", "interaction_type": "other", "resolved_as": "choice"}) == 5.0
    assert transaction_settle_grace({"settle_observed_by": "attributed_state_change", "interaction_type": "", "resolved_as": "choice"}) == 15.0
    assert transaction_settle_grace({"settle_observed_by": "attributed_state_change", "resolved_as": "button"}) == 5.0

    # 2. admission_hold_expiry & transaction_holds_admission
    assert admission_hold_expiry({"settle_observed": False, "settle_observed_first_at": 10.0}) is None
    assert admission_hold_expiry({"settle_observed": True, "settle_observed_first_at": "bad", "settle_observed_at": "bad"}) is None
    assert admission_hold_expiry({"settle_observed": True, "settle_observed_at": 10.0}) == 10.75
    assert admission_hold_expiry({"settle_observed": True, "settle_observed_first_at": 8.0, "settle_observed_at": 12.0}) == 8.75

    assert transaction_holds_admission({"transaction_state": "accepted", "gate_released": True}, now_mono=999.0) is True
    assert transaction_holds_admission({"transaction_state": "settled"}, now_mono=0.0) is False
    assert transaction_holds_admission({"transaction_state": "applied", "gate_released": True}, now_mono=0.0) is False
    assert transaction_holds_admission({"transaction_state": "applied"}, now_mono=999.0) is True
    held_rec = {"transaction_state": "applied", "settle_observed": True, "settle_observed_first_at": 10.0}
    assert transaction_holds_admission(held_rec, now_mono=10.749) is True
    assert transaction_holds_admission(held_rec, now_mono=10.75) is False

    # 3. shim_heartbeat_alive & release_idle_admission_record
    assert shim_heartbeat_alive(None, now_mono=0.0, idle_ttl=30.0) is False
    assert shim_heartbeat_alive(0.0, now_mono=0.0, idle_ttl=30.0) is True
    assert shim_heartbeat_alive(25.0, now_mono=35.0, idle_ttl=30.0) is True
    assert shim_heartbeat_alive(0.0, now_mono=29.999, idle_ttl=30.0) is True
    assert shim_heartbeat_alive(0.0, now_mono=30.0, idle_ttl=30.0) is False

    idle_rec = {"applied_elapsed_at": 5.0, "last_event_at": 10.0}
    assert release_idle_admission_record(idle_rec, now_mono=39.9, now_wall=500.0, shim_alive=False, idle_ttl=30.0) is False
    assert release_idle_admission_record(idle_rec, now_mono=40.0, now_wall=500.0, shim_alive=True, idle_ttl=30.0, live_multiplier=4.0) is False
    assert release_idle_admission_record(idle_rec, now_mono=40.0, now_wall=500.0, shim_alive=False, idle_ttl=30.0) is True
    assert idle_rec["gate_released_by"] == "abandoned_shim" and idle_rec["gate_released_at"] == 500.0


def test_tx5_live_shim_idle_release_and_drag_settlement_finalization():
    live_idle_rec = {"applied_elapsed_at": 10.0}
    assert release_idle_admission_record(live_idle_rec, now_mono=129.9, now_wall=600.0, shim_alive=True, idle_ttl=30.0, live_multiplier=4.0) is False
    assert release_idle_admission_record(live_idle_rec, now_mono=130.0, now_wall=600.0, shim_alive=True, idle_ttl=30.0, live_multiplier=4.0) is True
    assert live_idle_rec["gate_released_by"] == "idle_ttl_live_shim"

    # 4. settle_transaction_record & finalize_transaction_if_quiet
    complete_drag = {"transaction_state": "applied", "operation": "drag", "drag_render_pending": False, "settle_observed": True, "gesture_completed": True, "gate_released": True}
    assert settle_transaction_record(complete_drag) is True
    assert complete_drag['transaction_state'] == 'settled'
    assert complete_drag['settled_by'] == 'drag_render_completed'
    assert 'gate_released' not in complete_drag

    for incomplete_override in ({"drag_render_pending": True}, {"settle_observed": False}, {"gesture_completed": False}):
        inc = {
            "transaction_state": "applied",
            "operation": "drag",
            "drag_render_pending": False,
            "settle_observed": True,
            "gesture_completed": True,
            **incomplete_override,
        }
        assert settle_transaction_record(inc) is False
        assert inc["transaction_state"] == "failed" and inc["observation_reason"] == "completion_observation_superseded"

    assert finalize_transaction_if_quiet({"transaction_state": "accepted"}, now_mono=100.0, now_wall=100.0) == (False, None, None)

    # Drag observation timeout at exact click_timeout boundary
    d_quiet = {"transaction_state": "applied", "operation": "drag", "applied_elapsed_at": 10.0}
    assert finalize_transaction_if_quiet(d_quiet, now_mono=19.99, now_wall=200.0, click_timeout=10.0) == (False, None, None)
    assert finalize_transaction_if_quiet(d_quiet, now_mono=20.0, now_wall=200.0, click_timeout=10.0) == (True, "failed_drag", None)

    # Click observation timeout requires click_render_floor is not None
    c_no_floor = {"transaction_state": "applied", "click_render_pending": True, "click_executed": True, "resolved_as": "button", "interaction_type": "other", "applied_elapsed_at": 10.0}
    assert finalize_transaction_if_quiet(c_no_floor, now_mono=25.0, now_wall=200.0, click_timeout=10.0, idle_ttl=100.0) == (False, None, None)


def test_tx5_settle_settle_grace_incomplete_drag_settle():
    c_no_floor = {"transaction_state": "applied", "click_render_pending": True, "click_executed": True, "resolved_as": "button", "interaction_type": "other", "applied_elapsed_at": 10.0}
    c_floor = dict(c_no_floor, click_render_floor=("s1", 1, 0))
    assert finalize_transaction_if_quiet(c_floor, now_mono=19.99, now_wall=200.0, click_timeout=10.0) == (False, None, None)
    assert finalize_transaction_if_quiet(c_floor, now_mono=20.0, now_wall=200.0, click_timeout=10.0) == (True, "failed_click", None)

    # Settle grace boundary & incomplete drag at settle grace
    s_quiet = {"transaction_state": "applied", "settle_observed": True, "settle_observed_at": 10.0}
    assert finalize_transaction_if_quiet(s_quiet, now_mono=10.74, now_wall=200.0, structural_grace=0.75) == (False, None, None)
    assert finalize_transaction_if_quiet(s_quiet, now_mono=10.75, now_wall=200.0, structural_grace=0.75) == (True, "settled", 10.75)

    d_bad_settle = {"transaction_state": "applied", "operation": "drag", "drag_render_pending": True, "settle_observed": True, "settle_observed_at": 10.0, "gesture_completed": True}
    assert finalize_transaction_if_quiet(d_bad_settle, now_mono=10.75, now_wall=200.0, structural_grace=0.75) == (True, "failed_drag", None)

    # Already gate_released vs new idle release
    assert finalize_transaction_if_quiet({"transaction_state": "applied", "gate_released": True, "applied_elapsed_at": 0.0}, now_mono=999.0, now_wall=999.0) == (False, None, None)
    g_rel = {"transaction_state": "applied", "applied_elapsed_at": 10.0}
    assert finalize_transaction_if_quiet(g_rel, now_mono=40.0, now_wall=500.0, shim_seen_at=None, idle_ttl=30.0) == (True, "released_gate", None)

    # 5. compact_transaction_record
    assert compact_transaction_record({"compacted": True, "transaction_state": "settled"}, total_events=0) is False
    assert compact_transaction_record({"transaction_state": "applied", "drain_index": 2}, total_events=2) is False
    assert compact_transaction_record({"transaction_state": "settled", "drain_index": 1}, total_events=2) is False

    full_rec = {
        "action_nonce": "t1",
        "transaction_state": "settled",
        "drain_index": 3,
        "events_truncated": 4,
        "events": [{"type": "narration"}],
        "initial_screen_signature": "drop_me",
        "click_render_floor": ("s", 1, 0),
        "mutation_may_have_applied": True,
        "target_hovered": True,
        "revision": 2,
    }
    assert compact_transaction_record(full_rec, total_events=3) is True
    assert full_rec["compacted"] is True
    assert full_rec["event_count"] == 7
    assert full_rec["events"] == [] and full_rec["drain_index"] == 0
    assert "initial_screen_signature" not in full_rec and "click_render_floor" not in full_rec
    assert full_rec["mutation_may_have_applied"] is True and full_rec["target_hovered"] is True
    assert full_rec["revision"] == 3
    assert set(full_rec.keys()) <= (TOMBSTONE_KEYS | {"events", "drain_index"})


# ---------------------------------------------------------------------------
# TX6: Per-nonce rewind landing capture state machine
# ---------------------------------------------------------------------------


def test_tx6_rewind_keep_rewind_landing_abandon_rewind_landing_bound():
    landings: OrderedDict[str, dict[str, Any]] = OrderedDict()

    # 1. keep_rewind_landing & abandon_rewind_landing bounded FIFO & idempotence
    for idx in range(4):
        keep_rewind_landing(landings, f"n{idx}", {"idx": idx}, max_landings=3)
    assert list(landings.keys()) == ["n1", "n2", "n3"]
    keep_rewind_landing(landings, "n1", {"idx": 10}, max_landings=3)
    assert list(landings.keys()) == ["n2", "n3", "n1"]
    for ignored in (None, "", 123, "n1"):
        abandon_rewind_landing(landings, ignored, max_landings=3)  # type: ignore[arg-type]
    assert landings["n1"] == {"idx": 10}
    assert MAX_REWIND_LANDINGS == 32 and REWIND_LANDING_ROWS == 64

    # 2. capture_rewind_landing full lifecycle
    landings.clear()
    awaiting, capture = None, None

    # Non-rewind, pending rewind, or failed rewind command_result ignored
    for ignored_ev in (
        {"type": "command_result", "command": "save", "nonce": "s1", "success": True},
        {"type": "command_result", "command": "rewind", "nonce": "r0", "success": False},
        {"type": "command_result", "command": "rewind", "nonce": "r0", "success": True, "execution_pending": True},
        {"type": "command_result", "command": "rewind", "nonce": "", "success": True},
    ):
        awaiting, capture = capture_rewind_landing(landings, awaiting, capture, ignored_ev)
        assert awaiting is None and capture is None

    # First rewind receipt sets awaiting; second rewind receipt before rollback abandons the first!
    awaiting, capture = capture_rewind_landing(
        landings, awaiting, capture,
        {"type": "command_result", "command": "rewind", "nonce": "rw-1", "success": True},
    )
    assert awaiting == "rw-1" and capture is None
    awaiting, capture = capture_rewind_landing(
        landings, awaiting, capture,
        {"type": "command_result", "command": "rewind", "nonce": "rw-2", "success": True},
    )
    assert awaiting == "rw-2" and landings["rw-1"] == {"abandoned": True}

    # Rollback notice for rw-2 starts capture without abandoning rw-2
    awaiting, capture = capture_rewind_landing(
        landings, awaiting, capture,
        {"type": "game_resumed", "reason": "rollback", "rewind_nonce": "rw-2", "timeline_serial": 10},
    )
    assert awaiting is None and capture is not None and capture["nonce"] == "rw-2"
    assert "rw-2" not in landings

    # Duplicate command_result for active capture nonce or already-recorded nonce is ignored
    awaiting, capture = capture_rewind_landing(
        landings, awaiting, capture,
        {"type": "command_result", "command": "rewind", "nonce": "rw-2", "success": True},
    )
    assert awaiting is None and capture["nonce"] == "rw-2"

    # Pre-rollback game_state (timeline_serial < notice_serial) is ignored!
    awaiting, capture = capture_rewind_landing(
        landings, awaiting, capture,
        {"type": "game_state", "timeline_serial": 9, "playback_status": {"rewind_nonce": "rw-2", "pause_reason": "held_for_advance"}},
    )
    assert capture is not None and "rw-2" not in landings

    # Story rows accumulate up to max_rows, then set truncated=True
    awaiting, capture = capture_rewind_landing(landings, awaiting, capture, {"type": "dialogue", "text": "Line 1"}, max_rows=3)
    assert len(capture["rows"]) == 3 and not capture.get("truncated")
    awaiting, capture = capture_rewind_landing(landings, awaiting, capture, {"type": "dialogue", "text": "Overflow"}, max_rows=3)
    assert len(capture["rows"]) == 3 and capture["truncated"] is True

    # Matching held_for_advance game_state at timeline_serial >= notice_serial commits landing!
    awaiting, capture = capture_rewind_landing(
        landings, awaiting, capture,
        {
            "type": "game_state",
            "_seq": 42,
            "timeline_serial": 10,
            "playback_status": {"rewind_nonce": "rw-2", "pause_reason": "held_for_advance"},
        },
        pending_type="choice_request",
    )
    assert awaiting is None and capture is None
    assert landings["rw-2"]["frame_seq"] == 42
    assert landings["rw-2"]["truncated"] is True
    assert landings["rw-2"]["pending_type"] == "choice_request"
    assert landings["rw-2"]["status"]["pause_reason"] == "held_for_advance"

    # Mismatched game_state playback_status abandons capture; lifecycle interruptions abandon both awaiting & capture
    _, cap3 = capture_rewind_landing(landings, "rw-wait", None, {"type": "game_resumed", "reason": "rollback", "rewind_nonce": "rw-3"})
    assert landings["rw-wait"] == {"abandoned": True}
    _, cap3 = capture_rewind_landing(landings, None, cap3, {"type": "game_state", "playback_status": {"rewind_nonce": "rw-3", "pause_reason": "other"}})
    assert cap3 is None and landings["rw-3"] == {"abandoned": True}


def test_tx6_rewind_ordereddict_capture_landing():
    for boundary_ev in (
        {"type": "left_to_title"},
        {"type": "game_started"},
        {"type": "game_ended"},
        {"type": "load_ready"},
        {"type": "game_resumed", "reason": "load"},
    ):
        l_tmp: OrderedDict[str, dict[str, Any]] = OrderedDict()
        aw_after, cap_after = capture_rewind_landing(
            l_tmp, "aw-x", {"nonce": "cap-x", "rows": [{"type": "game_resumed"}]}, boundary_ev,
        )
        assert aw_after is None and cap_after is None
        assert l_tmp["aw-x"] == {"abandoned": True} and l_tmp["cap-x"] == {"abandoned": True}


# ---------------------------------------------------------------------------
# TX7: Bridge clock invariance, health expiry, nonce family & queue/load recovery
# ---------------------------------------------------------------------------


def test_tx7_bridge_absorbs_test_bridge_settle_clock_test_bridge_hea(monkeypatch):
    for jump in (-3600, 3600):
        clock = install_clock(monkeypatch, VirtualClock(0.0), BRIDGE_CLOCK_MODULES)
        state = GameState()
        try:
            # 1. Observed boundary settle, heartbeat at origin 0, and trailing post-settle attribution
            assert state.consume_command() is None
            clock.epoch += jump
            assert state._shim_heartbeat_alive_locked(clock.elapsed)

            assert state.submit_command_with_ack({"name": "act", "nonce": "first", "reset_generation": 0, "args": {"index": 1}})[0]
            assert state.consume_command()["nonce"] == "first"
            state.push_event({"type": "command_result", "command": "act", "nonce": "first", "success": True, "resolved_as": "choice", "label": "Go"})
            state.set_pending_request({"type": "choice_request", "id": "next", "choices": ["On"]})
            applied_wall = state.get_action_transaction("first")["applied_at"]
            clock.epoch += jump
            assert state.get_action_transaction("first")["transaction_state"] == "applied"
            clock.advance(state._ACTION_SETTLE_GRACE + 0.1)
            settled = state.get_action_transaction("first")
            assert settled["transaction_state"] == "settled" and settled["applied_at"] == applied_wall

            clock.epoch += jump
            state.push_event({"type": "narration", "text": "Immediate trailing output"})
            assert any(e.get("text") == "Immediate trailing output" for e in state.get_action_transaction("first")["events"])
            clock.advance(state._ACTION_POST_SETTLE_GRACE + 0.1)
            state.push_event({"type": "narration", "text": "Unrelated later output"})
            assert not any(e.get("text") == "Unrelated later output" for e in state.get_action_transaction("first")["events"])

            # 2. First-outcome admission bound while story continues
            assert state.submit_command_with_ack({"name": "act", "nonce": "second", "reset_generation": 0, "args": {"index": 1}})[0]
            assert state.consume_command()["nonce"] == "second"
            state.push_event({"type": "command_result", "command": "act", "nonce": "second", "success": True, "resolved_as": "choice"})
            rec2 = state._act_transactions["second"]
            state.push_event({"type": "narration", "text": "First result"})
            grace = state._transaction_settle_grace(rec2)
            clock.advance(grace / 2)
            state.push_event({"type": "narration", "text": "Still speaking"})
            clock.epoch += jump
            assert state._transaction_holds_admission_locked(rec2)
            clock.advance(grace / 2 + 0.1)
            assert not state._transaction_holds_admission_locked(rec2)
            assert not state._finalize_transaction_if_quiet_locked(rec2)
        finally:
            state._durability.close()


def test_tx7_bridge_silent_shim_idle_release_click(tmp_path, monkeypatch):
    # 3. Silent shim idle release, click/drag render observation timeout, and recovery clock origin
    clock = install_clock(monkeypatch, VirtualClock(2_000_000.0), BRIDGE_CLOCK_MODULES)
    r_dir = tmp_path / "rec_clock"
    s_orig = GameState(storage_dir=str(r_dir))
    s_orig.configure_identity(1, "owned-clock", 1234)
    assert s_orig.submit_command_with_ack({"name": "act", "nonce": "idle-act", "reset_generation": 0, "args": {"index": 1}})[0]
    s_orig.consume_command()
    s_orig.push_event({"type": "command_result", "command": "act", "nonce": "idle-act", "success": True, "resolved_as": "choice"})
    orig_epoch = s_orig.get_action_transaction("idle-act")["applied_at"]
    s_orig._durability.close()

    clock.elapsed, clock.epoch = 0.0, clock.epoch + 3600
    s_rest = GameState(storage_dir=str(r_dir))
    try:
        s_rest.configure_identity(1, "owned-clock", 1234)
        early = s_rest.get_action_transaction("idle-act")
        assert early["transaction_state"] == "applied" and not early.get("admission_open") and early["applied_at"] == orig_epoch
        clock.epoch -= 7200
        clock.advance(s_rest._ACTION_APPLIED_IDLE_TTL + 0.1)
        late = s_rest.get_action_transaction("idle-act")
        assert late["transaction_state"] == "applied" and late["admission_open"] and late["released_by"] == "abandoned_shim"
    finally:
        s_rest._durability.close()

    # 4. ACT_PROCESS_CLOCK_FIELDS never persisted across append/compact/reset/load/free
    for boundary in ("append", "compact", "reset", "load", "free"):
        b_dir = tmp_path / f"bound_{boundary}"
        clock = install_clock(monkeypatch, VirtualClock(17.0), BRIDGE_CLOCK_MODULES)
        sb = GameState(storage_dir=str(b_dir))
        try:
            sb.configure_identity(1, "owned-clock", 1234)
            assert sb.submit_command_with_ack({"name": "act", "nonce": "b1", "reset_generation": 0, "args": {"index": 1}})[0]
            sb.consume_command()
            sb.push_event({"type": "command_result", "command": "act", "nonce": "b1", "success": True, "resolved_as": "choice"})
            sb.set_pending_request({"type": "choice_request", "id": "next", "choices": ["On"]})
            if boundary == "compact":
                monkeypatch.setattr(sb, "_MAX_TRANSACTION_JOURNAL_BYTES", 1)
                assert sb._maybe_rewrite_transaction_journal()
            elif boundary == "reset":
                assert sb.reset()
            elif boundary == "load":
                sb.push_event({"type": "game_resumed", "reason": "load", "restore_id": "lc"})
            elif boundary == "free":
                assert sb._seal_and_flush_transactions(terminalize=True)
            j_rows = [json.loads(line) for line in Path(sb._transaction_log_path).read_text(encoding="utf-8").splitlines()]
            snaps = [r["record"] for r in j_rows if r["journal_type"] == "act_transaction"]
            snaps += [rec for r in j_rows for rec in r.get("terminal_snapshots", [])]
            assert snaps and all(not ACT_PROCESS_CLOCK_FIELDS.intersection(rec) for rec in snaps)
            assert not ACT_PROCESS_CLOCK_FIELDS.intersection(sb.get_action_transaction("b1"))
        finally:
            sb._durability.close()


def test_tx7_bridge_journal_failure_degradation_oldest_failed(tmp_path, monkeypatch):
    # 5. Journal failure degradation, oldest failed item selection, SlotManager registration rejections, and decision_expires_at
    clock = install_clock(monkeypatch, VirtualClock(0.0), BRIDGE_CLOCK_MODULES)
    sh = GameState(storage_dir=str(tmp_path / "health"))
    real_sync = JsonlStore.sync
    try:
        sh.configure_identity(1, "owned-health", 1234)
        monkeypatch.setattr(JsonlStore, "sync", lambda stream: (_ for _ in ()).throw(OSError("outage")))
        assert not sh._persist_transaction_meta()
        clock.epoch += 3600
        assert sh.transport_status()["state"] == "retrying"
        clock.advance(10.1)
        st_deg = sh.transport_status()
        assert st_deg["state"] == "degraded" and not any(k.startswith("_") for k in st_deg["journal"])
        monkeypatch.setattr(JsonlStore, "sync", real_sync)
        assert sh._flush_transaction_snapshots() and sh._persist_transaction_meta()
        assert sh.transport_status()["state"] == "healthy"

        # Oldest failed item tracks elapsed order
        sh._note_journal_attempt(False, item="first")
        first_ep = clock.epoch
        clock.advance(2.0)
        clock.epoch -= 3600
        sh._note_journal_attempt(False, item="second")
        assert sh.transport_status()["journal"]["failure_since"] == first_ep
        clock.advance(8.1)
        assert sh.transport_status()["state"] == "degraded"
        sh._note_journal_attempt(True, item="first")
        assert sh.transport_status()["state"] == "retrying"
        clock.advance(2.0)
        assert sh.transport_status()["state"] == "degraded"
    finally:
        monkeypatch.setattr(JsonlStore, "sync", real_sync)
        sh._durability.close()

    mgr = SlotManager(storage_dir=str(tmp_path / "reg_rej"))
    deadline = clock.epoch + 10.0
    mgr.record_registration_rejection("tok", reason="reservation_conflict", message="retry", game_id="g", launch_id="L1", transient=True, retry_mode="launch", retry_until=deadline)
    clock.epoch -= 3600
    init_rej = mgr.registration_rejections("tok")
    assert len(init_rej) == 1 and init_rej[0]["transient"] and not any(k.startswith("_") for k in init_rej[0])
    mgr.record_registration_rejection("tok", reason="reservation_conflict", message="retry", game_id="g", launch_id="L1", transient=True, retry_mode="launch", retry_until=deadline)
    clock.advance(10.1)
    assert not mgr.registration_rejections("tok")[0]["transient"]
    clock.advance(mgr._REGISTRATION_REJECTION_TTL)
    assert mgr.registration_rejections("tok") == []

    # Admitted decision_expires_at enforcement, invalid values, deduplicated retry immutability, and recovery refusal
    se = GameState(storage_dir=str(tmp_path / "exp"))
    try:
        se.configure_identity(1, "owned-exp", 1234)
        for bad_exp in (float("inf"), float("-inf"), float("nan"), True, "soon", 10**400, -(10**400)):
            assert not se.submit_command_with_ack({"name": "act", "nonce": f"bad-{bad_exp}", "reset_generation": 0, "args": {"index": 1}, "decision_expires_at": bad_exp})[0]
        cmd_ok = {"name": "act", "nonce": "timed", "reset_generation": 0, "args": {"index": 1}, "decision_expires_at": clock.epoch + 10.0}
        ok, _, orig_view = se.submit_command_with_ack(cmd_ok)
        assert ok and "decision_deadline" not in orig_view
        clock.advance(11.0)
        clock.epoch -= 3600
        ok_rep, _, rep_view = se.submit_command_with_ack(dict(cmd_ok, decision_expires_at=clock.epoch + 9999.0))
        assert ok_rep and rep_view["deduplicated"]
        assert se.consume_command() is None
        assert se.get_action_transaction("timed")["transaction_state"] == "failed"
    finally:
        se._durability.close()


def test_tx7_command_nonce_family_isolation_act_save():
    # 1. Nonce family isolation (act <-> save, offloaded nonces, act receipt leaving same-nonce save queued)
    for first in ("act", "save"):
        g_fam = GameState()
        try:
            g_fam.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Continue"]})
            cmds = {
                "act": {"name": "act", "nonce": "shared", "reset_generation": 0, "args": {"index": 1, "decision": g_fam.get_state()["decision"]}},
                "save": {"name": "save", "nonce": "shared", "args": {"slot": "1-1"}},
            }
            second = "save" if first == "act" else "act"
            assert g_fam.submit_command_with_ack(cmds[first])[0] is True
            ok2, _, rej = g_fam.submit_command_with_ack(cmds[second])
            assert not ok2 and rej["reason"] == "nonce_family_mismatch" and rej.get("command_result") is None
            assert g_fam.consume_command()["name"] == first
            g_fam.push_event({"type": "command_result", "command": first, "nonce": "shared", "success": True})
            assert g_fam.submit_command_with_ack(cmds[first])[0] is True
        finally:
            g_fam._durability.close()

    g_off = GameState()
    g_off._offloaded_transaction_nonces["orig"] = None
    ok_off, _, ack_off = g_off.submit_command_with_ack({"name": "save", "nonce": "orig", "args": {"slot": "1-1"}})
    assert not ok_off and ack_off["reason"] == "nonce_family_mismatch"
    g_off._durability.close()


def test_tx7_command_command_receipt_payload_identity_after(tmp_path):
    # 2. Command receipt payload identity after signature churn, late receipt without signature, bounded pins, back & load churn
    g_id = GameState()
    try:
        g_id._MAX_COMMAND_NONCES = 2
        g_id._MAX_COMMAND_RESULT_NONCES = 3
        g_id._MAX_PENDING_COMMANDS = 4
        orig_set = {"name": "set", "nonce": "orig-set", "args": {"key": "typing_speed", "value": 100}}
        assert g_id.submit_command_with_ack(orig_set)[0]
        g_id.consume_command()
        g_id.push_event({"type": "command_result", "command": "set", "nonce": "orig-set", "success": True, "value": 100})
        for idx in range(2):
            c_i = dict(orig_set, nonce=f"other-{idx}")
            assert g_id.submit_command_with_ack(c_i)[0]
            g_id.consume_command()
            g_id.push_event({"type": "command_result", "command": "set", "nonce": f"other-{idx}", "success": True, "value": 100})
        assert "orig-set" in g_id._delivered_command_result_nonces
        assert g_id.submit_command_with_ack(orig_set)[2]["command_result"]["value"] == 100
        ok_bad, msg_bad, _ = g_id.submit_command_with_ack(dict(orig_set, args={"key": "typing_speed", "value": 999}))
        assert not ok_bad and "different command or argument" in msg_bad

        # Evict from both caches, then deliver late native receipt -> command_retry_identity_unavailable
        g_id._MAX_COMMAND_NONCES = g_id._MAX_COMMAND_RESULT_NONCES = 1
        for nonce in ("evict-1", "evict-2"):
            c_e = dict(orig_set, nonce=nonce)
            g_id.submit_command_with_ack(c_e)
            g_id.consume_command()
            g_id.push_event({"type": "command_result", "command": "set", "nonce": nonce, "success": True, "value": 100})
        assert "orig-set" not in g_id._recent_command_nonces and "orig-set" not in g_id._delivered_command_result_nonces
        g_id.push_event({"type": "command_result", "command": "set", "nonce": "orig-set", "success": True, "value": 100})
        ok_unv, _, ack_unv = g_id.submit_command_with_ack(orig_set)
        assert not ok_unv and ack_unv["reason"] == "command_retry_identity_unavailable"

        # Load payload mismatch & supersession after churn
        g_load = GameState()
        g_load._MAX_COMMAND_NONCES = 1
        load_cmd = {"name": "load", "nonce": "load-1", "instance_id": g_load.instance_id, "reset_generation": 0, "args": {"slot": "1-orig"}}
        assert g_load.submit_command_with_ack(load_cmd)[0]
        g_load.consume_command()
        g_load.push_event({"type": "command_result", "command": "load", "nonce": "load-1", "success": True, "restore_id": "r1", "slot": "1-orig", "presentation_ready": False})
        g_load.push_event({"type": "game_resumed", "reason": "load", "restore_id": "r1", "command_nonce": "load-1"})
        for n_c in ("c1", "c2"):
            g_load.submit_command_with_ack({"name": "set", "nonce": n_c, "args": {"key": "typing_speed", "value": 100}})
            g_load.consume_command()
            g_load.push_event({"type": "command_result", "command": "set", "nonce": n_c, "success": True})
        assert g_load.submit_command_with_ack(dict(load_cmd, args={"slot": "1-diff"}))[2]["reason"] == "load_retry_payload_mismatch"
        assert g_load.submit_command_with_ack(load_cmd)[0]
        g_load.push_event({"type": "game_resumed", "reason": "rollback"})
        assert g_load.submit_command_with_ack(load_cmd)[2]["reason"] == "load_superseded"
        g_load._durability.close()
    finally:
        g_id._durability.close()

    # 3. Follower queue expiry, retired deferred command completion, and load recovery after timeline exit
    g_q = GameState(str(tmp_path / "queue"))
    try:
        with patch("vnflight.bridge.time.monotonic", return_value=2000.0) as m_clk:
            head = {"name": "progress", "nonce": "head", "args": {}}
            follower = {"name": "advance", "nonce": "follower", "args": {}}
            assert g_q.submit_command_with_ack(head)[0] and g_q.consume_command()["nonce"] == "head"
            assert g_q.submit_command_with_ack(follower)[0]
            m_clk.return_value += 301.0
            g_q.push_event({"type": "command_result", "command": "progress", "nonce": "head", "success": True})
            assert g_q.consume_command() is None
            assert g_q.observe_command_result({"name": "advance", "nonce": "follower"})[2]["command_result"]["reason"] == "queue_expired_before_dispatch"

        # Deferred inventory_scan completion after churn + rollback
        inv = {"name": "inventory_scan", "nonce": "inv-1", "args": {}}
        assert g_q.submit_command_with_ack(inv)[0] and g_q.consume_command()["nonce"] == "inv-1"
        g_q.push_event({"type": "command_result", "command": "inventory_scan", "nonce": "inv-1", "success": True, "execution_pending": True})
        for idx in range(65):
            p_i = {"name": "progress", "nonce": f"p-{idx}", "args": {}}
            g_q.submit_command_with_ack(p_i)
            g_q.consume_command()
            g_q.push_event({"type": "command_result", "command": "progress", "nonce": f"p-{idx}", "success": True})
        g_q.push_event({"type": "game_resumed", "reason": "rollback"})
        assert g_q.observe_command_result({"name": "inventory_scan", "nonce": "inv-1"})[2]["command_result"]["outcome_unconfirmed"]
        g_q.push_event({"type": "command_result", "command": "inventory_scan", "nonce": "inv-1", "success": True, "execution_pending": False})
        final_inv = g_q.observe_command_result({"name": "inventory_scan", "nonce": "inv-1"})[2]["command_result"]
        assert final_inv["success"] and not final_inv.get("execution_pending")

        # Title boundary restoration_invalidations survives reset and yields to real load_declined receipt
        ld_disp = {"name": "load", "nonce": "ld-disp", "args": {}, "instance_id": g_q.instance_id, "reset_generation": g_q.reset_generation}
        assert g_q.submit_command_with_ack(ld_disp)[0] and g_q.consume_command()["nonce"] == "ld-disp"
        g_q.push_event({"type": "left_to_title"})
        assert g_q.reset()
        assert any(r["command_nonce"] == "ld-disp" and r["dispatch_started"] for r in g_q.get_state()["restoration_invalidations"])
        g_q.push_event({"type": "command_result", "command": "load", "nonce": "ld-disp", "success": False, "reason": "load_declined", "error": "Declined"})
        assert not any(r["command_nonce"] == "ld-disp" for r in g_q.get_state()["restoration_invalidations"])
    finally:
        g_q._close_log()
        g_q._durability.close()


def test_tx7_command_load_recovery_handlercontext_stubbed_transport():
    # Load recovery via HandlerContext with stubbed transport (zero HTTP!)
    for ev, fetch, lose_ack in (
        ({"type": "left_to_title"}, True, False),
        ({"type": "left_to_title"}, False, False),
        ({"type": "game_resumed", "reason": "rollback"}, True, True),
    ):
        g_lr = GameState()
        try:
            g_lr.push_event({"type": "narration", "text": "Original"})
            client = BridgeClient("http://127.0.0.1:1")
            submits: list[str] = []

            def fake_get(path, params=None, **_kw):
                return 200, g_lr.get_state(since=int((params or {}).get("since", 0)))

            def fake_post(path, body, **_kw):
                submits.append(body["nonce"])
                ok, msg, ack = g_lr.submit_command_with_ack(body)
                if len(submits) == 1:
                    assert ok
                    if fetch:
                        assert g_lr.consume_command() == body
                    g_lr.push_event(dict(ev))
                    if lose_ack:
                        return 0, {"error": "simulated lost ack"}
                return (200 if ok else 400), dict(ack, message=msg)

            client._get = fake_get
            client._post = fake_post
            ctx = HandlerContext(client)
            res = handle_tool(ctx, "load", {"slot": "1-owned", "_transport_deadline": 1e12})
            if lose_ack:
                res = handle_tool(ctx, "load", {"command_nonce": submits[0], "_transport_deadline": 1e12})
            assert res["reason"] == ("load_superseded" if fetch else "load_superseded_before_dispatch")
            assert client._pending_load is None and len(set(submits)) == 1
        finally:
            g_lr._durability.close()


def test_tx7b_pre_dispatch_act_cancellation_pre(tmp_path):
    import glob
    from vnflight.action_outcome import (
        action_exit_code,
        action_outcome,
        action_verdict,
        mcp_tool_failed,
        transport_timeout_before_submission,
    )

    # 1. Pre-dispatch act cancellation, pre-submission deadline refusal, queue-expiry log continuity, and tied DurabilityTickets.
    gs_pre = GameState(storage_dir=str(tmp_path / "pre_disp"))
    try:
        gs_pre.configure_identity(1, "g", 1234)
        gs_pre.push_event({"type": "game_started"})
        gs_pre.set_pending_request({"type": "choice_request", "id": "r1", "choices": [{"label": "A", "index": 1}, {"label": "B", "index": 2}]})
        gs_pre.submit_command_with_ack({"name": "save", "nonce": "s1", "args": {"slot": "x"}})
        gs_pre.submit_command_with_ack({"name": "act", "nonce": "n1", "reset_generation": gs_pre.reset_generation, "args": {"index": 1}})
        gs_pre.consume_command()
        gs_pre.set_pending_request({"type": "choice_request", "id": "r2", "choices": [{"label": "C", "index": 1}, {"label": "D", "index": 2}]})
        tx_pre = gs_pre.get_action_transaction("n1")
        assert tx_pre["transaction_state"] == "failed" and tx_pre["reason"] == "admission_revoked_before_dispatch"
        assert action_verdict(dict(tx_pre, transaction=tx_pre)).kind == "refused"

        # Queue expiry before dispatch writes sequential _seq into playthrough_*.jsonl and marks delivery="not_sent"
        gs_pre.submit_command_with_ack({"name": "save", "nonce": "s2", "args": {"slot": "y"}})
        gs_pre._recent_command_nonces["s2"]["queued_at"] -= 301
        gs_pre.consume_command()
        gs_pre.push_event({"type": "narration", "text": "later"})
        exp_ack = gs_pre.observe_command_result({"name": "save", "nonce": "s2"})[2]["command_result"]
        assert exp_ack["reason"] == "queue_expired_before_dispatch"
        assert exp_ack["execution_applied"] is False and exp_ack["delivery"] == "not_sent"
        assert action_verdict(exp_ack).kind == "refused"

        gs_pre._flush_log()
        log_path = glob.glob(str(tmp_path / "pre_disp" / "playthrough_*.jsonl"))[0]
        logged_seqs = [json.loads(ln)["_seq"] for ln in Path(log_path).read_text(encoding="utf-8").splitlines()]
        assert logged_seqs == [r["_seq"] for r in gs_pre.get_state()["transcript"]]

        # Reset cancellation before vs after dispatch
        undisp = GameState._interrupted_command_result("save", "n1", "reset", False)
        assert undisp["execution_applied"] is False and undisp["delivery"] == "not_sent" and action_verdict(undisp).kind == "refused"
        disp = GameState._interrupted_command_result("save", "n2", "reset", True)
        assert "execution_applied" not in disp and disp["mutation_may_have_applied"] is True and action_verdict(disp).kind == "unconfirmed"

        gs_pre.submit_command({"name": "save", "nonce": "queued_rst", "args": {"slot": "owned"}})
        with gs_pre._lock:
            rst_recs = gs_pre._cancel_queued_commands_locked("reset")
        q_rec = next(r for r in rst_recs if r["nonce"] == "queued_rst")
        assert q_rec["retry_safe"] is True and action_verdict(q_rec).kind == "refused"
    finally:
        gs_pre._close_log()
        gs_pre._durability.close()


def test_tx7b_ticket_order_lost_input_reply_and_late_rows(monkeypatch):
    import time as _time
    from vnflight import client as client_mod, durability
    from vnflight.action_outcome import action_exit_code, action_outcome
    from vnflight.format import build_wait_data, format_wait_text

    class NoSubmitClient:
        def command(self, *_a, **_k): raise AssertionError("must not submit")
        def __getattr__(self, name): raise AttributeError(name)

    for tool, params in (("advance", {}), ("command", {"name": "next", "args": {}}), ("load", {"slot": "1-1"})):
        r_ns = handle_tool(HandlerContext(client=NoSubmitClient()), tool, dict(params, _transport_deadline=_time.monotonic() - 1))
        assert r_ns["action_outcome"] == "refused"

    with monkeypatch.context() as mp:
        mp.setattr(durability.time, "monotonic", lambda: 100.0)
        older_t, newer_t = durability.DurabilityTicket(), durability.DurabilityTicket()
        assert older_t.created == newer_t.created
        slot_stub = type("Slot", (), {"_acceptance_tickets": {"n": older_t}, "_snapshot_tickets": {}, "_event_tickets": {"n": newer_t}})()
        assert GameState._transaction_reply_ticket_locked(slot_stub, "n") is newer_t

    c_in = BridgeClient()
    in_state = {"instance_id": "owned", "reset_generation": 1, "pending_request": {"type": "input_request", "id": "name"}}
    in_rec = {"request_id": "name", "instance_id": "owned", "reset_generation": 1, "status": "available"}
    in_posts: list[dict] = []
    c_in._get = lambda path, params=None, timeout=3: (200, dict(in_state if path == "/state" else in_rec))
    c_in._post = lambda _p, body, **_kw: (
        in_posts.append(body),
        in_rec.update(status="pending", input_nonce="owned-nonce", submitted_text=body["text"]),
        (0, {"error": "simulated lost reply"}),
    )[2]
    in1 = c_in.input_text("Alex", wait=False)
    assert in1["accepted"] is False and in1["acceptance_unknown"] is True and action_outcome(in1) == "unconfirmed"
    in2 = c_in.input_text("Alex", wait=False)
    assert in2["accepted"] is True and in2["input_pending"] is True and in2["acceptance_unknown"] is False
    assert in2["confirmed"] is False and action_outcome(in2) == "pending" and action_exit_code(in2) == 0
    assert c_in._pending_input["submitted"] is True and c_in._pending_input["submission_unknown"] is False and len(in_posts) == 1
    c_in._get = lambda *_a, **_kw: (503, {"error": "unavailable"})
    in3 = c_in.input_text("Alex", wait=False)
    assert in3["accepted"] is True and in3["acceptance_unknown"] is False and action_outcome(in3) == "pending" and len(in_posts) == 1

    gs_late = GameState()
    try:
        gs_late.push_event({"type": "narration", "text": "Line one", "_source_id": "shim-a", "_source_seq": 1})
        gs_late.push_event({"type": "left_to_title", "reason": "ending", "_source_id": "shim-a", "_source_seq": 3})
        gs_late.push_event({"type": "context", "context": "main_menu", "_source_id": "shim-a", "_source_seq": 4})
        gs_late.push_event({"type": "inventory_update", "inventory": ["Item A"], "changed": ["Item A"], "removed": [], "late_delivery": "connection", "_source_id": "shim-a", "_source_seq": 2})
        inv_row = next(e for e in gs_late.transcript if e.get("type") == "inventory_update")
        assert inv_row.get("late_delivery") == "connection" and not inv_row.get("post_terminal")
        assert "Item A" in (format_wait_text(build_wait_data(list(gs_late.transcript))).get("delivery_note") or "")
        gs_late.push_event({"type": "inventory_update", "inventory": ["Item B"], "changed": ["Item B"], "removed": [], "_source_id": "shim-a", "_source_seq": 5})
        assert gs_late.transcript[-1].get("post_terminal") is True
    finally:
        gs_late._durability.close()


def test_tx7b_late_gamestate_push_close_resolved():
    gs_anom = GameState()
    try:
        gs_anom.push_event({"type": "narration", "text": "Line five", "_source_id": "shim-a", "_source_seq": 5})
        gs_anom.anomaly_flag = {"kind": "fixture_anomaly", "message": "Fixture"}
        gs_anom.push_event({"type": "narration", "text": "Line three", "late_delivery": "connection", "_source_id": "shim-a", "_source_seq": 3})
        assert "_resolved_at" not in gs_anom.anomaly_flag
        gs_anom.push_event({"type": "narration", "text": "Line six", "_source_id": "shim-a", "_source_seq": 6})
        assert gs_anom.anomaly_flag["_resolved_by"] == "narration"
    finally:
        gs_anom._durability.close()


def test_tx7b_late_gamestate_push_pending_request(monkeypatch):
    import argparse
    import time as _time
    import urllib.error
    from vnflight import client as client_mod, format as fmt_mod, handlers as h_mod
    from vnflight.action_outcome import action_outcome, mcp_tool_failed, transport_timeout_before_submission
    from vnflight.client import _command_observation_unavailable
    from vnflight.presentation_lane import bridge_outage_message

    gs_mw = GameState()
    try:
        gs_mw.push_event({"type": "context", "context": "in_game"})
        gs_mw.push_event({"type": "narration", "text": "Line five", "_source_id": "shim-a", "_source_seq": 5})
        gs_mw.set_pending_request({"type": "choice_request", "id": "menu-1", "choices": ["Left", "Right"]})
        vclk = VirtualClock(100.0)
        vclk.sleep = vclk.advance  # type: ignore[attr-defined]
        c_mw = BridgeClient("http://127.0.0.1:9593")
        c_mw._get = lambda path, params=None, **_kw: (
            200,
            json.loads(json.dumps(
                gs_mw.get_state(since=int((params or {}).get("since", 0))) if path == "/state"
                else ({"status": gs_mw.status, "event_counter": gs_mw.event_counter} if path == "/status"
                      else {"pending": gs_mw.pending_request}),
                default=str,
            )),
        )
        c_mw._refresh_dynamic_slot = lambda: None
        with monkeypatch.context() as mp:
            mp.setattr(client_mod, "time", vclk)
            c_mw.wait(timeout=1.0)
            gs_mw.push_event({"type": "narration", "text": "Line three", "late_delivery": "connection", "_source_id": "shim-a", "_source_seq": 3})
            t_start = vclk.elapsed
            mw_res = c_mw.wait(timeout=2.5, min_wait=1.0)
            assert [e.get("text") for e in mw_res.events if e.get("type") == "narration"] == ["Line three"]
            assert mw_res.pending is not None and (vclk.elapsed - t_start) >= 0.99
    finally:
        gs_mw._durability.close()

    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    fmt_mod.set_text_interface("mcp")
    try:
        c_out = BridgeClient("http://127.0.0.1:9")
        with monkeypatch.context() as mp:
            mp.setattr(client_mod, "bridge_urlopen", lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.URLError(ConnectionRefusedError("refused"))))
            ctx_out = HandlerContext(c_out)
            exp_outage = bridge_outage_message(ctx_out, refused=False)
            now_m = _time.monotonic()
            for tool in ("save", "back", "advance", "rewind", "replay", "load"):
                r_out = handle_tool(ctx_out, tool, {"command_nonce": "fixture-" + tool, "_transport_deadline": now_m + 4.0, "_response_deadline": now_m + 6.0})
                assert r_out.get("reason") == "bridge_unavailable" and r_out.get("error") == exp_outage
                assert action_outcome(r_out) == "unconfirmed" and r_out.get("retry_safe") is False and mcp_tool_failed(tool, r_out)
            fresh_out = handle_tool(ctx_out, "save", {"name": "x", "_transport_deadline": now_m + 4.0, "_response_deadline": now_m + 6.0})
            assert action_outcome(fresh_out) == "refused" and fresh_out.get("error") == bridge_outage_message(ctx_out)
    finally:
        fmt_mod.set_text_interface(prev_iface)

    for unk_load in (
        _command_observation_unavailable(transport_timeout_before_submission(), "fixture-load"),
        {"ok": False, "success": False, "command": "load", "command_nonce": "fixture-load", "outcome_unconfirmed": True, "mutation_may_have_applied": True, "retry_safe": False, "reason": "command_observation_failed", "error": "fixture"},
    ):
        resets: list[dict] = []
        with monkeypatch.context() as mp:
            mp.setattr(navigation_handlers, "_run_transport_bounded_command", lambda *_a, _u=unk_load, **_k: dict(_u))
            mp.setattr(navigation_handlers, "_reset_timeline_context", lambda *_a, **_k: resets.append(_k))
            res_ul = h_mod.handle_load(argparse.Namespace(hooks=h_mod.Hooks()), {"command_nonce": "fixture-load"})
            assert action_outcome(res_ul) == "unconfirmed" and resets


def test_tx7b_action_outcome_timeout_before(tmp_path, monkeypatch):
    import argparse
    from handler_fakes import FakeClient
    from vnflight import archive_retention, client as client_mod, durability, format as fmt_mod, handlers as h_mod
    from vnflight.action_outcome import (
        action_exit_code,
        action_outcome,
        action_verdict,
        mcp_tool_failed,
        transport_timeout_before_submission,
    )

    with monkeypatch.context() as mp:
        mp.setattr(navigation_handlers, "_run_transport_bounded_command", lambda *_a, **_k: transport_timeout_before_submission())
        mp.setattr(navigation_handlers, "_reset_timeline_context", lambda *_a, **_k: pytest.fail("refused load keeps menu"))
        assert action_outcome(h_mod.handle_load(argparse.Namespace(hooks=h_mod.Hooks()), {})) == "refused"

    reconciled: list[Any] = []
    fc_ul = FakeClient(command_result={
        "ok": False, "success": False, "confirmed": False, "acceptance_unknown": True,
        "mutation_may_have_applied": True, "retry_safe": False, "command_nonce": "n-9",
        "transaction_state": "acceptance_unknown", "reason": "command_result_timeout_after_submission",
        "error": "Command 'load' was submitted but not confirmed.",
    })
    fc_ul.reconcile_after_load = reconciled.append
    ctx_ul = HandlerContext(fc_ul)
    ctx_ul.overlay.timeline_source_sequences = {"legacy": 42}
    assert handle_tool(ctx_ul, "load", {"slot": "1-1"})["action_outcome"] == "unconfirmed"
    assert reconciled == [] and ctx_ul.overlay.timeline_source_sequences == {"legacy": 42}

    # 5. Archive tail repair, transcript-only non-indexed archive, legacy null seal retention, _observe_instance _pending_load, and act_retry_payload_mismatch.
    ar_dir = tmp_path / "arch_tail"
    mgr1 = SlotManager(storage_dir=str(ar_dir))
    s_ids = []
    for i in range(2):
        sid = mgr1.assign(f"game{i}")
        s_ids.append(sid)
        assert mgr1.get(sid).submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": f"act{i}", "reset_generation": 0})[0]
        assert mgr1.free(sid)
        if i == 0:
            with open(mgr1._transaction_archive_path, "ab") as st_f:
                st_f.write(b'{"slot_id":')
    mgr2 = SlotManager(storage_dir=str(ar_dir))
    assert all(mgr2.get_transaction_archive(sid) is not None for sid in s_ids) and mgr2._compact_transaction_archive_index()

    to_dir = tmp_path / "story_only_arch"
    mgr_so = SlotManager(storage_dir=str(to_dir), load_archives=False)
    sid_so = mgr_so.assign("story-only")
    mgr_so.get(sid_so).push_event({"type": "narration", "text": "Retained line"})
    assert mgr_so.free(sid_so)
    assert mgr_so.get_transaction_archive(sid_so).get_transcript()[0]["text"] == "Retained line"
    assert mgr_so._compact_transaction_archive_index()
    assert Path(mgr_so._transaction_archive_path).read_text(encoding="utf-8") == ""
    mgr_so2 = SlotManager(storage_dir=str(to_dir))
    assert mgr_so2.get_transaction_archive(sid_so) is None and not mgr_so2._unavailable_archive_paths


def test_tx7b_path_write_text_utime(tmp_path, monkeypatch):
    import os
    import time as _time
    from vnflight import archive_retention, client as client_mod, durability, format as fmt_mod, handlers as h_mod

    ns_dead = tmp_path / "null_seal_dead"
    ns_dead.mkdir()
    j_dead = ns_dead / "transactions_story.jsonl"
    m_dead = Path(str(j_dead) + ".owner")
    j_dead.write_text("{}\n", encoding="utf-8")
    m_dead.write_text(json.dumps({"version": 1, "journal": j_dead.name, "owner": "dead"}), encoding="utf-8")
    for p in (j_dead, m_dead):
        os.utime(p, (1, 1))
    (ns_dead / "transaction_archives.jsonl").write_text(json.dumps({"slot_id": 7, "seal_id": None, "journal_path": str(j_dead), "timestamp": 1}) + "\n", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(archive_retention, "owned_process_state", lambda _: "dead")
        mgr_ns = SlotManager(storage_dir=str(ns_dead))
        assert mgr_ns._next_slot == 8 and not mgr_ns.transaction_archives and not j_dead.exists() and not m_dead.exists()

    for owner_st, is_old in (("dead", False), ("live", True), ("unknown", True)):
        ns_keep = tmp_path / f"null_seal_{owner_st}_{is_old}"
        ns_keep.mkdir()
        jk = ns_keep / "transactions_story.jsonl"
        mk = Path(str(jk) + ".owner")
        jk.write_text("{}\n", encoding="utf-8")
        mk.write_text(json.dumps({"version": 1, "journal": jk.name, "owner": owner_st}), encoding="utf-8")
        ts = 1 if is_old else _time.time()
        for p in (jk, mk):
            os.utime(p, (ts, ts))
        (ns_keep / "transaction_archives.jsonl").write_text(json.dumps({"slot_id": 7, "seal_id": None, "journal_path": str(jk), "timestamp": 1}) + "\n", encoding="utf-8")
        with monkeypatch.context() as mp:
            mp.setattr(archive_retention, "owned_process_state", lambda val: val)
            mgr_k = SlotManager(storage_dir=str(ns_keep))
            assert mgr_k._compact_transaction_archive_index()
            mgr_k._delete_archived_journals(list(mgr_k._archive_cleanup_backlog))
            mgr_k._prune_orphan_journals()
            assert jk.exists() and mk.exists()


def test_tx7b_bridgeclient_observe_instance_nonce():
    c_pl = BridgeClient()
    c_pl.instance_id = "old"
    c_pl._pending_load = {"nonce": "load", "instance_id": "old"}
    c_pl._observe_instance({"instance_id": "new", "reset_generation": 0})
    assert c_pl._pending_load is None
    c_pl._pending_load = {"nonce": "new-load", "instance_id": "new"}
    c_pl._observe_instance({"instance_id": "new", "reset_generation": 1})
    assert c_pl._pending_load["nonce"] == "new-load"

    gs_conf = GameState()
    try:
        assert gs_conf.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "same", "reset_generation": 0})[0]
        ok_c, _m_c, rej_c = gs_conf.submit_command_with_ack({"name": "act", "args": {"index": 2}, "nonce": "same", "reset_generation": 0})
        assert not ok_c and rej_c["reason"] == "act_retry_payload_mismatch"
        assert len(gs_conf.pending_commands) == 1 and gs_conf.get_action_transaction("same")["submitted_target"] == 1
    finally:
        gs_conf._durability.close()


# ---------------------------------------------------------------------------
# TX8: Hypothesis Stateful Verification — SlotTransactionStateMachine
# ---------------------------------------------------------------------------


class SlotTransactionStateMachine(RuleBasedStateMachine):
    """Stateful model exercising interleaved acts, receipts, shim replacements,
    virtual clock advances, event acknowledgments, compactions, and slot resets."""

    def __init__(self) -> None:
        super().__init__()
        self.clock = VirtualClock(0.0)
        self._orig_time = bridge_module.time
        bridge_module.time = self.clock  # type: ignore[assignment]
        self.gs = GameState()
        self.shim_idx = 1
        self.current_shim = "shim-1"
        self.seqs: dict[str, int] = {"shim-1": 1}
        _claim_shim(self.gs, self.current_shim)
        _deliver_shim_post(self.gs, "/reset", {"_shim_instance": self.current_shim, "_source_seq": 1, "_source_lane": "story"})
        self.nonce_counter = 0
        self.known_nonces: list[str] = []
        self.nonce_shim: dict[str, str] = {}
        self.permanently_settled: set[str] = set()

    def teardown(self) -> None:
        try:
            self.gs._durability.close()
        finally:
            bridge_module.time = self._orig_time

    def _next_seq(self, instance: str) -> int:
        self.seqs[instance] = self.seqs.get(instance, 0) + 1
        return self.seqs[instance]

    @rule()
    def publish_choice_and_submit_act(self) -> None:
        self.gs.set_pending_request({"type": "choice_request", "id": f"req-{self.nonce_counter}", "choices": ["Pick A", "Pick B"]})
        self.nonce_counter += 1
        nonce = f"act-{self.nonce_counter}"
        ok, _, _ = self.gs.submit_command_with_ack({
            "name": "act",
            "nonce": nonce,
            "reset_generation": self.gs.reset_generation,
            "args": {"index": 1, "decision": self.gs.get_state()["decision"]},
        })
        if ok:
            self.known_nonces.append(nonce)
            self.nonce_shim[nonce] = self.current_shim

    @rule()
    def dispatch_next(self) -> None:
        cmd = self.gs.consume_command()
        if cmd is not None and cmd.get("name") == "act":
            self.nonce_shim[cmd["nonce"]] = self.current_shim

    @rule(
        idx=st.integers(min_value=0, max_value=20),
        pending=st.booleans(),
        success=st.booleans(),
        click_pending=st.booleans(),
    )
    def deliver_act_receipt(self, idx: int, pending: bool, success: bool, click_pending: bool) -> None:
        if not self.known_nonces:
            return
        nonce = self.known_nonces[idx % len(self.known_nonces)]
        inst = self.nonce_shim.get(nonce, self.current_shim)
        seq = self._next_seq(inst)
        ev: dict[str, Any] = {
            "type": "command_result",
            "command": "act",
            "nonce": nonce,
            "_shim_instance": inst,
            "_source_id": inst,
            "_source_seq": seq,
            "_source_lane": "story",
            "timeline_serial": 0,
            "success": True if pending else success,
            "execution_pending": pending,
            "resolved_as": "button" if click_pending else "choice",
            "interaction_type": "other" if click_pending else "choice",
        }
        if not pending and success and click_pending:
            ev.update(click_executed=True, execution_applied=True, click_render_pending=True)
        elif not pending and not success:
            ev.update(error="Action failed", reason="act_failed")
        _deliver_shim_post(self.gs, "/event", ev)

    @rule()
    def emit_story_event(self) -> None:
        seq = self._next_seq(self.current_shim)
        _deliver_shim_post(
            self.gs,
            "/event",
            {"type": "narration", "text": f"line-{seq}", "_shim_instance": self.current_shim, "_source_seq": seq, "_source_lane": "story"},
        )

    @rule(dt=st.sampled_from([0.2, 0.8, 5.5, 11.0, 31.0]))
    def advance_clock(self, dt: float) -> None:
        self.clock.advance(dt)
        for nonce in self.known_nonces[-4:]:
            self.gs.get_action_transaction(nonce)

    @rule()
    def replace_shim(self) -> None:
        prev = self.current_shim
        self.shim_idx += 1
        self.current_shim = f"shim-{self.shim_idx}"
        self.seqs[self.current_shim] = 0
        _claim_shim(self.gs, self.current_shim, prev)

    @rule()
    def reset_slot(self) -> None:
        seq = self._next_seq(self.current_shim)
        _deliver_shim_post(self.gs, "/reset", {"_shim_instance": self.current_shim, "_source_seq": seq, "_source_lane": "story"})

    @rule(idx=st.integers(min_value=0, max_value=20))
    def drain_and_acknowledge(self, idx: int) -> None:
        if not self.known_nonces:
            return
        nonce = self.known_nonces[idx % len(self.known_nonces)]
        view = self.gs.get_action_transaction(nonce)
        if view is not None:
            self.gs.acknowledge_action_events(nonce, view.get("delivery_end", 0))

    @invariant()
    def transaction_invariants_hold(self) -> None:
        with self.gs._lock:
            active = self.gs._active_action_nonce
            if active is not None:
                rec_active = self.gs._act_transactions.get(active)
                assert rec_active is not None
                assert rec_active["reset_generation"] == self.gs.reset_generation
                if rec_active["transaction_state"] not in {"accepted", "applied"}:
                    assert not self.gs._transaction_holds_admission_locked(rec_active)

            compacted_nonces: set[str] = set()
            for nonce, rec in list(self.gs._act_transactions.items()):
                if rec.get("compacted"):
                    assert rec["events"] == [] and rec["drain_index"] == 0
                    compacted_nonces.add(nonce)
                if rec["transaction_state"] == "settled" and not rec.get("click_render_pending") and rec.get("operation") != "drag":
                    self.permanently_settled.add(nonce)

        for nonce in self.known_nonces:
            view = self.gs.get_action_transaction(nonce)
            assert view is not None
            assert not ACT_PROCESS_CLOCK_FIELDS.intersection(view)
            if nonce in compacted_nonces:
                assert view["events"] == [] and view["delivery_cursor"] == 0 and view["delivery_end"] == 0
            if nonce in self.permanently_settled:
                # A confirmed non-pending settled act only transitions to failed if a later native failure correction arrives, never back to accepted/applied
                assert view["transaction_state"] in {"settled", "failed"}


TestSlotTransactionsStateful = SlotTransactionStateMachine.TestCase
TestSlotTransactionsStateful.settings = settings(max_examples=40, stateful_step_count=25, deadline=None)


from argparse import Namespace
from contextlib import contextmanager
import copy
import email.message
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace as NS
from typing import Any
from urllib.parse import urlsplit
import pytest
from hypothesis import given, settings, strategies as st
from vnflight import (
    bridge as bridge_mod,
    cli,
    client as client_mod,
    format as fmt_mod,
    handlers,
    lib,
    mcp,
    process_ownership as proc_own,
    session_runtime,
)
from vnflight.act_settle import act_story_handback_hint
from vnflight.action_outcome import action_outcome
from vnflight.bridge import BridgeHandler, GameState, SlotManager, TransactionJournalError
from vnflight.client import BridgeClient, input_continuation_metadata
from vnflight.credentials import Credential, CredentialBinding, CredentialError, CredentialRole
from vnflight.durability import storage_error_text
from vnflight.format import (
    build_state_data,
    build_wait_data,
    format_pending_text,
    format_state_text,
    format_wait_text,
    presented_controls,
    set_text_interface,
    tool_ref,
)
from vnflight.handlers import (
    HandlerContext,
    _open_panel_note,
    _with_input_guidance,
    handle_recover_transport,
    handle_tool,
    render_tool_result_text,
)
from vnflight.lib import ClientState, ContinuationInvalidated, LAUNCH_FILE_NAME
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, shim_payload_error, transport_health
from inmem_bridge_helpers import _inmem_bridge_client


def test_tx7c_storage_error_text_formats_enospc_as_disk_full() -> None:
    # 1a. storage_error_text(ENOSPC) + backlog-full 503 preserves OS cause and logs once
    assert storage_error_text(OSError(errno.ENOSPC, "No space left on device")).startswith("disk full: ")


def test_tx7c_storage_inmem_bridge_oserror_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[str] = []
    monkeypatch.setattr("vnflight.bridge.diagnostic", lambda *a, **k: messages.append(str(a)))
    mgr, client, shim_call, _, _, _ = _inmem_bridge_client(tmp_path, "journal-enospc")
    gs = mgr.get(client.credential.binding.slot_id)
    assert gs is not None
    full_err = OSError(errno.ENOSPC, "No space left on device")
    gs._note_journal_attempt(False, item="events", error=full_err)
    monkeypatch.setattr(
        gs,
        "push_event",
        lambda *_a, **_k: (_ for _ in ()).throw(
            TransactionJournalError("Transaction journal is unavailable; event backlog is full")
        ),
    )
    for _ in range(3):
        status, _ = shim_call("POST", "event", {"type": "narration", "text": "x"})
        assert status == 503
        gs._note_journal_attempt(False, item="events", error=full_err)
    assert gs.transport_status()["journal"]["error"].startswith("disk full: ")
    assert sum("Journal" in row for row in messages) == 1
    gs._durability.close()

    # 1b. Claim journal failure keeps registration diagnostic (503 claim_effect_unavailable)
    mgr_c, client_c, shim_c, launch_c, inst_c, _ = _inmem_bridge_client(tmp_path, "claim-fail", claim=False)
    with monkeypatch.context() as mp:
        mp.setattr(
            GameState,
            "_load_transaction_journal",
            lambda _self: (_ for _ in ()).throw(TransactionJournalError("Unreadable owned journal")),
        )
        code, reply = shim_c(
            "POST",
            "/slots/assign",
            {
                "game_id": "claim-fail",
                "game_pid": os.getpid(),
                "launch_id": launch_c,
                "shim_instance": inst_c,
                "shim_protocol_version": SHIM_PROTOCOL_VERSION,
            },
        )
    assert code == 503 and reply.get("error_reason") == "claim_effect_unavailable", reply
    assert mgr_c._registration_rejections

    # 1c. ThreadedHTTPServer._retry_journals continues after TransactionJournalError / GenerationTransitionError / RuntimeError
    for err_name in ("TransactionJournalError", "GenerationTransitionError", "RuntimeError"):
        err_cls = RuntimeError if err_name == "RuntimeError" else getattr(bridge_mod, err_name)
        calls: list[str] = []
        logs: list[str] = []

        def _broken(ec=err_cls):
            calls.append("broken")
            raise ec("owned fault")

        def _free(ec=err_cls):
            calls.append("free")
            raise ec("owned free fault")

        loops = iter([False, False, False, True])
        srv = NS(
            _closed=NS(wait=lambda _d: next(loops), is_set=lambda: False),
            log=logs.append,
            slots=NS(
                _lock=threading.Lock(),
                slots={
                    1: NS(retry_journal=_broken, _note_journal_failure=lambda: calls.append("health failed")),
                    2: NS(retry_journal=lambda: calls.append("healthy")),
                },
                retry_terminal_frees=_free,
            ),
        )
        bridge_mod.ThreadedHTTPServer._retry_journals(srv)
        assert calls == ["broken", "health failed", "healthy", "free"] * 3
        assert len(logs) == 2 and all(err_name in row for row in logs)

    # 1d. handle_recover_transport non-retryable wording & unconfirmed screenshot omitting nonce
    report = {"state": "suspended", "retryable": False, "suspension_id": "s"}
    res_rec = handle_recover_transport(NS(client=NS(_get=lambda *_a, **_k: (200, report), _post=lambda *_a, **_k: None)), {"retry": True})
    assert res_rec["error"] == "Nothing was retried."
    assert "relaunch" in transport_health(report)["message"]


def test_tx7c_bridgeclient_screenshot_error_inmem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any) -> None:
    sc_client = BridgeClient("http://127.0.0.1:9")
    monkeypatch.setattr(
        sc_client,
        "command",
        lambda *_a, **_k: {
            "success": False,
            "acceptance_unknown": True,
            "reason": "command_result_timeout_after_submission",
            "error": "Command 'screenshot' was submitted ... using the same command_nonce.",
        },
    )
    assert sc_client.screenshot(timeout=1.0) is None
    assert "nonce" not in sc_client.last_screenshot_failure["error"]
    assert "take another screenshot" in sc_client.last_screenshot_failure["error"]

    # 1e. Refused Start is not a timeline boundary: preserves unread story & rescue ledger
    mgr_s, client_s, _, _, _, _ = _inmem_bridge_client(tmp_path, "refused-start")
    gs_s = mgr_s.get(client_s.credential.binding.slot_id)
    assert gs_s is not None
    try:
        gs_s.push_event({"type": "narration", "text": "Mid-run story."})
        gs_s.push_event({"type": "context", "context": "menu"})
        gs_s.push_event(
            {
                "type": "game_state",
                "interactions": [
                    {"id": "menu:Save", "source": "button", "type": "nav", "screen": "menu", "display_label": "Save", "index": 1},
                    {"id": "menu:Return", "source": "button", "type": "nav", "screen": "menu", "display_label": "Return", "index": 2},
                ],
                "screen_buttons": [
                    {"id": "menu:Save", "label": "Save", "screen": "menu", "actions": ["ShowMenu"]},
                    {"id": "menu:Return", "label": "Return", "screen": "menu", "actions": ["Return"]},
                ],
            }
        )
        ctx_s = HandlerContext(client_s)
        handle_tool(ctx_s, "wait", {"timeout": 1, "_min_wait": 0})
        held = [{"type": "narration", "text": "Unread story.", "_seq": 999}]
        client_s._prefetched_events = list(held)
        ctx_s.overlay.transcript_rescued_seqs.add(4242)
        ref_res = handle_tool(ctx_s, "act", {"target": "start", "wait": False})
        assert ref_res.get("ok") is False
        assert not gs_s.pending_commands
        assert client_s._prefetched_events == held
        assert ctx_s.overlay.transcript_rescued_seqs == {4242}
    finally:
        gs_s._durability.close()


@pytest.mark.parametrize("expire_by_clock", [True, False])
def test_tx_external_link_settlement_clears_active_nonce_and_bounds_trailing_story(expire_by_clock: bool) -> None:
    from host_spec_helpers import target_activation_scenario as scenario

    p = scenario()
    game = p.game
    try:
        p.admit()
        p.final(
            external_link_returned=True,
            urls=["https://example.invalid/"],
            opened=False,
            execution_applied=False,
            click_executed=False,
        )
        assert game.get_action_transaction("one")["transaction_state"] == "settled"
        assert game._active_action_nonce is None
        if expire_by_clock:
            game._last_settled_at -= game._ACTION_POST_SETTLE_GRACE + 1
        else:
            for i in range(game._ACTION_POST_SETTLE_MAX_EVENTS):
                p.event("narration", text=str(i))
        p.event("narration", text="Much later")
        row = game.transcript[-1]
        tx = game.get_action_transaction("one")
        assert game._active_action_nonce is None
        assert row["text"] == "Much later" and row.get("action_id") is None
        assert not any(e.get("text") == "Much later" for e in tx["events"])
    finally:
        game._durability.close()


def test_tx_external_link_settlement_preserves_distinct_active_action() -> None:
    from host_spec_helpers import target_activation_scenario as scenario

    p = scenario()
    game = p.game
    try:
        p.admit()
        game._active_action_nonce = "other-active"
        p.final(
            external_link_returned=True,
            urls=["https://example.invalid/"],
            opened=False,
            execution_applied=False,
            click_executed=False,
        )
        assert game.get_action_transaction("one")["transaction_state"] == "settled"
        assert game._active_action_nonce == "other-active"
    finally:
        game._durability.close()


from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import patch
import pytest
from hypothesis import given, settings, strategies as st
from vnflight import (
    archive_retention as retention,
    bridge as bridge_mod,
    cli,
    diagnostics as diag_mod,
    lib,
    log_retention,
    owned_notes,
    session_runtime,
)
from vnflight.action_outcome import action_verdict
from vnflight.bridge import GameState, SlotManager, _DeadlineSocketReader
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialError
from vnflight.format import build_wait_data, format_event
from vnflight.jsonl_store import JsonlStore
from vnflight.lib import ClientState, _launch_file_awaiting_claim, _load_config_with_error, cli_command_hint, generate_prompt
from vnflight.process_ownership import read_owned_process
from vnflight.reservations import Busy
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, reason_category
from inmem_bridge_helpers import _inmem_bridge_client


@settings(max_examples=35, deadline=None)
@given(
    rows=st.integers(0, 6),
    memory_limit=st.integers(1, 4),
    acknowledged=st.integers(0, 8),
    success=st.booleans(),
    retirement=st.sampled_from(["reset", "rollback"]),
)
def test_tx7d_late_confirmation_live_and_durable_prefix_property(
    rows: int, memory_limit: int, acknowledged: int, success: bool, retirement: str
) -> None:
    with TemporaryDirectory() as directory, ExitStack() as stack:
        gs = GameState(storage_dir=directory)
        gs.configure_identity(1, "synthetic-events", 0)
        stack.callback(gs._close_log)
        stack.callback(gs._durability.close)
        gs._MAX_ACT_TRANSACTION_EVENTS = memory_limit
        gs.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Go", "Stay"]})
        ok, _, _ = gs.submit_command_with_ack({"name": "act", "nonce": "late", "reset_generation": gs.reset_generation, "args": {"index": 1, "decision": gs.get_state()["decision"]}})
        assert ok and gs.consume_command()["nonce"] == "late"
        expected = []
        seq = 1
        for i in range(rows):
            seq += 1
            gs.push_event({"type": "narration", "text": str(i)})
            expected.append(("narration", seq))
        if retirement == "reset":
            assert gs.reset()
        else:
            seq += 1
            gs.push_event({"type": "game_resumed", "reason": "rollback"})
            expected.append(("game_resumed", seq))
            assert gs.consume_command() is None
        prefix = min(acknowledged, len(expected))
        assert gs.acknowledge_action_events("late", prefix) == "ok"
        compacted = prefix > 0 and prefix == len(expected)
        receipt = {"type": "command_result", "command": "act", "nonce": "late", "success": success, "_source_id": "receipt", "_source_seq": 1}
        gs.push_event(dict(receipt))
        seq += 1
        if not compacted:
            expected.append(("command_result", seq))
        gs.push_event(dict(receipt))
        live = gs.get_action_transaction("late")
        assert [(e["type"], e["_seq"]) for e in live["events"]] == expected[prefix:]
        assert live["success"] is success and live["outcome_unconfirmed"] is False
        restored = GameState(storage_dir=directory)
        restored.configure_identity(1, "synthetic-events", 0)
        stack.callback(restored._close_log)
        stack.callback(restored._durability.close)
        durable = restored.get_action_transaction("late")
        assert durable["events"] == live["events"] and durable["delivery_end"] == live["delivery_end"]


@settings(max_examples=35, deadline=None)
@given(steps=st.lists(st.sampled_from(["story", "reset", "queue_save"]), min_size=1, max_size=25), memory_limit=st.integers(1, 5))
def test_tx7d_reset_and_trim_sequence_gap_property(steps: list[str], memory_limit: int) -> None:
    with TemporaryDirectory() as directory, ExitStack() as stack:
        gs = GameState(storage_dir=directory)
        gs.configure_identity(1, "gap-model", 0)
        stack.callback(gs._close_log)
        stack.callback(gs._durability.close)
        gs._max_transcript = memory_limit
        counter, floor = 0, 1
        retained: list[int] = []
        queued = None
        for idx, op in enumerate(steps):
            if op == "story":
                gs.push_event({"type": "narration", "text": str(idx)})
                counter += 1
                retained.append(counter)
                if len(retained) > memory_limit:
                    floor = retained[-memory_limit - 1] + 1
                    retained = retained[-memory_limit:]
            elif op == "queue_save" and queued is None:
                queued = f"save-{idx}"
                assert gs.submit_command_with_ack({"name": "save", "nonce": queued, "args": {"slot": "1"}})[0]
            elif op == "reset":
                assert gs.reset()
                retained = []
                floor = counter + 1
                if queued is not None:
                    counter += 1
                    retained.append(counter)
                    queued = None
            snap = gs.get_state()
            assert snap["transcript_floor"] == floor and [e["_seq"] for e in snap["transcript"]] == retained


def test_tx7d_title_return_settle_grace_transient(tmp_path: Path) -> None:
    # 2a. Title return settle grace & transient JsonlStore.sync recovery
    for inferred in (False, True):
        for itype in ("choice", "nav"):
            with patch("vnflight.bridge.time.time", return_value=1000.0), patch("vnflight.bridge.time.monotonic", return_value=1000.0):
                gs_t = GameState(storage_dir=str(tmp_path / f"tr_{inferred}_{itype}"))
                gs_t.configure_identity(1, "tr", 0)
                try:
                    gs_t.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Go", "Stay"]})
                    gs_t.submit_command_with_ack({"name": "act", "nonce": "ending", "reset_generation": 0, "args": {"index": 1}})
                    gs_t.consume_command()
                    gs_t.push_event({"type": "command_result", "command": "act", "nonce": "ending", "success": True, "resolved_as": "choice"})
                    gs_t._act_transactions["ending"]["interaction_type"] = itype
                    gs_t.push_event({"type": "choice_resolved", "request_id": "menu", "index": 0})
                    if inferred:
                        gs_t.push_event({"type": "ending", "basis": "inferred", "adapter_declared": False})
                    gs_t.push_event({"type": "left_to_title"})
                    gs_t.push_event({"type": "game_state", "interactions": [{"kind": "button", "label": "Start"}]})
                    rec_t = gs_t._act_transactions["ending"]
                    assert rec_t["settle_observed"] is True
                    with patch("vnflight.bridge.time.monotonic", return_value=1000.74):
                        assert gs_t._transaction_holds_admission_locked(rec_t)
                    with patch("vnflight.bridge.time.monotonic", return_value=1000.76):
                        assert not gs_t._transaction_holds_admission_locked(rec_t)
                finally:
                    gs_t._close_log()
                    gs_t._durability.close()

    # 2b. Command replay window (safe absence, reset/restart/eviction expiry, retained nonce priority, invalid positions)
    def _env(g: GameState, nonce: str = "retry"):
        st_g = g.get_state()
        return {"name": "set", "args": {"setting": "owned", "value": 1}, "nonce": nonce, **{k: st_g[k] for k in ("instance_id", "reset_generation", "command_replay_epoch")}}

    g_rw = GameState(storage_dir=str(tmp_path / "rw_1"))
    try:
        cmd_rw = _env(g_rw)
        ok_rw, _, abs_rw = g_rw.observe_command_result(cmd_rw)
        assert (
            not ok_rw
            and abs_rw["reason"] == "command_not_received"
            and abs_rw["accepted"] is False
            and abs_rw["retry_safe"] is True
            and not abs_rw["mutation_may_have_applied"]
        )
        assert g_rw.submit_command_with_ack(cmd_rw)[0] and g_rw.submit_command_with_ack(cmd_rw)[0]
        ok_pend, _, pend_rw = g_rw.observe_command_result(cmd_rw)
        assert g_rw.pending_commands == [cmd_rw] and ok_pend is True and pend_rw["pending"] is True
        ok_unk, _, unk_out = g_rw.observe_command_result({"name": "set", "nonce": "unknown"})
        assert not ok_unk and unk_out["mutation_may_have_applied"] is True and unk_out["retry_safe"] is False
        for bad_pos in (-1, True, 0.5, 999):
            bad_cmd = dict(_env(g_rw, f"bad-{bad_pos}"), command_replay_epoch=bad_pos)
            assert g_rw.observe_command_result(bad_cmd)[2]["reason"] == "command_replay_window_expired"
    finally:
        g_rw._durability.close()


def test_tx7d_title_gamestate_env_close_reset(tmp_path: Path) -> None:
    def _env(g: GameState, nonce: str = "retry"):
        st_g = g.get_state()
        return {"name": "set", "args": {"setting": "owned", "value": 1}, "nonce": nonce, **{k: st_g[k] for k in ("instance_id", "reset_generation", "command_replay_epoch")}}

    for boundary in ("reset", "restart", "eviction"):
        rw_d = tmp_path / f"rw_b_{boundary}"
        g_b = GameState(storage_dir=str(rw_d))
        g_b._MAX_COMMAND_NONCES = g_b._MAX_COMMAND_RESULT_NONCES = 4
        cmd_b = _env(g_b)
        if boundary == "restart":
            g_b._durability.close()
            g_b = GameState(storage_dir=str(rw_d))
        elif boundary == "reset":
            g_b.reset()
        else:
            assert g_b.submit_command_with_ack(cmd_b)[0]
            g_b.push_event({"type": "command_result", "command": "set", "nonce": "retry", "success": True})
            for idx_e in range(10):
                cur_e = _env(g_b, f"other-{idx_e}")
                g_b.submit_command_with_ack(cur_e)
                g_b.push_event({"type": "command_result", "command": "set", "nonce": cur_e["nonce"], "success": True})
            g_b.transcript.clear()
        try:
            for op_b in (g_b.observe_command_result, g_b.submit_command_with_ack):
                ok_b, _, out_b = op_b(cmd_b)
                assert not ok_b and out_b["reason"] == "command_replay_window_expired" and out_b["mutation_may_have_applied"] is True
        finally:
            g_b._durability.close()


def test_tx7d_input_delivery_modal_supersession_and_bounds() -> None:
    # 2c. Input delivery bridge (modal block, lost redelivery, supersession edges, cancel/user, 256 bound, duplicate source, late resurrection guard)
    def _in_gs():
        g = GameState()
        g.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
        return g, {"type": "input", "request_id": "name", "text": "Alex", "instance_id": g.instance_id, "reset_generation": g.reset_generation}

    gi1, act1 = _in_gs()
    assert gi1.submit_action(act1)[0]
    deliv1 = gi1.consume_action("name")
    gi1.push_event({"type": "input_blocked", "request_id": "name", "input_nonce": "stale", "reason": "Dismiss KIT"})
    assert "blocked" not in gi1.get_input_result("name")
    gi1.push_event({"type": "input_blocked", "request_id": "name", "input_nonce": deliv1["input_nonce"], "reason": "Dismiss KIT"})
    assert gi1.get_input_result("name")["blocked"] == "Dismiss KIT" and gi1.consume_action("name") == deliv1
    gi1.push_event({"type": "input_resolved", "request_id": "name", "input_nonce": deliv1["input_nonce"], "success": True, "value": "ALEX", "resolved_by": "external"})
    res_in1 = gi1.get_input_result("name")
    assert res_in1["success"] and res_in1["submitted_text"] == "Alex" and res_in1["value"] == "ALEX" and gi1.consume_action("name") is None
    gi1._durability.close()

    for edge in ("reset", "game_started", "game_resumed", "replacement"):
        gi_e, act_e = _in_gs()
        gi_e.submit_action(act_e)
        d_e = gi_e.consume_action("name")
        if edge == "reset":
            gi_e.reset()
        elif edge == "replacement":
            gi_e.set_pending_request({"type": "input_request", "id": "next"})
        else:
            gi_e.push_event({"type": edge, "reason": "rollback"})
        assert gi_e.get_input_result("name")["status"] == "superseded"
        gi_e.push_event({"type": "input_resolved", "request_id": "name", "input_nonce": d_e["input_nonce"], "success": True, "value": "Alex", "resolved_by": "external"})
        assert gi_e.get_input_result("name")["status"] == "superseded"
        assert gi_e.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
        assert gi_e.consume_action("name") is None
        gi_e._durability.close()

    gi_b, act_b = _in_gs()
    assert not gi_b.submit_action(dict(act_b, instance_id="old"))[0] and not gi_b.submit_action(dict(act_b, reset_generation=-1))[0]
    for i_b in range(270):
        gi_b.set_pending_request({"type": "input_request", "id": str(i_b)})
        gi_b.push_event({"type": "input_resolved", "request_id": str(i_b), "success": True, "value": "x", "resolved_by": "user"})
    assert len(gi_b._input_results) == 256
    assert gi_b.get_input_result('0')['status'] == 'unknown'
    assert gi_b.get_input_result('269')['status'] == 'resolved'
    gi_b._durability.close()


def test_tx7d_dispatch_lease_release_navigation_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    # 2d. Dispatch lease release, navigation entry settle clock & late menu unwind, queued act/command expiry, request retention, retired verdict
    for kind_d in ("act", "save", "load", "advance"):
        for prev_p in (False, True):
            for ref_p in (False, True):
                gd = GameState()
                if kind_d == "act":
                    gd.set_pending_request({"type": "choice_request", "id": "m", "choices": ["A"]})
                    gd.submit_command_with_ack({"name": "act", "nonce": "owned", "reset_generation": 0, "args": {"index": 1}})
                    rec_d = gd._act_transactions["owned"]
                else:
                    gd.submit_command({"name": kind_d, "nonce": "owned", "instance_id": gd.instance_id, "reset_generation": 0, "args": {"slot": "1-owned"} if kind_d == "load" else {}})
                    rec_d = gd._recent_command_nonces["owned"]
                assert gd.consume_command()["nonce"] == "owned"
                if prev_p:
                    gd.release_undelivered_dispatch("owned", rec_d["reserved_at"])
                    assert gd.consume_command()["nonce"] == "owned"
                gd.release_undelivered_dispatch("owned", rec_d["reserved_at"], proved_not_delivered=ref_p)
                assert rec_d["dispatched"] is (prev_p or not ref_p)
                if kind_d == "act":
                    gd.reset()
                    res_d = gd.get_action_transaction("owned")
                    assert bool(res_d.get("outcome_unconfirmed")) is (prev_p or not ref_p)
                gd._durability.close()

    # Navigation entry finite settle clock + late native menu failure isolated from successor
    nav_clock = [1000.0]
    with monkeypatch.context() as mp:
        real_bt = bridge_mod.time
        install_clock(mp, NS(monotonic=lambda: nav_clock[0], time=real_bt.time, sleep=real_bt.sleep), BRIDGE_CLOCK_MODULES)
        gn = GameState()
        try:
            gn.set_pending_request({"type": "choice_request", "id": "parent", "choices": ["One", "Two"]})
            gn.push_event({"type": "game_state", "screen_buttons": [{"label": "Pointer checks", "index": 1}]})
            gn.submit_command_with_ack({"name": "act", "nonce": "open-child", "reset_generation": 0, "args": {"label": "Pointer checks"}})
            gn.consume_command()
            gn.push_event({"type": "command_result", "command": "act", "nonce": "open-child", "success": True, "execution_pending": True, "resolved_as": "button", "interaction_type": "other"})
            gn.push_event({"type": "choice_withdrawn", "request_id": "parent", "reason": "menu_not_current"})
            gn.push_event({"type": "command_result", "command": "act", "nonce": "open-child", "success": True, "execution_pending": False, "navigation_entered": True, "resolved_as": "button", "interaction_type": "other"})
            gn.push_event({"type": "screen_content", "screens": ["child"], "buttons": [{"label": "Icon", "index": 1}]})
            gn.push_event({"type": "game_state", "screen_buttons": [{"label": "Icon", "index": 1}]})
            nav_clock[0] += gn._ACTION_SETTLE_GRACE / 2
            assert gn.get_action_transaction("open-child")["transaction_state"] == "applied"
            nav_clock[0] += gn._ACTION_SETTLE_GRACE / 2 + 0.02
            v_nav = gn.get_action_transaction("open-child")
            assert v_nav["transaction_state"] == "settled"
            gn.acknowledge_action_events("open-child", v_nav["delivery_end"])
            gn.submit_command_with_ack({"name": "act", "nonce": "child-icon", "reset_generation": 0, "args": {"label": "Icon"}})
            gn.consume_command()
            gn.push_event({"type": "command_result", "command": "act", "nonce": "open-child", "success": False, "execution_pending": False, "error": "Late native unwind"})
            assert gn.get_action_transaction("open-child")["transaction_state"] == "failed"
            assert gn.get_action_transaction("child-icon")["transaction_state"] == "accepted" and gn._active_action_nonce == "child-icon"
        finally:
            gn._durability.close()

    # Queued act & generic command expiry behind receiptless save
    gq = GameState()
    try:
        gq.submit_command({"name": "save", "nonce": "sv", "args": {}})
        gq.consume_command()
        gq.submit_command_with_ack({"name": "act", "nonce": "a1", "reset_generation": 0, "args": {"label": "Stay"}, "decision_expires_at": time.time() + 600})
        gq.submit_command({"name": "advance", "nonce": "adv", "args": {}})
        gq._act_transactions["a1"]["decision_deadline"] = time.monotonic() - 1
        gq._recent_command_nonces["adv"]["queued_at"] -= GameState._QUEUED_COMMAND_MAX_AGE + 1
        gq._expire_stale_transactions_locked()
        assert gq._act_transactions["a1"]["reason"] == "decision_expired_before_dispatch"
        assert gq._act_transactions["a1"]["outcome_unconfirmed"] is False
        assert [c["nonce"] for c in gq.pending_commands] == ["sv"]
        adv_rec = [r for r in gq.transcript if r.get("nonce") == "adv"][-1]
        assert adv_rec["reason"] == "queue_expired_before_dispatch" and adv_rec["retry_safe"] is True
    finally:
        gq._durability.close()


def test_tx7d_request_retention_compact_memory_masked() -> None:
    # Request retention compact memory & masked secret omission & retired act verdict
    gr = GameState()
    gr._max_transcript = 16
    try:
        for idx_r in range(60):
            req_r = {"type": "choice_request", "id": f"r{idx_r}", "logical_request_id": f"l{idx_r}", "choices": ["Next"], "inventory": [{"name": f"i-{n}", "description": "x" * 200} for n in range(32)]}
            gr.set_pending_request(req_r)
            gr.push_event({"type": "choice_resolved", "request_id": req_r["id"], "index": 1, "label": "Next"})
        assert len(json.dumps(gr.requests_by_id)) < 25000
        assert gr.transcript_floor == 2 * 60 - 16 + 1 and gr.transcript[0]["_seq"] == gr.transcript_floor
        assert all("inventory" not in r["request"] and "choices" not in r["request"] for r in gr.requests_by_id.values())
        gr.set_pending_request({"type": "input_request", "id": "secret", "masked": True, "prompt": "PIN"})
        gr.set_pending_request({"type": "input_request", "id": "secret", "prompt": "PIN again"})
        assert gr.pending_request["masked"] is True
        assert gr.get_pending_request() == gr.pending_request
        gr.submit_action({"type": "input", "request_id": "secret", "text": "owned-secret", "attempt_id": "a" * 32, "instance_id": gr.instance_id, "reset_generation": 0})
        assert gr.get_pending_request() is None
        deliv_s = gr.consume_action("secret")
        gr.push_event({"type": "input_resolved", "request_id": "secret", "input_nonce": deliv_s["input_nonce"], "value": "owned-secret", "success": True})
        assert gr.get_pending_request() is None
        assert "owned-secret" not in json.dumps(gr.requests_by_id)
        # Unseen vs tracked load receipt identity & restored frame pending_request owner
        gr.push_event({"type": "command_result", "command": "load", "nonce": "unseen-load", "success": True, "restore_id": "rest-unseen"})
        assert gr._load_applied_receipts["rest-unseen"]["command_nonce"] == "unseen-load"
        gr.submit_command({"name": "load", "nonce": "seen-load", "instance_id": gr.instance_id, "reset_generation": gr.reset_generation, "args": {"slot": "1-2"}})
        gr.push_event({"type": "command_result", "command": "load", "nonce": "seen-load", "success": True, "restore_id": "rest-seen"})
        assert gr._load_applied_receipts["rest-seen"]["requested_slot"] == "1-2"
        gr.push_event({"type": "game_resumed", "reason": "load", "restore_id": "rest-seen", "command_nonce": "seen-load"})
        gr.push_event({
            "type": "load_ready",
            "restore_id": "rest-seen",
            "command_nonce": "seen-load",
            "screen_content": {"screens": ["choice"], "texts": ["T"], "main_menu": False, "buttons": []},
            "game_state": {},
            "pending_request": {"type": "choice_request", "id": "rest-req", "choices": ["Go"], "interaction_owner": "owner-rest", "timeline_serial": 9},
        })
        assert gr._shim_interaction_owner == "owner-rest" and gr._shim_timeline_serial == 9
        assert "choices" not in gr.requests_by_id["rest-req"]["request"]
    finally:
        gr._close_log()
        gr._durability.close()

    for reason_v, flag_v in (("click_render_unconfirmed", "observation_unconfirmed"), ("drag_render_unconfirmed", "observation_unconfirmed"), ("timeline_superseded", "outcome_unconfirmed")):
        row_v: dict[str, Any] = {"action_nonce": "a", "transaction_state": "failed", "pending": False, "reason": reason_v, "delivery": "sent", flag_v: True}
        assert (action_verdict(row_v).kind, action_verdict(row_v).recovery) == ("unconfirmed", "state")
        row_v.update(transaction_state="applied", pending=True)
        assert action_verdict(row_v).recovery == "wait"
    rec_row = {"action_nonce": "a", "transaction_state": "accepted", "dispatched": True, "reset_generation": 1}
    GameState._apply_recovered_generation(rec_row, 2)
    assert action_verdict(rec_row).recovery == "state" and reason_category(rec_row["reason"]) is not None


def test_tx7d_obsolete_poll_refusal_and_locked_pending_command_view() -> None:
    # Obsolete poll refusal cannot retract a newer dispatch lease.
    state_lease = GameState()
    try:
        state_lease.set_pending_request({"type": "choice_request", "id": "m", "choices": ["A"]})
        state_lease.submit_command_with_ack({"name": "act", "nonce": "owned", "reset_generation": 0, "args": {"index": 1}})
        state_lease.consume_command()
        old_lease = state_lease._act_transactions["owned"]["reserved_at"]
        state_lease.release_undelivered_dispatch("owned", old_lease)
        state_lease.consume_command()
        state_lease.release_undelivered_dispatch("owned", old_lease, proved_not_delivered=True)
        assert state_lease._act_transactions["owned"]["dispatched"] is True
    finally:
        state_lease._durability.close()

    # GameState.pending_command acquires the slot lock so concurrent readers do not observe mid-mutation queue state.
    state_lock = GameState()
    try:
        real_lock = state_lock._lock
        reader_attempted_or_finished = threading.Event()
        reader_finished = threading.Event()
        worker_ref: list[threading.Thread | None] = [None]
        result: list[Any] = []

        class _NotifyingLock:
            def __enter__(self):
                if threading.current_thread() is worker_ref[0]:
                    reader_attempted_or_finished.set()
                return real_lock.__enter__()

            def __exit__(self, exc_type, exc, tb):
                return real_lock.__exit__(exc_type, exc, tb)

            def __getattr__(self, name: str):
                return getattr(real_lock, name)

        state_lock._lock = _NotifyingLock()  # type: ignore[assignment]

        def read_pending() -> None:
            try:
                result.append(state_lock.pending_command)
            finally:
                reader_finished.set()
                reader_attempted_or_finished.set()

        with real_lock:
            state_lock.pending_commands.append({"name": "save"})
            worker = threading.Thread(target=read_pending)
            worker_ref[0] = worker
            worker.start()
            assert reader_attempted_or_finished.wait(2.0)
            state_lock.pending_commands.clear()
        assert reader_finished.wait(2.0)
        worker.join(2.0)
        assert not worker.is_alive()
        assert result == [None]
    finally:
        state_lock._durability.close()


def test_tx_caller_seam_distinct_active_nonce_preservation() -> None:
    """Caller-seam guards on GameState preserve a distinct newer _active_action_nonce."""
    gs = GameState()
    try:
        click_rec = {"action_nonce": "old-click", "transaction_state": "applied", "click_executed": True}
        gs._active_action_nonce = "old-click"
        gs._fail_click_observation_locked(dict(click_rec), "slot_reset")
        assert gs._active_action_nonce is None
        gs._active_action_nonce = "newer-act"
        gs._fail_click_observation_locked(dict(click_rec), "slot_reset")
        assert gs._active_action_nonce == "newer-act"

        drag_rec = {"action_nonce": "old-drag", "operation": "drag", "transaction_state": "applied", "drag_applied": True}
        gs._active_action_nonce = "old-drag"
        gs._fail_drag_observation_locked(dict(drag_rec), "slot_reset")
        assert gs._active_action_nonce is None
        gs._active_action_nonce = "newer-act"
        gs._fail_drag_observation_locked(dict(drag_rec), "slot_reset")
        assert gs._active_action_nonce == "newer-act"

        d_rec1 = {"action_nonce": "drag-1", "operation": "drag", "transaction_state": "accepted", "events": []}
        gs._active_action_nonce = "drag-1"
        gs._apply_drag_result_locked(d_rec1, {"type": "command_result", "command": "drag", "nonce": "drag-1", "success": False, "error": "blocked"})
        assert d_rec1["transaction_state"] == "failed" and gs._active_action_nonce is None
        d_rec2 = {"action_nonce": "drag-2", "operation": "drag", "transaction_state": "accepted", "events": []}
        gs._active_action_nonce = "newer-act"
        gs._apply_drag_result_locked(d_rec2, {"type": "command_result", "command": "drag", "nonce": "drag-2", "success": False, "error": "blocked"})
        assert d_rec2["transaction_state"] == "failed" and gs._active_action_nonce == "newer-act"

        now_m = time.monotonic()
        c_to1 = {"action_nonce": "to-1", "operation": "drag", "transaction_state": "applied", "applied_elapsed_at": now_m - 100.0}
        gs._active_action_nonce = "to-1"
        assert gs._finalize_transaction_if_quiet_locked(c_to1) is True and gs._active_action_nonce is None
        c_to2 = {"action_nonce": "to-2", "operation": "drag", "transaction_state": "applied", "applied_elapsed_at": now_m - 100.0}
        gs._active_action_nonce = "newer-act"
        assert gs._finalize_transaction_if_quiet_locked(c_to2) is True and gs._active_action_nonce == "newer-act"

        s_ap1 = {"action_nonce": "s-1", "transaction_state": "applied"}
        gs._active_action_nonce = "s-1"
        gs._settle_transaction_locked(s_ap1)
        assert s_ap1["transaction_state"] == "settled" and gs._active_action_nonce is None
        s_ap2 = {"action_nonce": "s-2", "transaction_state": "applied"}
        gs._active_action_nonce = "newer-act"
        gs._settle_transaction_locked(s_ap2)
        assert s_ap2["transaction_state"] == "settled" and gs._active_action_nonce == "newer-act"
        s_df1 = {"action_nonce": "sd-1", "operation": "drag", "transaction_state": "applied", "drag_render_pending": True}
        gs._active_action_nonce = "sd-1"
        gs._settle_transaction_locked(s_df1)
        assert s_df1["transaction_state"] == "failed" and gs._active_action_nonce is None
        s_df2 = {"action_nonce": "sd-2", "operation": "drag", "transaction_state": "applied", "drag_render_pending": True}
        gs._active_action_nonce = "newer-act"
        gs._settle_transaction_locked(s_df2)
        assert s_df2["transaction_state"] == "failed" and gs._active_action_nonce == "newer-act"
    finally:
        gs._durability.close()


def test_tx_caller_seam_native_input_rewind_deepcopy_and_backlog_overflow() -> None:
    from vnflight.bridge import TransactionJournalError

    gs = GameState()
    try:
        for ev_in in (
            {"type": "input_resolved", "request_id": "nin1", "success": True, "value": "UserTyped", "resolved_by": "user"},
            {"type": "input_resolved", "request_id": "nin2", "success": False, "error": "Cancelled"},
        ):
            rid = ev_in["request_id"]
            gs.set_pending_request({"type": "input_request", "id": rid, "prompt": "Name?"})
            gs.submit_action({"type": "input", "request_id": rid, "text": "Agent", "instance_id": gs.instance_id, "reset_generation": gs.reset_generation})
            gs.consume_action(rid)
            gs.push_event(ev_in)
            assert gs.get_input_result(rid)["status"] in ("resolved", "cancelled")

        assert gs._record_transaction_event_locked({"type": "screen_content"}) == (None, False)
        assert gs.rewind_landing("missing") is None
        gs.push_event({"type": "command_result", "command": "rewind", "nonce": "rw-sup", "success": True})
        assert gs._rewind_awaiting == "rw-sup"
        gs.push_event({"type": "left_to_title", "reason": "menu"})
        assert gs._rewind_awaiting is None
        assert gs.rewind_landing("rw-sup") == {"abandoned": True}
        gs._rewind_landings["rw-1"] = {"lines": ["Saved line"], "holding": True}
        copied_landing = gs.rewind_landing("rw-1")
        assert copied_landing == {"lines": ["Saved line"], "holding": True}
        copied_landing["lines"].append("Mutated")
        assert gs._rewind_landings["rw-1"]["lines"] == ["Saved line"]

        gs._transaction_event_backlog = [("a", {})] * gs._MAX_TRANSACTION_EVENT_BACKLOG
        orig_flush = gs._flush_transaction_events
        gs._flush_transaction_events = lambda: False
        try:
            with pytest.raises(TransactionJournalError, match="event backlog is full"):
                gs._push_event_serialized({"type": "narration", "text": "overflow"})
            gs._flush_transaction_events = lambda: (gs._transaction_event_backlog.clear(), True)[1]
            assert gs._push_event_serialized({"type": "narration", "text": "flushed"}) is not None
        finally:
            gs._flush_transaction_events = orig_flush
            gs._transaction_event_backlog.clear()
    finally:
        gs._durability.close()


def test_tx_caller_seam_apply_act_receipt_decision_application() -> None:
    gs = GameState()
    try:
        gs.current_game_state = {"interaction_serial": 42, "interactions": []}
        gs.pending_commands = [
            {"name": "act", "nonce": "n-live"},
            {"name": "save", "nonce": "n-live"},
            {"name": "act", "nonce": "n-keep"},
        ]
        rec_pending = {
            "action_nonce": "n-live",
            "action_id": 21,
            "transaction_state": "accepted",
            "dispatched": True,
            "execution_pending": True,
            "initial_request_id": "req-story",
        }
        gs._act_transactions["n-live"] = rec_pending
        gs._active_action_nonce = "n-live"
        gs.pending_request = {"type": "choice_request", "id": "req-story", "choices": [{"text": "Go"}]}
        gs.requests_by_id["req-story"] = {"request": gs.pending_request}
        ev_live = {
            "type": "command_result",
            "command": "act",
            "nonce": "n-live",
            "success": True,
            "execution_pending": False,
            "resolved_as": "button",
            "story_entry": True,
        }
        snap_live = gs._apply_act_receipt_locked(rec_pending, ev_live, late=False)
        assert gs.pending_commands == [{"name": "save", "nonce": "n-live"}, {"name": "act", "nonce": "n-keep"}]
        assert snap_live["initial_interaction_serial"] == 42
        assert "action_id" not in ev_live
        assert gs.pending_request is None

        rec_ext = {"action_nonce": "n-ext", "action_id": 22, "transaction_state": "accepted", "dispatched": True}
        gs._act_transactions["n-ext"] = rec_ext
        gs._active_action_nonce = "n-ext"
        gs._apply_act_receipt_locked(
            rec_ext,
            {"type": "command_result", "command": "act", "nonce": "n-ext", "success": True, "external_link_returned": True, "opened": False},
            late=False,
        )
        assert gs._active_action_nonce is None
        assert gs._last_settled_action_nonce == "n-ext"

        rec_late = {"action_nonce": "n-late", "action_id": 23, "transaction_state": "accepted", "dispatched": True, "execution_pending": True}
        gs._act_transactions["n-late"] = rec_late
        ev_late = {"type": "command_result", "command": "act", "nonce": "n-late", "success": True}
        snap_late = gs._apply_act_receipt_locked(rec_late, ev_late, late=True)
        assert ev_late["action_id"] == 23
        assert "initial_interaction_serial" not in snap_late
    finally:
        gs._durability.close()


def _slot_act_receipt(tmp_path: Path, **event: Any) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, "g", 1234)
        state.push_event({"type": "game_started"})
        choices = [{"label": "A", "index": 1}, {"label": "B", "index": 2}]
        state.set_pending_request({"type": "choice_request", "id": "r1", "choices": choices, "full_items": choices})
        ok, _, ack = state.submit_command_with_ack({"name": "act", "nonce": "n1", "reset_generation": state.reset_generation, "args": {"index": 1}})
        assert ok, ack
        assert state.consume_command()["nonce"] == "n1"
        state.push_event(dict({"type": "command_result", "command": "act", "nonce": "n1", "success": False}, **event))
        tx = state.get_action_transaction("n1")
        return dict(tx, transaction=tx)
    finally:
        state._durability.close()


def test_tx_delivery_lifecycle_hover_unconfirmed_and_single_terminal_owner(tmp_path: Path) -> None:
    import ast as _ast
    from vnflight import handlers, mcp
    from vnflight.action_outcome import action_not_executed, action_outcome, action_verdict, mcp_tool_failed, outcome_evidence

    gs = GameState(storage_dir=str(tmp_path / "dl"))
    try:
        gs.configure_identity(1, "g", 1234)
        gs.push_event({"type": "game_started"})
        choices = [{"label": "A", "index": 1}, {"label": "B", "index": 2}]
        gs.set_pending_request({"type": "choice_request", "id": "r1", "choices": choices, "full_items": choices})
        ok_bad, _, ack_bad = gs.submit_command_with_ack({"name": "act", "nonce": "nb", "reset_generation": gs.reset_generation + 7, "args": {"index": 1}})
        assert not ok_bad and ack_bad["reason"] == "stale_generation" and ack_bad["delivery"] == "not_sent"
        ok1, _, ack1 = gs.submit_command_with_ack({"name": "act", "nonce": "n1", "reset_generation": gs.reset_generation, "args": {"index": 1}})
        assert ok1 and ack1["delivery"] == "queued"
        assert gs.consume_command()["nonce"] == "n1" and gs.get_action_transaction("n1")["delivery"] == "unknown"
        gs.push_event({"type": "command_result", "command": "act", "nonce": "n1", "success": False, "execution_applied": False, "error": "no such row"})
        failed = gs.get_action_transaction("n1")
        assert (failed["transaction_state"], failed["delivery"]) == ("failed", "sent")
        assert action_verdict(dict(failed, transaction=failed)).kind == "refused"

        gs.submit_command_with_ack({"name": "save", "nonce": "s1", "args": {"slot": "x"}})
        gs.submit_command_with_ack({"name": "act", "nonce": "n2", "reset_generation": gs.reset_generation, "args": {"index": 1}})
        gs.consume_command()
        with gs._lock:
            gs._begin_restoration_locked({"restore_id": "load-1", "command_nonce": None, "_seq": 1})
        rec_ld = gs.get_action_transaction("n2")
        assert (rec_ld["transaction_state"], rec_ld["delivery"], rec_ld["execution_applied"]) == ("failed", "not_sent", False)
    finally:
        gs._durability.close()

    setup_rec = _slot_act_receipt(tmp_path / "setup", error="Choice setup failed: x", execution_applied=True, outcome_unconfirmed=True, mutation_may_have_applied=True, retry_safe=False)
    assert setup_rec["outcome_unconfirmed"] is True and setup_rec["mutation_may_have_applied"] is True and action_outcome(setup_rec) == "unconfirmed"

    hov_tx = {"action_nonce": "n1", "transaction_state": "failed", "delivery": "sent", "execution_applied": True, "target_hovered": True, "click_executed": False, "mutation_may_have_applied": True, "retry_safe": False, "reason": "focus_geometry_unavailable", "error": "hover effects may have run"}
    out_h = {"ok": True, "success": True, "action_nonce": "n1", "transaction_state": "accepted"}
    handlers._apply_transaction_to_output(out_h, hov_tx)
    vd_h = action_verdict(out_h)
    assert out_h["mutation_may_have_applied"] is True and (vd_h.kind, vd_h.exit_code, vd_h.recovery) == ("unconfirmed", 3, "state") and not mcp_tool_failed("act", out_h)
    real_hov = _slot_act_receipt(tmp_path / "hov", error="Target activation changed", reason="target_activation_changed", target_hovered=True, click_executed=False, execution_applied=True, mutation_may_have_applied=True, retry_safe=False)
    assert action_verdict(real_hov).kind == "unconfirmed" and not handlers._act_receipt_did_not_run(real_hov["transaction"])
    for idx_f, ev_f in enumerate(({"click_executed": True}, {"reason": "click_not_taken"})):
        assert action_verdict(_slot_act_receipt(tmp_path / f"fail-{idx_f}", error="Native action failed", **ev_f)).kind == "failed"

    ev_view = outcome_evidence({"delivery": "unknown", "reason": "old", "transaction_state": "accepted", "transaction": {"delivery": "sent", "reason": "new", "transaction_state": "failed", "execution_applied": False}})
    assert (ev_view.delivery, ev_view.reason, ev_view.state, ev_view.applied) == ("sent", "new", "failed", False)
    assert outcome_evidence({"execution_applied": False, "transaction": {"execution_applied": True}}).applied is True
    assert outcome_evidence({"execution_applied": False, "target_hovered": True}).applied is True
    assert outcome_evidence({}).applied is None
    assert action_verdict({"transaction_state": "failed", "reason": "stale_surface", "action_nonce": "n1", "ok": False}).kind == "refused"
    assert handlers._act_retryable_refusal({"transaction_state": "failed", "reason": "stale_surface", "action_nonce": "n1", "ok": False}) is None

    tree = _ast.parse(Path(bridge_mod.__file__).read_text(encoding="utf-8"))
    allowed = {"_retire_act_locked", "_apply_recovered_generation", "_seal_transactions_locked"}
    offenders = []
    for fn_node in _ast.walk(tree):
        if isinstance(fn_node, _ast.FunctionDef) and fn_node.name not in allowed:
            for sub in _ast.walk(fn_node):
                vals = []
                if isinstance(sub, _ast.Assign):
                    vals = [sub.value for t in sub.targets if isinstance(t, _ast.Subscript) and isinstance(t.slice, _ast.Constant) and t.slice.value == "transaction_state"]
                elif isinstance(sub, _ast.Call) and isinstance(sub.func, _ast.Attribute) and sub.func.attr == "update":
                    vals = [kw.value for kw in sub.keywords if kw.arg == "transaction_state"]
                for v in vals:
                    brs = [v.body, v.orelse] if isinstance(v, _ast.IfExp) else [v]
                    if not all(isinstance(b, _ast.Constant) and b.value in ("accepted", "applied") for b in brs):
                        offenders.append(f"{fn_node.name}:{sub.lineno}")
    assert offenders == []


def test_tx_non_action_executed_act_receipt() -> None:
    from vnflight import handlers, shim_schema
    from vnflight.action_outcome import action_not_executed, action_verdict

    receipts = [
        ({"transaction_state": "failed", "delivery": "sent", "execution_applied": False, "reason": "stale_surface"}, True),
        ({"transaction_state": "failed", "delivery": "sent", "execution_applied": False, "reason": "menu_not_current"}, True),
        ({"transaction_state": "failed", "delivery": "not_sent", "reason": "admission_revoked_before_dispatch"}, True),
        ({"transaction_state": "failed", "reason": "decision_expired_before_dispatch"}, True),
        ({"transaction_state": "failed", "reason": "timeline_superseded", "outcome_unconfirmed": False}, True),
        ({"transaction_state": "rejected", "reason": "action_in_flight"}, True),
        ({"transaction_state": "failed", "reason": "timeline_superseded"}, False),
        ({"transaction_state": "failed", "delivery": "sent", "error": "Native action failed"}, False),
        ({"transaction_state": "failed", "delivery": "sent", "execution_applied": True}, False),
        ({"transaction_state": "failed", "delivery": "sent", "execution_applied": False, "target_hovered": True}, False),
        ({"transaction_state": "failed", "execution_applied": False, "mutation_may_have_applied": True}, False),
        ({"transaction_state": "failed", "execution_applied": False, "outcome_unconfirmed": True}, False),
    ]
    for rec, not_exec in receipts:
        res = dict(rec, transaction=dict(rec), action_nonce="n1", ok=False, success=False)
        assert action_not_executed(res) is not_exec and handlers._act_receipt_did_not_run(rec) is not_exec
        assert (action_verdict(res).kind == "refused") is not_exec
        if rec.get("reason") == "stale_surface" and rec.get("delivery") == "sent":
            assert handlers._act_retryable_refusal(res) == "stale_surface"


def test_tx_non_resolve_path_read_text() -> None:
    import ast as _ast
    import re
    from vnflight import handlers, shim_schema
    from vnflight.shim_schema import ACTION_REASON_CATEGORIES, BRIDGE_ERROR_RULES, reason_category

    root_dir = Path(shim_schema.__file__).resolve().parents[2]
    src_dir = root_dir / "src" / "vnflight"
    rpy_txt = (root_dir / "vnflight.rpy").read_text(encoding="utf-8")
    rsn_re = r"""u?["']([a-z][a-z0-9_]*)["'](?!\s*\+)"""
    shim_pats = (
        r"""\breason\s*=\s*""" + rsn_re,
        r"""["']reason["']\s*:\s*""" + rsn_re,
        r"""\[["']reason["']\]\s*=\s*""" + rsn_re,
        r"""setdefault\(\s*["']reason["']\s*,\s*""" + rsn_re,
        r"""_vnf_refusal\(\s*""" + rsn_re,
        r"""\b(?:blocked|refused|_adapter_failure|_adapter_failure_unchecked|fail_and_reoffer|_vnf_drag_retire|_vnf_drag_containment_failed|_vnf_abandon_click_render)\(\s*""" + rsn_re,
        r"""\b(?:_vnf_drag_finish|_vnf_finish_quit)\([^,()]*,\s*""" + rsn_re,
        r"""\breason\s*=\s*u?["'][a-z0-9_]+["']\s+if\s+[^\n]+?\s+else\s+""" + rsn_re,
    )
    found_shim = {}
    for pat in shim_pats:
        for m in re.finditer(pat, rpy_txt):
            found_shim.setdefault(m.group(1), rpy_txt.count("\n", 0, m.start()) + 1)
    assert not {r: ln for r, ln in found_shim.items() if r not in ACTION_REASON_CATEGORIES}
    for must_r in ("click_outcome_unconfirmed", "native_click_not_completed", "delivery_unconfirmed", "stale_surface", "menu_not_current"):
        assert must_r in found_shim
    assert "choice_" not in found_shim

    host_srcs = {p.name: p.read_text(encoding="utf-8") for p in sorted(src_dir.glob("*.py"))}
    cmp_re = re.compile(r"""(?:\.get\(\s*["']reason["'][^()]*\)|\[["']reason["']\]|\breason\b)\s*(?:==|!=|not\s+in|in)\s*(\{[^{}]*\}|\([^()]*\)|\[[^\[\]]*\]|["'][a-z0-9_]+["'])""")
    compared: dict[str, list[str]] = {}
    from module_groups import CLI_FILENAMES, FORMAT_FILENAMES, HANDLER_FILENAMES
    for nm in ("action_outcome.py", *HANDLER_FILENAMES, *CLI_FILENAMES, "mcp.py", *FORMAT_FILENAMES):
        for m in cmp_re.finditer(host_srcs[nm]):
            for r in re.findall(r"""["']([a-z][a-z0-9_]*)["']""", m.group(1)):
                compared.setdefault(r, []).append(f"{nm}:{host_srcs[nm].count(chr(10), 0, m.start()) + 1}")
    emit_pats = (
        r"""\breason\s*=\s*["']([a-z][a-z0-9_]*)["']""",
        r"""["']reason["']\s*:\s*["']([a-z][a-z0-9_]*)["']""",
        r"""\[["']reason["']\]\s*=\s*["']([a-z][a-z0-9_]*)["']""",
        r"""_respond_error\(\s*\d+\s*,\s*["']([a-z][a-z0-9_]*)["']""",
        r"""\b(?:reject_load|refuse|refusal|unavailable)\(\s*["']([a-z][a-z0-9_]*)["']""",
        r"""\breason["']?\s*[,:=][^\n]*?\bor\s+["']([a-z][a-z0-9_]*)["']""",
        r"""\breason\s*=\s*["']([a-z][a-z0-9_]*)["']\s+if\s""",
        r"""\breason["']?\s*[:=]\s*["'][a-z0-9_]+["']\s+if\s+[^\n]+?\s+else\s+["']([a-z][a-z0-9_]*)["']""",
        r"""["']error["']\s*:\s*["']([a-z][a-z0-9_]*)["']""",
    )
    emitted = {r for txt in host_srcs.values() for pat in emit_pats for r in re.findall(pat, txt)}
    assert not {r: w for r, w in compared.items() if r not in ACTION_REASON_CATEGORIES and r not in BRIDGE_ERROR_RULES and r not in emitted}

    sc_tree = _ast.parse(host_srcs["shim_schema.py"])
    seen_keys = [
        elt.value
        for node in _ast.walk(sc_tree)
        if isinstance(node, _ast.Assign) and any(getattr(t, "id", None) == "ACTION_REASON_CATEGORIES" for t in node.targets)
        for sub in _ast.walk(node.value)
        if isinstance(sub, _ast.Tuple)
        for elt in sub.elts
        if isinstance(elt, _ast.Constant) and isinstance(elt.value, str)
    ]
    assert seen_keys and len(seen_keys) == len(set(seen_keys))
    assert set(ACTION_REASON_CATEGORIES.values()) == {"not_dispatched", "refused", "failed", "unconfirmed", "diagnostic"}
    assert reason_category("stale_surface") == "not_dispatched" and reason_category(None) is None
    h_body = "\n".join(host_srcs[k] for k in HANDLER_FILENAMES)
    h_body = h_body.replace(h_body[h_body.index("_ACT_TARGET_MISSING_PROSE = {") : h_body.index("def _act_failure_reason_is(")], "")
    for prose in ('No interaction matching" in', 'No active choice request" in', 'unknown command" in'):
        assert prose not in h_body


def test_tx_lazy_settle_grace_and_trailing_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from host_spec_helpers import Clock, submit_lease_command as submit

    for kind in ("request", "outcome"):
        clk = Clock(0)
        with monkeypatch.context() as mp:
            install_clock(mp, clk, BRIDGE_CLOCK_MODULES)
            st1 = GameState()
            try:
                submit(st1, nonce="first")
                assert st1.consume_command()["nonce"] == "first"
                st1.push_event({"type": "command_result", "command": "act", "nonce": "first", "success": True, "resolved_as": "choice", "label": "Go"})
                if kind == "request":
                    st1.set_pending_request({"type": "choice_request", "id": "next", "choices": ["On"]})
                else:
                    st1.push_event({"type": "narration", "text": "Outcome line"})
                clk.advance(120.0)
                st1.push_event({"type": "stats_update", "stats": {"Food": "hungry"}})
                st1.push_event({"type": "narration", "text": "Unrelated later line"})
                rec1 = st1._act_transactions["first"]
                assert rec1["transaction_state"] == "settled"
                assert [e.get("action_id") for e in st1.transcript if e.get("type") == "stats_update" or e.get("text") == "Unrelated later line"] == [None, None]
            finally:
                st1._durability.close()

            clk2 = Clock(0)
            install_clock(mp, clk2, BRIDGE_CLOCK_MODULES)
            st2 = GameState()
            try:
                submit(st2, nonce="first")
                st2.consume_command()
                st2.push_event({"type": "command_result", "command": "act", "nonce": "first", "success": True, "resolved_as": "choice", "label": "Go"})
                rec2 = st2._act_transactions["first"]
                if kind == "request":
                    st2.set_pending_request({"type": "choice_request", "id": "next", "choices": ["On"]})
                else:
                    st2.push_event({"type": "narration", "text": "Outcome line"})
                clk2.advance(st2._transaction_settle_grace(rec2) + st2._ACTION_POST_SETTLE_GRACE - 1.0)
                st2.push_event({"type": "narration", "text": "Trailing line"})
                assert [e for e in st2.transcript if e.get("text") == "Trailing line"][0].get("action_id") == rec2["action_id"]
                clk2.advance(1.5)
                st2.push_event({"type": "narration", "text": "After window"})
                assert [e for e in st2.transcript if e.get("text") == "After window"][0].get("action_id") is None
            finally:
                st2._durability.close()


def test_tx_out_of_order_progress_and_closed_stream_admission(
    tmp_path: Path, simulated_host_time: Any
) -> None:
    from vnflight.action_outcome import outcome_evidence

    assert outcome_evidence({"execution_applied": True}).applied is True
    assert outcome_evidence({"execution_applied": False, "click_executed": True}).applied is True
    assert outcome_evidence({"execution_applied": False}).applied is False
    gs_ord = GameState()
    try:
        for seq_s, kind_s, extra_s in (
            (1, "game_state", {"stats": {"hp": 1}, "inventory": [], "context": "gameplay"}),
            (6, "narration", {"text": "Reward"}),
            (4, "stats_update", {"stats": {"hp": 8}}),
            (5, "inventory_update", {"inventory": [{"name": "Coin"}]}),
            (2, "stats_update", {"stats": {"hp": 2}}),
            (3, "inventory_update", {"inventory": []}),
        ):
            gs_ord.push_event(dict(type=kind_s, _source_seq=seq_s, _source_id="shim", **extra_s))
        assert gs_ord.get_state()["inventory"]["current"] == [{"name": "Coin"}]
        gs_ord.push_event({"type": "left_to_title", "_source_seq": 7, "_source_id": "shim"})
        frz = gs_ord.get_state()["game_state"]
        assert frz["stats"] == {"hp": 8} and frz["inventory"] == [{"name": "Coin"}]
    finally:
        gs_ord._durability.close()

    gs_inv = GameState()
    try:
        for ev_i in ({"type": "game_started"}, {"type": "gameplay_confirmed"}, {"type": "narration", "text": "Play"}, {"type": "inventory_update", "inventory": [{"name": "key"}], "baseline": True}):
            gs_inv.push_event(ev_i)
        v1 = gs_inv.get_state()["inventory"]["version"]
        gs_inv.push_event({"type": "inventory_update", "inventory": [{"name": "key"}, {"name": "map"}], "changed": [{"name": "map"}], "removed": []})
        assert gs_inv.get_state()["inventory"]["current"] == [{"name": "key"}, {"name": "map"}]
        gs_inv.push_event({"type": "game_resumed", "reason": "rollback"})
        gs_inv.push_event({"type": "game_state", "inventory": [{"name": "key"}], "stats": {}})
        inv2 = gs_inv.get_state()["inventory"]
        assert inv2["current"] == [{"name": "key"}] and inv2["version"] > v1
    finally:
        gs_inv._durability.close()

    for closing in ("process_exiting", "process_gone"):
        mgr_c, cl_c, _, _, _, _ = _inmem_bridge_client(tmp_path, f"closed-{closing}")
        gs_c = mgr_c.get(cl_c.credential.binding.slot_id)
        assert gs_c is not None
        try:
            gs_c.push_event({"type": "narration", "text": "last line"})
            cl_c.state()
            admitted = {"name": "advance", "nonce": "early", "instance_id": gs_c.instance_id, "reset_generation": gs_c.reset_generation}
            act_adm = {"name": "act", "nonce": "first-act", "reset_generation": gs_c.reset_generation, "args": {"index": 1}}
            gs_c.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["A", "B"]})
            assert gs_c.submit_command_with_ack(dict(admitted))[0] and gs_c.submit_command_with_ack(dict(act_adm))[0]
            in_adm = {"type": "input", "request_id": "in-early", "text": "ok", "attempt_id": "a" * 32, "instance_id": gs_c.instance_id, "reset_generation": gs_c.reset_generation}
            gs_c.set_pending_request({"type": "input_request", "id": "in-early", "prompt": "P?"})
            assert gs_c.submit_action(dict(in_adm))[0]
            gs_c.push_event({"type": closing})
            for cmd_nm in ("advance", "back", "replay"):
                res_cmd = cl_c.command(cmd_nm, _deadline=simulated_host_time.monotonic() + 1)
                assert not res_cmd.get("ok") and not res_cmd.get("acceptance_unknown") and res_cmd.get("reason") == "stream_closed"
            assert not gs_c.submit_command_with_ack({"name": "act", "nonce": "late-act", "reset_generation": gs_c.reset_generation, "args": {"index": 0}})[2]["reason"] != "stream_closed"
            assert not gs_c.submit_action({"type": "input", "request_id": "name", "text": "x"})[0]
            assert gs_c.submit_action(dict(in_adm))[0]
            assert gs_c.submit_command_with_ack(dict(act_adm))[2].get("action_nonce") == "first-act"
            assert gs_c.submit_command_with_ack(dict(admitted))[2].get("reason") != "stream_closed"
        finally:
            gs_c._durability.close()


def test_tx_post_settle_window_late_receipt_defaults_and_live_receipt_dedup(
    simulated_host_time: Any,
) -> None:
    from vnflight.slot_transactions import decide_act_receipt

    gs = GameState()
    try:
        gs._post_settle_events = 9
        gs._mark_settled_locked("n1", settled_at=simulated_host_time.monotonic() - gs._ACTION_POST_SETTLE_GRACE - 1.0)
        assert gs._post_settle_events == 0 and gs._last_settled_action_nonce == "n1"
        assert gs._post_settle_attribution_nonce_locked() is None
        assert gs._last_settled_action_nonce is None and gs._last_settled_at is None
    finally:
        gs._durability.close()

    rec_base = {"action_nonce": "n1", "action_id": 1, "transaction_state": "accepted", "execution_pending": True, "events": []}
    late_dec = decide_act_receipt(rec_base, {"type": "command_result", "command": "act", "nonce": "n1", "success": True}, late=True, active_action_nonce="n1", now_wall=1.0, now_mono=1.0)
    assert late_dec.record["execution_pending"] is False
    pend_dec = decide_act_receipt(rec_base, {"type": "command_result", "command": "act", "nonce": "n1", "success": True, "execution_pending": True}, late=False, active_action_nonce="n1", now_wall=1.0, now_mono=1.0)
    assert pend_dec.retire_story_entry is False

    live_ev = {"type": "command_result", "command": "act", "nonce": "n1", "action_id": 1, "_seq": 7, "_source_id": "s1", "_source_seq": 0, "success": True}
    cl_tx = BridgeClient("http://127.0.0.1:9")
    cl_tx._record_delivered_action_events([(1, 7)], reset_generation=0)
    cl_tx._get = lambda p, **_kw: (200, {"transaction": {"action_nonce": "n1", "action_id": 1, "reset_generation": 0, "transaction_state": "settled", "delivery_cursor": 0, "delivery_end": 1, "events": [dict(live_ev)]}}) if p == "/transaction" else (200, {})
    cl_tx._post = lambda *_a, **_kw: (200, {"status": "ok"})
    w_res = cl_tx._wait_action_transaction("n1", timeout=0)
    assert w_res.events == []


def test_tx_deferred_story_entry_receipt_retires_dead_menu_before_screen_baseline() -> None:
    gs = GameState()
    try:
        gs.push_event({"type": "context", "context": "in_game"})
        gs.set_pending_request(
            {
                "type": "choice_request",
                "id": "menu-dead",
                "logical_request_id": "menu-dead",
                "choices": ["Stay", "Wait"],
            }
        )
        gs.push_event(
            {
                "type": "game_state",
                "choice_request_id": "menu-dead",
                "choices": [{"label": "Stay", "index": 1}, {"label": "Wait", "index": 2}],
                "screen_buttons": [{"id": "btn-travel", "label": "Travel", "screen": "world_map"}],
                "interactions": [
                    {"source": "choice", "type": "choice", "display_label": "Stay", "index": 1},
                    {"id": "btn-travel", "source": "button", "type": "nav", "display_label": "Travel"},
                ],
                "interaction_serial": 11,
            }
        )
        ok, _, _ = gs.submit_command_with_ack(
            {
                "name": "act",
                "nonce": "n-map",
                "reset_generation": gs.reset_generation,
                "args": {"id": "btn-travel"},
            }
        )
        assert ok and gs.consume_command()["nonce"] == "n-map"
        gs.push_event(
            {
                "type": "command_result",
                "command": "act",
                "nonce": "n-map",
                "success": True,
                "resolved_as": "button",
                "execution_pending": True,
            }
        )
        gs.push_event(
            {
                "type": "command_result",
                "command": "act",
                "nonce": "n-map",
                "success": True,
                "resolved_as": "button",
                "execution_pending": False,
                "story_entry": True,
            }
        )
        rec = gs._act_transactions["n-map"]
        baseline_sig = json.loads(rec["initial_screen_signature"])
        assert baseline_sig["choices"] == []
        assert rec["initial_screen_choice_content_signature"] == ""
    finally:
        gs._durability.close()


def test_tx_compaction_gamestate_compact_transaction_locked() -> None:
    gs_cmp = GameState()
    try:
        record = {
            "action_nonce": "delivery-probe",
            "transaction_state": "failed",
            "dispatched": True,
            "delivery": "sent",
            "execution_applied": False,
            "reason": "binding_changed",
            "events": [],
            "drain_index": 0,
        }
        assert gs_cmp._transaction_view_locked(record)["delivery"] == "sent"
        assert gs_cmp._compact_transaction_locked(record)
        assert gs_cmp._transaction_view_locked(record)["delivery"] == "sent"
    finally:
        gs_cmp._durability.close()


def test_tx_compaction_gamestate_claim_emit_submit(monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight.shim_schema import shim_payload_error

    for native_afm, exp_settled in ((False, True), (True, False)):
        now = [1000.0]
        with monkeypatch.context() as mp:
            mp.setattr(time, "time", lambda: now[0])
            mp.setattr(time, "monotonic", lambda: now[0])
            game = GameState()
            try:
                game._shim_transport.claim("owned-shim")
                seq = [0]

                def _emit(kind: str, _g: GameState = game, _s: list[int] = seq, **fields: Any) -> None:
                    _s[0] += 1
                    row = {
                        "type": kind,
                        "_source_id": "owned-shim",
                        "_shim_instance": "owned-shim",
                        "_source_lane": "story",
                        "_source_seq": _s[0],
                        "timeline_serial": 0,
                        **fields,
                    }
                    assert shim_payload_error(row) is None
                    _g.push_event(row)

                pb = {
                    "auto_advance_requested": False,
                    "mode": None,
                    "native_afm_enabled": native_afm,
                    "pause_reason": None,
                    "line_awaits_click": True,
                }
                _emit(
                    "game_state",
                    interactions=[{"id": "ask:Owned left", "display_label": "Owned left", "screen": "ask", "source": "button", "type": "choice", "index": 1}],
                    awaited_screens=["ask"],
                    interaction_serial=1,
                    playback_status=pb,
                )
                ok, err, _ = game.submit_command_with_ack({"name": "act", "nonce": "n1", "reset_generation": game.reset_generation, "args": {"target": "Owned left"}})
                assert ok, err
                assert game.consume_command()["nonce"] == "n1"
                _emit("command_result", command="act", nonce="n1", success=True, execution_pending=True, resolved_as="button", interaction_type="choice")
                _emit("command_result", command="act", nonce="n1", success=True, execution_pending=False, target_hovered=True, click_executed=True, resolved_as="button", interaction_type="choice", click_render_pending=True)
                _emit("narration", text="Owned after the door.")
                _emit(
                    "game_state",
                    interactions=[{"id": "_focus_list:History", "display_label": "History", "screen": "_focus_list", "source": "button", "type": "nav", "index": 1}],
                    interaction_serial=2,
                    playback_status=pb,
                )
                now[0] += 2.0
                tx = game.get_action_transaction("n1")
                if exp_settled:
                    assert tx["transaction_state"] == "settled" and tx["settled_by"] == "held_line_successor"
                else:
                    assert tx.get("settled_by") != "held_line_successor" and tx["transaction_state"] != "settled"
            finally:
                game._durability.close()

def test_tx_repeated_options_only_prompt_call_settles_first_answer_and_admits_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shim_spec_helpers import called_prompt_binding, prompt_interact, prompt_pipeline
    from host_spec_helpers import fake_clock
    from host_spec_helpers import target_activation_scenario as scenario
    from vnflight.action_surface import is_interaction_successor

    def _succ_st(*rows: dict[str, Any]) -> dict[str, Any]:
        return {"interaction_serial": 2, "awaited_screens": ["card"], "interactions": list(rows)}

    assert not is_interaction_successor(1, _succ_st())
    assert not is_interaction_successor(1, _succ_st({"screen": "quick_menu", "type": "nav"}))
    assert not is_interaction_successor(1, _succ_st({"screen": "_timed_choice", "type": "other"}))
    for flg in ("disabled", "is_disabled", "caption", "is_caption"):
        assert not is_interaction_successor(1, _succ_st({"screen": "card", flg: True}))
        assert not is_interaction_successor(1, _succ_st({"screen": "hud", "type": "choice", flg: True}))
    assert is_interaction_successor(1, _succ_st({"screen": "quick_menu", "type": "nav"}, {"screen": "card"}))
    assert is_interaction_successor(1, _succ_st({"screen": "hud", "type": "choice"}))
    assert not is_interaction_successor(1, dict(_succ_st({"screen": "hud", "type": "choice"}), awaited_screens=[]))

    for body in ("Owned question", ""):
        src = prompt_pipeline("owned_repeat")
        try:
            owner = called_prompt_binding(src, "owned_repeat")

            def _scrape_one() -> dict[str, Any]:
                prompt_interact(src)
                src.scrape("owned_repeat", text=body, button=True)
                st = src.p.bridge.get_state()["game_state"]
                assert [r["display_label"] for r in st["interactions"]] == ["Same"]
                return {k: st[k] for k in ("interactions", "interaction_serial", "awaited_screens", "modal_texts_by_screen") if k in st}

            first = _scrape_one()
            owner[0] = object()
            second = _scrape_one()
        finally:
            src.p.bridge._durability.close()

        with monkeypatch.context() as mp:
            now = fake_clock(mp)
            sc = scenario()
            try:
                sc.event("game_state", **first)
                cmd = {"name": "act", "nonce": "one", "reset_generation": sc.game.reset_generation, "args": {"id": first["interactions"][0]["id"]}}
                ok, err, _ = sc.game.submit_command_with_ack(cmd)
                assert ok, err
                assert sc.game.consume_command()["nonce"] == "one"
                sc.event("command_result", command="act", nonce="one", success=True, execution_pending=True, resolved_as="button", interaction_type="choice")
                sc.final(interaction_type="choice")
                sc.event("game_state", **second)
                now[0] += 2
                rec = sc.game.get_action_transaction("one")
                assert rec["transaction_state"] == "settled" and rec["settled_by"] == "interaction_successor"
                cmd["nonce"] = "two"
                cmd["args"] = {"id": second["interactions"][0]["id"]}
                assert sc.game.submit_command_with_ack(cmd)[0]
            finally:
                sc.game._durability.close()


@pytest.mark.parametrize("scheduled", [False, True])
def test_tx_lost_receipt_requires_recovery_blocks_successor_and_accepts_late_completion(
    scheduled: bool,
) -> None:
    gs = GameState()
    try:
        gs.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Go"]})
        cmd = {"name": "act", "args": {"index": 1}, "nonce": "lost", "reset_generation": 0}
        assert gs.submit_command_with_ack(cmd)[0]
        gs.consume_command()
        if scheduled:
            gs.push_event({
                "type": "command_result", "command": "act", "nonce": "lost",
                "success": True, "execution_pending": True,
            })
        gs._act_transactions["lost"]["dispatched_at"] -= gs._ACTION_LEASE_TTL + 1
        view = gs.get_action_transaction("lost")
        assert view["transaction_state"] == "accepted"
        assert view["recovery_required"] and not view["ok"] and not view["retry_safe"]
        ok_next, msg_next, ack_next = gs.submit_command_with_ack(dict(cmd, nonce="next"))
        assert not ok_next and ack_next["reason"] == "action_recovery_required" and "stop" in msg_next

        gs.push_event({"type": "command_result", "command": "act", "nonce": "lost", "success": True})
        recovered = gs.get_action_transaction("lost")
        assert recovered["transaction_state"] == "applied" and recovered["ok"]
        assert not recovered.get("recovery_required")
    finally:
        gs._durability.close()
        gs._close_log()


_TX_TIMELINE_BOUNDARIES = [
    dict(type="game_started"),
    dict(type="game_resumed", reason="rollback"),
    dict(type="process_exiting", reason="quit"),
    dict(type="left_to_title"),
]


def _tx_submit_sample_choice(gs: GameState, nonce: str = "act") -> None:
    gs.push_event(dict(type="narration", text="Before"))
    gs.set_pending_request(dict(type="choice_request", id="menu", choices=["A", "B"]))
    ok, message, ack = gs.submit_command_with_ack(
        dict(name="act", nonce=nonce, reset_generation=gs.reset_generation, args={"index": 1})
    )
    assert ok, (message, ack)


@pytest.mark.parametrize("event", _TX_TIMELINE_BOUNDARIES)
@pytest.mark.parametrize("sent", [False, True])
def test_tx_timeline_boundary_never_orphans_an_act(event: dict[str, Any], sent: bool) -> None:
    gs = GameState()
    try:
        _tx_submit_sample_choice(gs)
        if sent:
            assert gs.consume_command()["nonce"] == "act"
        gs.push_event(dict(event))
        record = gs._act_transactions["act"]
        if sent:
            assert any(c.get("nonce") == "act" for c in gs.pending_commands)
            record["reserved_at"] -= 10
            record["dispatched_at"] -= 10
            assert gs.consume_command() is None
            retired = gs.get_action_transaction("act")
            assert retired["transaction_state"] == "failed"
            assert retired["outcome_unconfirmed"] is True
            assert not gs.pending_commands
        else:
            assert record["transaction_state"] == "failed"
            assert not any(c.get("nonce") == "act" for c in gs.pending_commands)
    finally:
        gs._durability.close()
        gs._close_log()


@pytest.mark.parametrize("event", _TX_TIMELINE_BOUNDARIES)
def test_tx_every_timeline_boundary_supersedes_submitted_input(event: dict[str, Any]) -> None:
    gs = GameState()
    try:
        gs.push_event(dict(type="narration", text="Before"))
        gs.set_pending_request(dict(type="input_request", id="input", prompt="Name?"))
        assert gs.submit_action(
            dict(
                type="input",
                request_id="input",
                text="Mira",
                instance_id=gs.instance_id,
                reset_generation=gs.reset_generation,
            )
        )[0]
        gs.push_event(dict(event))
        assert gs.pending_request is None and gs.pending_action is None
        assert gs.get_input_result("input")["status"] == "superseded"
    finally:
        gs._durability.close()
        gs._close_log()


def test_tx_ack_and_settle_preserve_cursor_and_revision_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gs = GameState(storage_dir=str(tmp_path))
    restored = None
    try:
        gs.configure_identity(1, "probe", 4242)
        _tx_submit_sample_choice(gs)
        gs.consume_command()
        gs.push_event(
            dict(type="command_result", command="act", nonce="act", success=True, resolved_as="choice", interaction_type="choice")
        )
        gs.push_event(dict(type="narration", text="Outcome"))
        end = gs.get_action_transaction("act")["delivery_end"] - 1
        assert end > 0
        ready, release = threading.Event(), threading.Event()
        persist = gs._persist_transaction_snapshot

        def delayed(snapshot):
            if threading.current_thread().name == "ack":
                ready.set()
                assert release.wait(5)
            return persist(snapshot)

        monkeypatch.setattr(gs, "_persist_transaction_snapshot", delayed)
        result: list[str] = []
        worker = threading.Thread(name="ack", target=lambda: result.append(gs.acknowledge_action_events("act", end)))
        worker.start()
        try:
            assert ready.wait(5)
            gs.push_event(dict(type="command_result", command="advance", nonce="advance", success=True))
        finally:
            release.set()
            worker.join(5)
        assert result == ["ok"]
        gs._durability.close()
        gs._close_log()
        restored = GameState(storage_dir=str(tmp_path))
        restored.configure_identity(1, "probe", 4242)
        record = restored._act_transactions["act"]
        assert record["transaction_state"] == "settled"
        assert record["drain_index"] == end
    finally:
        gs._durability.close()
        gs._close_log()
        if restored is not None:
            restored._durability.close()
            restored._close_log()


def test_tx_failed_ack_is_retried_before_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gs = GameState(storage_dir=str(tmp_path))
    restored = None
    try:
        gs.configure_identity(1, "probe", 4242)
        _tx_submit_sample_choice(gs)
        gs.consume_command()
        gs.push_event(dict(type="command_result", command="act", nonce="act", success=True))
        end = gs.get_action_transaction("act")["delivery_end"]
        persist = gs._persist_transaction
        monkeypatch.setattr(gs, "_persist_transaction", lambda _snapshot: False)
        assert gs.acknowledge_action_events("act", end) == "persist_failed"
        assert gs.acknowledge_action_events("act", end) == "persist_failed"
        monkeypatch.setattr(gs, "_persist_transaction", persist)
        assert gs.acknowledge_action_events("act", end) == "ok"
        gs._durability.close()
        gs._close_log()
        restored = GameState(storage_dir=str(tmp_path))
        restored.configure_identity(1, "probe", 4242)
        assert restored._act_transactions["act"]["drain_index"] == end
    finally:
        gs._durability.close()
        gs._close_log()
        if restored is not None:
            restored._durability.close()
            restored._close_log()


def test_live_receipt_ignored_by_settled_rule_is_not_recorded() -> None:
    gs = GameState()
    try:
        gs.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "once", "reset_generation": 0})
        gs.consume_command()
        source = {"_shim_instance": "shim", "_source_id": "shim", "_source_lane": "story"}
        gs.push_event(
            dict(source, _source_seq=4, type="command_result", command="act", nonce="once", success=True, execution_pending=False, resolved_as="button")
        )
        with gs._lock:
            gs._settle_transaction_locked(gs._act_transactions["once"])
        late = dict(
            source,
            _source_seq=5,
            type="command_result",
            command="act",
            nonce="once",
            success=False,
            execution_pending=False,
            observation_unconfirmed=True,
            reason="click_render_unconfirmed",
        )
        gs.push_event(late)
        record = gs.get_action_transaction("once")
        assert record["transaction_state"] == "settled"
        with gs._lock:
            rows = [row for row in gs._act_transactions["once"].get("events", ()) if row.get("type") == "command_result"]
        assert len(rows) == 1, rows
    finally:
        gs._durability.close()
        gs._close_log()


@pytest.mark.parametrize("jump", [-3600, 3600])
@pytest.mark.parametrize("kind", ["storage", "snapshot"])
def test_journal_degradation_tracks_elapsed_failure_age_for_storage_and_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jump: int, kind: str
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock
    from vnflight.jsonl_store import JsonlStore

    clock = Clock(0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState(storage_dir=str(tmp_path))
    state.configure_identity(1, "owned-health", 1234)
    sync = JsonlStore.sync

    def failed_sync(_stream):
        raise OSError("owned storage outage")

    try:
        monkeypatch.setattr(JsonlStore, "sync", failed_sync)
        if kind == "snapshot":
            assert not state._persist_transaction_snapshot({"action_nonce": "one", "revision": 1})
        else:
            assert not state._persist_transaction_meta()
        original = state.transport_status()["journal"]["failure_since"]
        clock.epoch += jump
        assert state.transport_status()["state"] == "retrying"
        clock.advance(10.1)
        result = state.transport_status()
        assert result["state"] == "degraded"
        assert result["journal"]["failure_since"] == original == 1700000000.0
        assert not any(key.startswith("_") for key in result["journal"])
        monkeypatch.setattr(JsonlStore, "sync", sync)
        assert state._flush_transaction_snapshots()
        assert state._persist_transaction_meta()
        assert state.transport_status()["state"] == "healthy"
    finally:
        monkeypatch.setattr(JsonlStore, "sync", sync)
        state._durability.close()
        state._close_log()


def test_registration_recording_order_survives_backward_wall_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock
    from vnflight.bridge import SlotManager

    clock = Clock(0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    manager = SlotManager(storage_dir=str(tmp_path))
    manager.record_registration_rejection(
        "fixture-token",
        reason="reservation_conflict",
        message="owned retry",
        game_id="owned",
        launch_id="first",
        transient=True,
        retry_mode="launch",
        retry_until=clock.epoch + 10,
    )
    clock.advance(1)
    clock.epoch -= 3600
    manager.record_registration_rejection(
        "fixture-token",
        reason="reservation_conflict",
        message="owned retry",
        game_id="owned",
        launch_id="second",
        transient=True,
        retry_mode="launch",
        retry_until=clock.epoch + 10,
    )
    assert [r["launch_id"] for r in manager.registration_rejections("fixture-token")] == ["second", "first"]


@pytest.mark.parametrize("jump", [-3600, 3600])
@pytest.mark.parametrize("elapsed", [2, 11])
def test_admitted_decision_expires_in_bridge_clock_across_wall_jumps(
    monkeypatch: pytest.MonkeyPatch, jump: int, elapsed: int
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState()
    try:
        command = {
            "name": "act",
            "nonce": "one",
            "reset_generation": state.reset_generation,
            "args": {"index": 1},
            "decision_expires_at": clock.epoch + 10,
        }
        assert state.submit_command_with_ack(command)[0]
        clock.epoch += jump
        clock.advance(elapsed)
        dispatched = state.consume_command()
        if elapsed < 10:
            assert dispatched and dispatched["nonce"] == "one"
            assert dispatched["decision_expires_at"] == command["decision_expires_at"]
        else:
            assert dispatched is None
            assert state.get_action_transaction("one")["transaction_state"] == "failed"
    finally:
        state._durability.close()
        state._close_log()


def test_acceptance_io_cannot_restart_decision_expiry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, "owned-expiry", 1234)
        persist = state._persist_transaction

        def slow_write(record):
            result = persist(record)
            clock.advance(11)
            clock.epoch -= 3600
            return result

        monkeypatch.setattr(state, "_persist_transaction", slow_write)
        command = {
            "name": "act",
            "nonce": "one",
            "reset_generation": state.reset_generation,
            "args": {"index": 1},
            "decision_expires_at": clock.epoch + 10,
        }
        accepted, _, outcome = state.submit_command_with_ack(command)
        assert not accepted and outcome["transaction_state"] == "failed"
        assert state.consume_command() is None
    finally:
        state._durability.close()
        state._close_log()


def test_retry_cannot_extend_admitted_deadline_or_persist_decision_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, "owned-expiry", 1234)
        command = {
            "name": "act",
            "nonce": "one",
            "reset_generation": state.reset_generation,
            "args": {"index": 1},
            "decision_expires_at": clock.epoch + 10,
        }
        accepted, _, original = state.submit_command_with_ack(command)
        assert accepted and "decision_deadline" not in original
        clock.advance(11)
        clock.epoch -= 3600
        retry = dict(command, decision_expires_at=clock.epoch + 9999)
        accepted, _, repeated = state.submit_command_with_ack(retry)
        assert accepted and repeated["deduplicated"]
        assert repeated["action_id"] == original["action_id"]
        assert state.consume_command() is None
        assert state.get_action_transaction("one")["transaction_state"] == "failed"
        rows = [json.loads(line) for line in Path(state._transaction_log_path).read_text(encoding="utf-8").splitlines()]
        records = [row["record"] for row in rows if row["journal_type"] == "act_transaction"]
        assert records and all("decision_deadline" not in record for record in records)
        assert records[0]["command"]["decision_expires_at"] == command["decision_expires_at"]
    finally:
        state._durability.close()
        state._close_log()


@pytest.mark.parametrize("jump", [-3600, 3600])
def test_recovered_deadline_from_disk_cannot_authorize_old_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jump: int
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(2000000)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState(storage_dir=str(tmp_path))
    state.configure_identity(1, "owned-expiry", 1234)
    command = {
        "name": "act",
        "nonce": "one",
        "reset_generation": state.reset_generation,
        "args": {"index": 1},
        "decision_expires_at": clock.epoch + 10,
    }
    assert state.submit_command_with_ack(command)[0]
    state._durability.close()
    state._close_log()
    clock.elapsed, clock.epoch = 0, clock.epoch + jump
    restored = GameState(storage_dir=str(tmp_path))
    try:
        restored.configure_identity(1, "owned-expiry", 1234)
        assert restored.consume_command() is None
        assert restored.get_action_transaction("one")["transaction_state"] == "failed"
    finally:
        restored._durability.close()
        restored._close_log()


def test_successful_snapshot_in_flight_does_not_report_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from vnflight.jsonl_store import JsonlStore

    game = GameState()
    game._transaction_log_path = str(tmp_path / "journal.jsonl")
    entered, release = threading.Event(), threading.Event()
    sync = JsonlStore.sync
    results: list[bool] = []

    def held_sync(stream):
        entered.set()
        assert release.wait(5)
        return sync(stream)

    monkeypatch.setattr(JsonlStore, "sync", held_sync)
    writer = threading.Thread(
        target=lambda: results.append(
            game._persist_transaction_snapshot({"action_nonce": "owned", "revision": 1, "transaction_state": "accepted"})
        )
    )
    writer.start()
    try:
        assert entered.wait(5)
        status = game.transport_status()
        assert status["journal"]["snapshot_backlog"] == 1
        assert status["state"] == "healthy"
    finally:
        release.set()
        writer.join(5)
        game._durability.close()
        game._close_log()
    assert not writer.is_alive() and results == [True]
    assert game.transport_status()["state"] == "healthy"


@pytest.mark.parametrize("reset_while_down", [False, True])
def test_reset_retains_unwritten_evicted_tombstone_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reset_while_down: bool
) -> None:
    from vnflight.jsonl_store import JsonlStore

    game = GameState()
    path = tmp_path / "journal.jsonl"
    game._transaction_log_path = str(path)
    sync = JsonlStore.sync
    try:
        monkeypatch.setattr(JsonlStore, "sync", lambda _s: (_ for _ in ()).throw(OSError("owned outage")))
        snapshot = {"action_nonce": "evicted", "revision": 3, "transaction_state": "settled", "compacted": True}
        assert not game._persist_transaction_snapshot(snapshot)
        if reset_while_down:
            assert not game.reset()
            assert "evicted" in game._transaction_snapshot_backlog
        monkeypatch.setattr(JsonlStore, "sync", sync)
        assert game.reset()
        game.retry_journal()
        assert game.transport_status()["state"] == "healthy"
        assert not game._transaction_snapshot_backlog
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert any(row.get("record") == snapshot for row in records)
    finally:
        monkeypatch.setattr(JsonlStore, "sync", sync)
        game._durability.close()
        game._close_log()


def test_unrelated_meta_success_preserves_oldest_failed_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock
    from vnflight.jsonl_store import JsonlStore

    clock = Clock(100.0)
    clock.epoch = 100.0
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    game = GameState()
    game._transaction_log_path = str(tmp_path / "journal.jsonl")
    sync = JsonlStore.sync
    try:
        monkeypatch.setattr(JsonlStore, "sync", lambda _s: (_ for _ in ()).throw(OSError("owned write failure")))
        assert not game._persist_transaction_snapshot({"action_nonce": "owned", "revision": 1})
        assert game.transport_status()["journal"]["failure_since"] == 100.0
        clock.advance(12.0)
        monkeypatch.setattr(JsonlStore, "sync", sync)
        assert game._persist_transaction_meta()
        status = game.transport_status()
        assert status["state"] == "degraded"
        assert status["journal"]["failure_since"] == 100.0
        assert game._flush_transaction_snapshots()
        assert game.transport_status()["state"] == "healthy"
    finally:
        monkeypatch.setattr(JsonlStore, "sync", sync)
        game._durability.close()
        game._close_log()


def test_full_disk_names_cause_in_message_json_and_log_and_clears_on_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    from vnflight.shim_schema import transport_health

    messages: list[str] = []
    monkeypatch.setattr("vnflight.bridge.diagnostic", lambda *args, **kw: messages.append(str(args)))
    state = GameState()
    try:
        state._transaction_log_path = str(tmp_path / "transactions.jsonl")
        state._append_journal_batch_locked = lambda *_a, **_kw: (_ for _ in ()).throw(
            OSError(errno.ENOSPC, "No space left on device")
        )
        assert state._persist_transaction_meta(reset_generation=3, next_action_id=9) is False
        state._journal_attempt["_failure_started"] -= 11
        report = state.transport_status()
        assert report["state"] == "degraded" and report["reason"] == "event_journal_unavailable"
        assert report["journal"]["error"].startswith("disk full: ")
        message = transport_health(report)["message"]
        assert "disk full" in message and "No space left on device" in message
        assert "Saves, screenshots and progress also wait" in message
        assert any("Journal unavailable (disk full" in row for row in messages)
        state._append_journal_batch_locked = lambda *_a, **_kw: None
        state._note_journal_attempt(True, flushed_events=True)
        recovered = state.transport_status()
        assert "error" not in recovered["journal"]
        assert "disk full" not in transport_health(recovered)["message"]
    finally:
        state._durability.close()
        state._close_log()


def test_mcp_screenshot_bridge_down_and_client_screenshot_command_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace as NS
    from vnflight.client import BridgeClient
    from vnflight.handlers import handle_screenshot

    down_client = NS(
        screenshot=lambda: None,
        last_screenshot_failure={"reason": "bridge_unavailable", "error": "Nothing was done: the bridge did not answer."},
    )
    res = handle_screenshot(NS(client=down_client, hooks=NS(format_screenshot=None)), {})
    assert res["reason"] == "bridge_unavailable"

    real_client = BridgeClient("http://127.0.0.1:9")
    monkeypatch.setattr(
        real_client,
        "command",
        lambda *_a, **_k: {"success": False, "reason": "reservation_busy", "error": "Reservation is busy.", "delivery": "not_sent"},
    )
    assert real_client.screenshot(timeout=1.0) is None
    assert real_client.last_screenshot_failure == {
        "reason": "reservation_busy",
        "error": "Reservation is busy.",
        "sent": False,
    }


@pytest.mark.parametrize(
    "report,reason",
    [
        ({"state": "healthy"}, "transport_retry_not_needed"),
        ({"state": "degraded", "reason": "event_journal_unavailable", "retryable": True}, "transport_retry_not_needed"),
        ({"state": "suspended", "reason": "generation_transition_failed", "retryable": False, "suspension_id": "g"}, "transport_requires_restart"),
        ({"state": "suspended", "retryable": False, "suspension_id": "s"}, "transport_requires_restart"),
    ],
)
def test_recover_transport_retry_never_claims_unperformed_retry(report: dict[str, Any], reason: str) -> None:
    from types import SimpleNamespace as NS
    from vnflight.action_outcome import action_outcome
    from vnflight.handlers import handle_recover_transport
    from vnflight.shim_schema import transport_health
    from vnflight.tool_text import render_tool_text

    posted: list[Any] = []
    client = NS(_get=lambda *_a, **_k: (200, report), _post=lambda *a, **_k: posted.append(a))
    result = handle_recover_transport(NS(client=client), {"retry": True})
    assert not posted
    assert result["reason"] == reason and action_outcome(result) == "refused"
    assert result["message"] == transport_health(report)["message"]
    assert "retried" in render_tool_text("recover_transport", result) or report["state"] == "healthy"


def _apply_elapsed_act(state: GameState, nonce: str = "first") -> dict[str, Any]:
    state.set_pending_request({"type": "choice_request", "id": f"menu-{nonce}", "choices": ["Go", "Stay"]})
    ok, msg, _ = state.submit_command_with_ack(
        {
            "name": "act",
            "nonce": nonce,
            "reset_generation": state.reset_generation,
            "args": {"index": 1, "decision": state.get_state()["decision"]},
        }
    )
    assert ok, msg
    assert state.consume_command()["nonce"] == nonce
    state.push_event(
        {"type": "command_result", "command": "act", "nonce": nonce, "success": True, "resolved_as": "choice", "label": "Go"}
    )
    return state._act_transactions[nonce]


@pytest.mark.parametrize("jump", [-3600, 3600])
@pytest.mark.parametrize("kind", ["click", "drag"])
def test_render_observation_timeout_follows_elapsed_time_across_clock_jumps(
    monkeypatch: pytest.MonkeyPatch, jump: int, kind: str
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(0.0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState()
    try:
        record = _apply_elapsed_act(state)
        if kind == "drag":
            record.update(operation="drag", drag_render_pending=True)
        else:
            record.update(
                resolved_as="button",
                interaction_type="input",
                click_executed=True,
                click_render_pending=True,
                click_render_floor=("shim", 1, 0),
            )
        clock.epoch += jump
        assert state.get_action_transaction("first")["transaction_state"] == "applied"
        clock.advance(state._CLICK_RENDER_OBSERVATION_TIMEOUT + 0.1)
        result = state.get_action_transaction("first")
        assert result["transaction_state"] == "failed"
        assert result["observation_unconfirmed"] and not result["retry_safe"]
        assert result["observation_reason"] == "render_observation_timeout"
    finally:
        state._durability.close()


@pytest.mark.parametrize("jump", [-3600, 3600])
def test_heartbeat_at_elapsed_origin_is_live_and_expires_after_idle(
    monkeypatch: pytest.MonkeyPatch, jump: int
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(0.0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState()
    try:
        assert state.consume_command() is None
        clock.epoch += jump
        assert state._shim_heartbeat_alive_locked(clock.elapsed)
        clock.advance(state._ACTION_APPLIED_IDLE_TTL + 0.1)
        assert not state._shim_heartbeat_alive_locked(clock.elapsed)
    finally:
        state._durability.close()


def test_recovery_restarts_live_settle_wait_with_outcome_without_reusing_old_clock_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(2000000.0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState(storage_dir=str(tmp_path))
    state.configure_identity(1, "owned-clock", 1234)
    record = _apply_elapsed_act(state)
    state.set_pending_request({"type": "choice_request", "id": "next", "choices": ["On"]})
    original_epoch = record["applied_at"]
    state._durability.close()

    clock.elapsed, clock.epoch = 0.0, clock.epoch + 3600
    restored = GameState(storage_dir=str(tmp_path))
    try:
        restored.configure_identity(1, "owned-clock", 1234)
        early = restored.get_action_transaction("first")
        assert early["transaction_state"] == "applied" and not early.get("admission_open")
        assert early["applied_at"] == original_epoch
        clock.epoch -= 7200
        clock.advance(restored._ACTION_SETTLE_GRACE + 0.1)
        late = restored.get_action_transaction("first")
        assert late["transaction_state"] == "settled"
    finally:
        restored._durability.close()


@pytest.mark.parametrize("gameplay", [False, True])
@pytest.mark.parametrize("enabled", [None, False, True])
def test_context_samples_never_infer_an_ending(tmp_path: Path, gameplay: bool, enabled: Any) -> None:
    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, "synthetic-context", 0)
        state.update_config({"infer_endings": enabled})
        state.push_event({"type": "game_started"})
        state.push_event({"type": "context", "context": "in_game"})
        if gameplay:
            state.push_event({"type": "narration", "text": "Story"})
        state.push_event({"type": "context", "context": "main_menu"})
        kinds = [e["type"] for e in state.get_transcript()]
        assert "ending" not in kinds and "left_to_title" not in kinds
        assert state.get_state()["status"] != "ended"
        assert state._title_hold is False
    finally:
        state._close_log()
        state._durability.close()


def test_late_confirmation_recovers_transient_event_journal_sync_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vnflight.jsonl_store import JsonlStore

    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, "synthetic-sync", 0)
        state.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Go", "Stay"]})
        ok, msg, _ = state.submit_command_with_ack(
            {"name": "act", "nonce": "late", "reset_generation": state.reset_generation, "args": {"index": 1, "decision": state.get_state()["decision"]}}
        )
        assert ok, msg
        assert state.consume_command()["nonce"] == "late"
        state.push_event({"type": "narration", "text": "Unread"})
        assert state.reset()
        real_sync = JsonlStore.sync
        attempts: list[bool] = []

        def fail_once(stream):
            attempts.append(True)
            if len(attempts) == 1:
                raise OSError("temporary journal failure")
            real_sync(stream)

        monkeypatch.setattr(JsonlStore, "sync", staticmethod(fail_once))
        state.push_event({"type": "command_result", "command": "act", "nonce": "late", "success": True})
        assert len(attempts) >= 2
        live = state.get_action_transaction("late")
        assert [e["type"] for e in live["events"]] == ["narration", "command_result"]
        assert not state._transaction_event_backlog
    finally:
        state._close_log()
        state._durability.close()

    restored = GameState(storage_dir=str(tmp_path))
    try:
        restored.configure_identity(1, "synthetic-sync", 0)
        assert restored.get_action_transaction("late")["events"] == live["events"]
    finally:
        restored._close_log()
        restored._durability.close()


@pytest.mark.parametrize("inferred", [False, True])
@pytest.mark.parametrize("interaction_type", ["choice", "nav"])
def test_title_return_preserves_action_ownership_ended_and_restart_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inferred: bool, interaction_type: str
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(1000.0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState(storage_dir=str(tmp_path))
    try:
        state.configure_identity(1, "synthetic-title", 0)
        _apply_elapsed_act(state, nonce="ending")
        state._act_transactions["ending"]["interaction_type"] = interaction_type
        state.push_event({"type": "choice_resolved", "request_id": "menu-ending", "index": 0})
        if inferred:
            state.push_event({"type": "ending", "basis": "inferred", "adapter_declared": False})
        state.push_event({"type": "left_to_title"})
        state.push_event({"type": "game_state", "interactions": [{"kind": "button", "label": "Start"}]})
        live = state.get_action_transaction("ending")
        returns = [e for e in live["events"] if e["type"] == "left_to_title"]
        assert len(returns) == 1 and returns[0]["action_id"] == live["action_id"]
        endings = [e for e in live["events"] if e["type"] == "ending"]
        assert len(endings) == int(inferred)
        assert all(e["action_id"] == live["action_id"] for e in endings)
        assert live["ended"] is True
        record = state._act_transactions["ending"]
        assert record["settle_observed"] is True and record.get("settle_observed_by") != "attributed_state_change"
        clock.elapsed = 1000.74
        assert state._transaction_holds_admission_locked(record)
        clock.elapsed = 1000.76
        assert not state._transaction_holds_admission_locked(record)
    finally:
        state._close_log()
        state._durability.close()

    restored = GameState(storage_dir=str(tmp_path))
    try:
        restored.configure_identity(1, "synthetic-title", 0)
        assert restored.get_action_transaction("ending")["events"] == live["events"]
        assert restored.get_action_transaction("ending")["ended"] is True
    finally:
        restored._close_log()
        restored._durability.close()


@pytest.mark.parametrize("offloaded", [False, True])
def test_generic_command_cannot_borrow_retained_act_nonce(offloaded: bool) -> None:
    state = GameState()
    if offloaded:
        state._offloaded_transaction_nonces["original"] = None
    else:
        state._act_transactions["original"] = {"action_nonce": "original"}
    accepted, _, ack = state.submit_command_with_ack({"name": "save", "nonce": "original", "args": {"slot": "owned-only"}})
    assert not accepted and ack["reason"] == "nonce_family_mismatch"
    assert not state.pending_commands


def test_late_act_receipt_cannot_retire_another_command_family() -> None:
    state = GameState()
    state.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Continue"]})
    act = {
        "name": "act",
        "nonce": "shared",
        "reset_generation": state.reset_generation,
        "args": {"index": 1, "decision": state.get_state()["decision"]},
    }
    assert state.submit_command_with_ack(act)[0]
    assert state.consume_command()["name"] == "act"
    state.pending_commands.append({"name": "save", "nonce": "shared", "args": {"slot": "owned-only"}})
    state.push_event({"type": "command_result", "command": "act", "nonce": "shared", "success": True})
    assert [cmd["name"] for cmd in state.pending_commands] == ["save"]


@pytest.mark.parametrize("sweep,age", [(True, 301), (False, 301), (False, 299)])
def test_follower_expiry_survives_promotion_across_sweep_and_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sweep: bool, age: int
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(2000.0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState(str(tmp_path))
    try:
        first = {
            "name": "progress",
            "nonce": "head",
            "args": {},
            "instance_id": state.instance_id,
            "reset_generation": state.reset_generation,
            "command_replay_epoch": state._command_replay_epoch,
        }
        assert state.submit_command_with_ack(first)[0]
        assert state.consume_command() == first
        second = {
            "name": "advance",
            "nonce": "follower",
            "args": {},
            "instance_id": state.instance_id,
            "reset_generation": state.reset_generation,
            "command_replay_epoch": state._command_replay_epoch,
        }
        assert state.submit_command_with_ack(second)[0]
        clock.advance(age)
        if sweep:
            assert state.consume_command() == first
        state.push_event({"type": "command_result", "command": "progress", "nonce": "head", "success": True, "execution_pending": False})
        returned = state.consume_command()
        if age >= 300:
            assert returned is None
            receipt = state.observe_command_result({"name": "advance", "nonce": "follower"})[2]
            assert receipt["command_result"]["reason"] == "queue_expired_before_dispatch"
        else:
            assert returned == second
    finally:
        state._close_log()
        state._durability.close()


@pytest.mark.parametrize("churn,boundary", [(64, True), (65, True), (65, False)])
def test_native_completion_corrects_retired_deferred_command_with_or_without_boundary(
    tmp_path: Path, churn: int, boundary: bool
) -> None:
    state = GameState(str(tmp_path))
    try:
        def _submit(name: str, nonce: str) -> dict[str, Any]:
            cmd = {
                "name": name,
                "nonce": nonce,
                "args": {},
                "instance_id": state.instance_id,
                "reset_generation": state.reset_generation,
                "command_replay_epoch": state._command_replay_epoch,
            }
            assert state.submit_command_with_ack(cmd)[0]
            return cmd

        first = _submit("inventory_scan", "original")
        assert state.consume_command() == first
        state.push_event({"type": "command_result", "command": "inventory_scan", "nonce": "original", "success": True, "execution_pending": True})
        for idx in range(churn):
            other = _submit("progress", str(idx))
            assert state.consume_command() == other
            state.push_event({"type": "command_result", "command": "progress", "nonce": str(idx), "success": True, "execution_pending": False})
        query = {"name": "inventory_scan", "nonce": "original"}
        assert state.observe_command_result(query)[2]["command_result"]["execution_pending"]
        if boundary:
            state.push_event({"type": "game_resumed", "reason": "rollback"})
            assert state.observe_command_result(query)[2]["command_result"]["outcome_unconfirmed"]
        seq = state.event_counter
        state.push_event({"type": "command_result", "command": "inventory_scan", "nonce": "original", "success": True, "execution_pending": False})
        receipt = state.observe_command_result(query)[2]["command_result"]
        assert receipt["success"] and not receipt.get("execution_pending")
        assert state.event_counter == seq + 1
    finally:
        state._close_log()
        state._durability.close()


@pytest.mark.parametrize("handoff", [False, True])
def test_title_boundary_survives_reset_and_yields_to_real_load_result(tmp_path: Path, handoff: bool) -> None:
    state = GameState(str(tmp_path))
    try:
        cmd = {
            "name": "load",
            "nonce": "dispatched",
            "args": {},
            "instance_id": state.instance_id,
            "reset_generation": state.reset_generation,
            "command_replay_epoch": state._command_replay_epoch,
        }
        assert state.submit_command_with_ack(cmd)[0]
        assert state.consume_command() == cmd
        if handoff:
            state.push_event({"type": "command_result", "command": "load", "nonce": "dispatched", "success": True, "execution_pending": True})
            assert not state.pending_commands
        state.push_event({"type": "left_to_title"})
        assert state.reset()
        records = state.get_state()["restoration_invalidations"]
        assert any(r["command_nonce"] == "dispatched" and r["dispatch_started"] for r in records)
        state.push_event(
            {"type": "command_result", "command": "load", "nonce": "dispatched", "success": False, "reason": "load_declined", "error": "Declined"}
        )
        assert not any(r["command_nonce"] == "dispatched" for r in state.get_state()["restoration_invalidations"])
    finally:
        state._close_log()
        state._durability.close()


def test_receipt_and_unfinished_command_pins_remain_bounded() -> None:
    state = GameState()
    state._MAX_COMMAND_NONCES = 2
    state._MAX_COMMAND_RESULT_NONCES = 3
    state._MAX_PENDING_COMMANDS = 4
    for idx in range(12):
        nonce = f"completed-{idx}"
        assert state.submit_command({"name": "set", "nonce": nonce, "args": {"key": "typing_speed", "value": 100}})[0]
        assert state.consume_command()["nonce"] == nonce
        state.push_event({"type": "command_result", "command": "set", "nonce": nonce, "success": True, "value": 100})
        assert len(state._delivered_command_result_nonces) <= 3
        assert set(state._delivered_command_result_nonces) <= set(state._recent_command_nonces)
        assert len(state._recent_command_nonces) <= 7
    for idx in range(4):
        assert state.submit_command({"name": "advance", "nonce": f"unfinished-{idx}"})[0]
    assert state.consume_command()["nonce"] == "unfinished-0"
    assert state.consume_command() is None
    assert not state.submit_command({"name": "advance", "nonce": "overflow"})[0]
    assert len(state._recent_command_nonces) == 7
    assert all(f"unfinished-{idx}" in state._recent_command_nonces for idx in range(4))


def test_churn_preserves_back_receipt_and_timeline_identity() -> None:
    state = GameState()
    state._MAX_COMMAND_NONCES = 1
    assert state.submit_command_with_ack({"name": "back", "nonce": "back"})[0]
    native = state.consume_command()
    state.push_event(
        {
            "type": "command_result",
            "command": "back",
            "nonce": "back",
            "success": True,
            "instance_id": native["instance_id"],
            "reset_generation": native["reset_generation"],
            "presentation_ready": True,
            "context": {"context": "in_game"},
            "screen_content": {"screens": ["story"]},
            "game_state": {"interactions": []},
            "pending_request": None,
        }
    )
    for nonce in ("second", "third"):
        assert state.submit_command({"name": "set", "nonce": nonce, "args": {"key": "typing_speed", "value": 100}})[0]
        assert state.consume_command()["nonce"] == nonce
        state.push_event({"type": "command_result", "command": "set", "nonce": nonce, "success": True, "value": 100})
    command = {"name": "back", "nonce": "back"}
    success, _, ack = state.submit_command_with_ack(command)
    assert success and ack["command_result"]["presentation_ready"]
    assert not state.pending_commands
    state.push_event({"type": "game_resumed", "reason": "rollback"})
    success, message, _ = state.submit_command_with_ack(command)
    assert not success and "superseded game timeline" in message
    assert not state.pending_commands


def test_retained_nonce_reads_result_before_expired_window_guard(tmp_path: Path) -> None:
    game = GameState(storage_dir=str(tmp_path))
    try:
        def _env(nonce: str) -> dict[str, Any]:
            snap = game.get_state()
            return {
                "name": "set",
                "args": {"setting": "owned-fixture", "value": 1},
                "nonce": nonce,
                "instance_id": snap["instance_id"],
                "reset_generation": snap["reset_generation"],
                "command_replay_epoch": snap["command_replay_epoch"],
            }

        command = _env("retry")
        assert game.submit_command_with_ack(command)[0]
        for idx in range(game._MAX_COMMAND_RESULT_NONCES + game._MAX_COMMAND_NONCES + 1):
            cur = _env(f"other-{idx}")
            assert game.submit_command_with_ack(cur)[0]
            game.push_event({"type": "command_result", "command": "set", "nonce": cur["nonce"], "success": True})
        assert game.get_state()["command_replay_epoch"] > command["command_replay_epoch"]
        assert game.observe_command_result(command)[0]
        assert game.submit_command_with_ack(command)[0]
        assert game.pending_commands == [command]
    finally:
        game._close_log()
        game._durability.close()


@pytest.mark.parametrize("position", [-1, True, 0.5, 999])
def test_invalid_replay_position_rejected_on_submit_and_observe(tmp_path: Path, position: Any) -> None:
    game = GameState(storage_dir=str(tmp_path))
    try:
        snap = game.get_state()
        command = {
            "name": "set",
            "args": {"setting": "owned-fixture", "value": 1},
            "nonce": "retry",
            "instance_id": snap["instance_id"],
            "reset_generation": snap["reset_generation"],
            "command_replay_epoch": position,
        }
        for operation in (game.observe_command_result, game.submit_command_with_ack):
            ok, _, result = operation(command)
            assert not ok and result["reason"] == "command_replay_window_expired"
        assert not game.pending_commands
    finally:
        game._close_log()
        game._durability.close()


def _enter_navigation_child(state: GameState, *, complete: bool = True, withdrawn: bool = True) -> None:
    state.set_pending_request({"type": "choice_request", "id": "parent", "choices": ["One", "Two"]})
    state.push_event({"type": "game_state", "screen_buttons": [{"label": "Pointer checks", "index": 1}]})
    assert state.submit_command_with_ack(
        {"name": "act", "nonce": "open-child", "reset_generation": 0, "args": {"label": "Pointer checks"}}
    )[0]
    assert state.consume_command()["nonce"] == "open-child"
    state.push_event(
        {
            "type": "command_result",
            "command": "act",
            "nonce": "open-child",
            "success": True,
            "execution_pending": True,
            "resolved_as": "button",
            "interaction_type": "other",
        }
    )
    if withdrawn:
        state.push_event({"type": "choice_withdrawn", "request_id": "parent", "reason": "menu_not_current"})
    if complete:
        state.push_event(
            {
                "type": "command_result",
                "command": "act",
                "nonce": "open-child",
                "success": True,
                "execution_pending": False,
                "navigation_entered": True,
                "resolved_as": "button",
                "interaction_type": "other",
            }
        )
    state.push_event({"type": "screen_content", "screens": ["child"], "buttons": [{"label": "Icon", "index": 1}]})
    state.push_event({"type": "game_state", "screen_buttons": [{"label": "Icon", "index": 1}]})


@pytest.mark.parametrize("withdrawn", [False, True])
def test_pre_execution_output_never_finishes_navigation(monkeypatch: pytest.MonkeyPatch, withdrawn: bool) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(1000.0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState()
    try:
        _enter_navigation_child(state, complete=False, withdrawn=withdrawn)
        clock.advance(20.0)
        assert state.get_action_transaction("open-child")["transaction_state"] == "accepted"
        assert not state._act_transactions["open-child"].get("settle_observed")
    finally:
        state._durability.close()


@pytest.mark.parametrize("drained", [False, True])
def test_output_during_navigation_execution_uses_one_finite_settlement_clock(
    monkeypatch: pytest.MonkeyPatch, drained: bool
) -> None:
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
    from host_spec_helpers import Clock

    clock = Clock(1000.0)
    install_clock(monkeypatch, clock, BRIDGE_CLOCK_MODULES)
    state = GameState()
    try:
        _enter_navigation_child(state)
        clock.advance(state._ACTION_SETTLE_GRACE / 2)
        assert state.get_action_transaction("open-child")["transaction_state"] == "applied"
        clock.advance(state._ACTION_SETTLE_GRACE / 2 + 0.01)
        view = state.get_action_transaction("open-child")
        assert view["transaction_state"] == "settled"
        if drained:
            assert state.acknowledge_action_events("open-child", view["delivery_end"])
        assert state.submit_command_with_ack(
            {"name": "act", "nonce": "child-icon", "reset_generation": 0, "args": {"label": "Icon"}}
        )[0]
        assert state.consume_command()["nonce"] == "child-icon"
        state.push_event(
            {
                "type": "command_result",
                "command": "act",
                "nonce": "open-child",
                "success": False,
                "execution_pending": False,
                "error": "Late native unwind",
            }
        )
        assert state.get_action_transaction("open-child")["transaction_state"] == "failed"
        assert state.get_action_transaction("child-icon")["transaction_state"] == "accepted"
        assert state._active_action_nonce == "child-icon"
    finally:
        state._durability.close()


@pytest.mark.parametrize("drained", [False, True])
def test_late_native_menu_failure_updates_original_not_successor_across_drain_state(drained: bool) -> None:
    state = GameState()
    state._ACTION_SETTLE_GRACE = 0
    command = {"name": "act", "args": {"index": 1}, "nonce": "prefs", "reset_generation": 0}
    assert state.submit_command_with_ack(command)[0]
    state.consume_command()
    state.push_event({"type": "command_result", "command": "act", "nonce": "prefs", "success": True, "execution_pending": True})
    state.push_event({"type": "screen_content", "screens": ["preferences"], "buttons": [{"label": "Return", "index": 1}]})
    state.push_event(
        {
            "type": "command_result",
            "command": "act",
            "nonce": "prefs",
            "success": True,
            "execution_pending": False,
            "navigation_entered": True,
            "resolved_as": "button",
            "interaction_type": "nav",
        }
    )
    state.push_event({"type": "game_state", "screen_buttons": [{"label": "Return", "index": 1}]})
    view = state.get_action_transaction("prefs")
    assert view["transaction_state"] == "settled"
    if drained:
        assert state.acknowledge_action_events("prefs", view["delivery_end"])
    assert state.submit_command_with_ack(dict(command, nonce="return"))[0]
    state.consume_command()
    state.push_event(
        {"type": "command_result", "command": "act", "nonce": "prefs", "success": False, "error": "Native menu unwound with an error"}
    )
    failed = state.get_action_transaction("prefs")
    assert failed["transaction_state"] == "failed" and failed["error"] == "Native menu unwound with an error"
    assert state._active_action_nonce == "return"
    assert state.get_action_transaction("return")["transaction_state"] == "accepted"


def test_queued_act_behind_receiptless_command_expires_and_reopens_admission() -> None:
    state = GameState()
    assert state.submit_command({"name": "save", "nonce": "sv", "args": {}})[0]
    assert state.consume_command()["nonce"] == "sv"
    ok, _, ack = state.submit_command_with_ack(
        {"name": "act", "nonce": "a1", "reset_generation": state.reset_generation, "args": {"label": "Stay"}, "decision_expires_at": time.time() + 600}
    )
    assert ok and ack["transaction_state"] == "accepted"
    state._act_transactions["a1"]["decision_deadline"] = time.monotonic() - 1
    state._expire_stale_transactions_locked()
    record = state._act_transactions["a1"]
    assert record["transaction_state"] == "failed" and record["reason"] == "decision_expired_before_dispatch"
    assert not record.get("dispatched") and record["outcome_unconfirmed"] is False
    assert [cmd["nonce"] for cmd in state.pending_commands] == ["sv"]
    ok2, _, ack2 = state.submit_command_with_ack(
        {"name": "act", "nonce": "a2", "reset_generation": state.reset_generation, "args": {"label": "Stay"}, "decision_expires_at": time.time() + 600}
    )
    assert ok2 and ack2["transaction_state"] == "accepted"


def test_queued_act_before_deadline_keeps_waiting_behind_command() -> None:
    state = GameState()
    state.submit_command({"name": "save", "nonce": "sv", "args": {}})
    state.consume_command()
    state.submit_command_with_ack(
        {"name": "act", "nonce": "a1", "reset_generation": state.reset_generation, "args": {"label": "Stay"}, "decision_expires_at": time.time() + 600}
    )
    state._expire_stale_transactions_locked()
    assert state._act_transactions["a1"]["transaction_state"] == "accepted"
    assert [cmd["nonce"] for cmd in state.pending_commands] == ["sv", "a1"]


def test_overdue_act_at_queue_head_retires_as_expired() -> None:
    state = GameState()
    ok, _, _ = state.submit_command_with_ack(
        {"name": "act", "nonce": "a1", "reset_generation": state.reset_generation, "args": {"label": "Stay"}, "decision_expires_at": time.time() + 600}
    )
    assert ok
    state._act_transactions["a1"]["decision_deadline"] = time.monotonic() - 1
    state._expire_stale_transactions_locked()
    assert state._act_transactions["a1"]["reason"] == "decision_expired_before_dispatch"
    assert state.pending_commands == []


def test_queued_act_without_expiry_receives_bounded_decision_age() -> None:
    state = GameState()
    ok, _, _ = state.submit_command_with_ack(
        {"name": "act", "nonce": "a1", "reset_generation": state.reset_generation, "args": {"label": "Stay"}}
    )
    assert ok
    deadline = state._act_transactions["a1"]["decision_deadline"]
    assert deadline is not None and deadline - time.monotonic() <= GameState._QUEUED_COMMAND_MAX_AGE + 1


def test_generic_commands_behind_receiptless_head_expire_unapplied_after_max_age() -> None:
    state = GameState()
    assert state.submit_command({"name": "save", "nonce": "sv", "args": {}})[0]
    assert state.consume_command()["nonce"] == "sv"
    assert state.submit_command({"name": "advance", "nonce": "adv", "args": {}})[0]
    state._expire_stale_transactions_locked()
    assert [c["nonce"] for c in state.pending_commands] == ["sv", "adv"]
    state._recent_command_nonces["adv"]["queued_at"] -= GameState._QUEUED_COMMAND_MAX_AGE + 1
    state._expire_stale_transactions_locked()
    assert [c["nonce"] for c in state.pending_commands] == ["sv"]
    receipt = [row for row in state.transcript if row.get("nonce") == "adv"][-1]
    assert receipt["success"] is False and receipt["reason"] == "queue_expired_before_dispatch"
    assert receipt["mutation_may_have_applied"] is False and receipt["retry_safe"] is True


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "reason,flag",
    [
        ("click_render_unconfirmed", "observation_unconfirmed"),
        ("drag_render_unconfirmed", "observation_unconfirmed"),
        ("timeline_superseded", "outcome_unconfirmed"),
    ],
)
def test_retired_uncertainty_needs_state_when_nested_in_transaction_wrapper(
    nested: bool, reason: str, flag: str
) -> None:
    from vnflight.action_outcome import action_verdict

    row: dict[str, Any] = {
        "action_nonce": "a",
        "transaction_state": "failed",
        "pending": False,
        "reason": reason,
        "delivery": "sent",
        flag: True,
    }
    result: dict[str, Any] = {"transaction": row} if nested else row
    verdict = action_verdict(result)
    assert (verdict.kind, verdict.recovery) == ("unconfirmed", "state")
    row.update(transaction_state="applied", pending=True)
    assert action_verdict(result).recovery == "wait"
