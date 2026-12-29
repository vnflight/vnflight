"""Executable specification for slot command-queue, timeline-boundary, and bridge-clock recovery.

Split from ``tests/test_slot_transactions_spec.py`` (move-only Wave T1).
"""
from __future__ import annotations
from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
from vnflight.slot_transactions import decide_act_receipt
import errno
import re
from vnflight import handlers
from vnflight.action_outcome import action_outcome
from vnflight.bridge import TransactionJournalError
from vnflight.handlers import handle_recover_transport
from vnflight.shim_schema import shim_payload_error, transport_health

from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import patch
import pytest
from hypothesis import given, settings, strategies as st
from vnflight import bridge as bridge_mod
from vnflight.action_outcome import action_verdict
from vnflight.bridge import GameState, SlotManager
from vnflight.client import BridgeClient
from vnflight.jsonl_store import JsonlStore
from vnflight.shim_schema import reason_category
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
