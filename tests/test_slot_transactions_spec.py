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


import errno
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace as NS
from typing import Any
import pytest
from hypothesis import settings, strategies as st
from vnflight import bridge as bridge_mod, client as client_mod, format as fmt_mod, mcp
from vnflight.action_outcome import action_outcome
from vnflight.bridge import BridgeHandler, GameState, SlotManager, TransactionJournalError
from vnflight.client import BridgeClient
from vnflight.durability import storage_error_text
from vnflight.format import build_wait_data, format_wait_text
from vnflight.handlers import HandlerContext, handle_recover_transport, handle_tool
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, transport_health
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
