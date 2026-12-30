"""Specification and property tests for ``vnflight.wait_reconcile`` and ``handlers`` seams.

Exercises transaction-view normalization, post-wait title/store-reset/stats
reconciliation, late-transcript rescue selection, synthetic & auto-taken choice
suppression, modal-stale & decision-data merging, multi-render story/status
composition, input guidance & confirmation-hook progress, transcript entry
rendering, and rewind-landing assembly with zero sockets and zero sleeps.
"""
from __future__ import annotations
from vnflight import act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface

from pathlib import Path
from typing import Any

from hypothesis import given, strategies as st
import pytest

from vnflight import format as fmt_mod
from vnflight import handlers
from vnflight import wait_reconcile as wr
from vnflight.handlers import HandlerContext

from in_memory_bridge_transport import InMemoryBridgeTransport


# ---------------------------------------------------------------------------
# 1. Transaction view, readback reconciliation & terminal normalization
# ---------------------------------------------------------------------------


def test_wr01_transaction_view_and_readback_reconciliation() -> None:
    assert wr._transaction_view(None) is None
    assert wr._transaction_view({}) is None
    assert wr._transaction_view("bad") is None
    view = wr._transaction_view({
        "action_nonce": "n1",
        "transaction_state": "settled",
        "settled_pending": {"id": "p1"},
        "settled_screen": {"buttons": []},
        "events": [{"_seq": 1}],
        "label": "Go",
    })
    assert view == {"action_nonce": "n1", "transaction_state": "settled", "label": "Go"}

    wr._reconcile_readback_fields("not-a-dict")  # type: ignore[arg-type]
    obs = {"readback_status": "observed", "readback_reason": "stale", "final_position": [1, 2]}
    wr._reconcile_readback_fields(obs)
    assert "readback_reason" not in obs and obs["final_position"] == [1, 2]

    for st_name in ("unavailable", "pending"):
        unav = {
            "readback_status": st_name,
            "readback_reason": "missing",
            "final_position": [1, 2],
            "observed_value": 0.5,
        }
        wr._reconcile_readback_fields(unav)
        assert (
            "final_position" not in unav
            and "observed_value" not in unav
            and unav["readback_reason"] == "missing"
        )

    other = {"readback_status": "none", "final_position": [3, 4], "observed_value": 0.2}
    wr._reconcile_readback_fields(other)
    assert other["final_position"] == [3, 4] and other["observed_value"] == 0.2


def test_wr02_surface_external_link_uncertainty_and_transaction_recovery() -> None:
    no_link: dict[str, Any] = {"external_link_returned": False, "opened": False, "outcome_unconfirmed": True}
    wr._surface_external_link_uncertainty(no_link)
    assert "warning" not in no_link

    opened_link: dict[str, Any] = {"external_link_returned": True, "opened": True, "outcome_unconfirmed": True}
    wr._surface_external_link_uncertainty(opened_link)
    assert "warning" not in opened_link

    confirmed_link: dict[str, Any] = {"external_link_returned": True, "opened": False}
    wr._surface_external_link_uncertainty(confirmed_link)
    assert "warning" not in confirmed_link

    res_direct: dict[str, Any] = {
        "external_link_returned": True,
        "opened": False,
        "outcome_unconfirmed": True,
        "warning": "Existing tail.",
    }
    wr._surface_external_link_uncertainty(res_direct)
    assert res_direct["warning"].startswith("The external URL was not opened.")
    assert res_direct["warning"].endswith("Existing tail.")
    before_repeat = res_direct["warning"]
    wr._surface_external_link_uncertainty(res_direct)
    assert res_direct["warning"] == before_repeat

    res_tx: dict[str, Any] = {
        "external_link_returned": True,
        "opened": False,
        "transaction": {"outcome_unconfirmed": True},
    }
    wr._surface_external_link_uncertainty(res_tx)
    assert "do not repeat the action just to open the URL." in res_tx["warning"]

    recovered = wr._transaction_from_result({
        "action_nonce": "n9",
        "action_id": 4,
        "transaction_state": "settled",
        "transaction_pending": False,
        "pending": "1. Choice text",
        "extra_ignored": 123,
    })
    assert recovered == {
        "action_nonce": "n9",
        "action_id": 4,
        "transaction_state": "settled",
        "pending": False,
    }
    assert "pending" not in wr._transaction_from_result({"action_nonce": "n9", "transaction_pending": "no"})


def test_wr03_normalize_terminal_act_result_clicks_drags_and_warnings() -> None:
    settled: dict[str, Any] = {"transaction_state": "settled", "ok": True, "success": True}
    wr._normalize_terminal_act_result(settled)
    assert settled["ok"] is True and settled["success"] is True

    for prefix in (
        "The choice resolved, waiting",
        "The action was accepted, but its result is still settling.",
        "Available output is shown.",
        "The successor menu is visible, but the prior action is still settling.",
        "The transaction is still settling.",
        "The action was submitted, but execution is not confirmed.",
    ):
        r_warn: dict[str, Any] = {
            "transaction_state": "failed",
            "ok": True,
            "success": True,
            "warning": prefix,
            "status": "accepted",
            "message": "Command 'act' submitted.",
            "pending": True,
            "execution_pending": True,
        }
        wr._normalize_terminal_act_result(r_warn)
        assert (
            r_warn["ok"] is False
            and r_warn["success"] is False
            and "warning" not in r_warn
            and r_warn["status"] == "failed"
            and r_warn["message"] == "Command 'act' failed."
            and r_warn["pending"] is False
            and r_warn["transaction_pending"] is False
            and r_warn["execution_pending"] is False
        )

    keep_warn: dict[str, Any] = {
        "transaction_state": "rejected",
        "warning": "Custom warning",
        "status": "HP: 10 (+2)",
        "pending": "1. Choice",
        "action_nonce": "n1",
        "transaction": {"action_nonce": "n1", "reason": "stale_surface", "pending": True, "execution_pending": True},
    }
    wr._normalize_terminal_act_result(keep_warn)
    assert (
        keep_warn["warning"] == "Custom warning"
        and keep_warn["status"] == "HP: 10 (+2)"
        and keep_warn["pending"] == "1. Choice"
        and keep_warn["reason"] == "stale_surface"
        and keep_warn["transaction"]["pending"] is False
        and keep_warn["transaction"]["execution_pending"] is False
    )


def test_wr03b_normalize_terminal_unconfirmed_observation_drag_vs_click() -> None:
    drag_res: dict[str, Any] = {
        "action_nonce": "nd",
        "transaction_state": "failed",
        "click_executed": True,
        "transaction": {
            "action_nonce": "nd",
            "operation": "drag",
            "observation_unconfirmed": True,
            "gesture_completed": True,
            "error": "drag frame lost",
        },
    }
    wr._normalize_terminal_act_result(drag_res)
    assert (
        drag_res["observation_unconfirmed"] is True
        and drag_res["outcome_confirmed"] is False
        and drag_res["retry_safe"] is False
        and drag_res["gesture_completed"] is True
        and "click_executed" not in drag_res
        and drag_res["error"] == "drag frame lost"
        and "do not repeat this drag" in drag_res["message"]
    )

    click_res: dict[str, Any] = {
        "action_nonce": "nc",
        "transaction_state": "failed",
        "transaction": {
            "action_nonce": "nc",
            "operation": "act",
            "observation_unconfirmed": True,
            "error": "click frame lost",
        },
    }
    wr._normalize_terminal_act_result(click_res)
    assert (
        click_res["execution_applied"] is True
        and click_res["click_executed"] is True
        and click_res["observation_unconfirmed"] is True
        and click_res["outcome_confirmed"] is False
        and click_res["retry_safe"] is False
        and click_res["error"] == "click frame lost"
        and "The click ran; its result was not observed directly." in click_res["message"]
    )


def test_wr04_apply_transaction_output_success() -> None:
    empty: dict[str, Any] = {"ok": True}
    wr._apply_transaction_to_output(empty, None)
    assert empty == {"ok": True}

    out_lookup: dict[str, Any] = {
        "ok": False,
        "success": False,
        "reason": "transaction_read_timeout",
        "error": "lookup err",
        "outcome_unconfirmed": True,
        "transaction": {"transaction_state": "acceptance_unknown", "error": "lookup err", "reason": "transaction_read_timeout"},
    }
    wr._apply_transaction_to_output(
        out_lookup,
        {"action_nonce": "n-lkp", "transaction_state": "settled", "pending": False},
    )
    assert "reason" not in out_lookup and "error" not in out_lookup and "ok" not in out_lookup

    out_rec: dict[str, Any] = {
        "reason": "shim_result_unconfirmed",
        "error": "old err",
        "recovery_required": True,
        "outcome_unconfirmed": True,
        "retry_safe": False,
        "transaction": {"transaction_state": "executing"},
    }
    tx_applied: dict[str, Any] = {
        "action_nonce": "n-rec",
        "transaction_state": "applied",
        "pending": True,
        "recovery_required": True,
        "reason": "shim_result_unconfirmed",
        "error": "old err",
        "readback_status": "observed",
        "readback_reason": "drop",
    }
    wr._apply_transaction_to_output(out_rec, tx_applied)
    assert (
        out_rec["ok"] is True
        and out_rec["success"] is True
        and out_rec["transaction_pending"] is True
        and "recovery_required" not in out_rec
        and "outcome_unconfirmed" not in out_rec
        and "reason" not in out_rec
        and "error" not in out_rec
        and "readback_reason" not in out_rec
    )


def test_wr04_apply_transaction_output_retry() -> None:
    out_drag_fail: dict[str, Any] = {"reason": "shim_result_unconfirmed", "recovery_required": True, "retry_safe": False}
    tx_drag_fail: dict[str, Any] = {
        "action_nonce": "n-df",
        "operation": "drag",
        "transaction_state": "failed",
        "retry_safe": False,
        "error": "native drag error",
    }
    wr._apply_transaction_to_output(out_drag_fail, tx_drag_fail)
    assert (
        out_drag_fail["ok"] is False
        and out_drag_fail["retry_safe"] is False
        and out_drag_fail["error"] == "native drag error"
    )

    out_still_rec: dict[str, Any] = {"ok": True, "success": True}
    wr._apply_transaction_to_output(
        out_still_rec,
        {"action_nonce": "n-open", "transaction_state": "executing", "recovery_required": True, "reason": "hung"},
    )
    assert (
        out_still_rec["ok"] is False
        and out_still_rec["recovery_required"] is True
        and out_still_rec["outcome_unconfirmed"] is True
        and out_still_rec["retry_safe"] is False
        and out_still_rec["reason"] == "hung"
        and "Native execution is unconfirmed." in out_still_rec["error"]
    )


# ---------------------------------------------------------------------------
# 2. Title guidance, transport suspension, store resets & stats reconciliation
# ---------------------------------------------------------------------------


def test_wr05_open_menu_page_and_title_guidance_variants() -> None:
    assert wr._has_open_menu_page(None) is False
    assert wr._has_open_menu_page([
        {"is_selected": True, "disabled": True, "actions": ["ShowMenu"]}
    ]) is True
    assert wr._has_open_menu_page([
        {"is_selected": True, "disabled": True, "actions": ["Preference"]}
    ]) is False
    assert wr._has_open_menu_page([{"screen": "preferences", "actions": ["Preference"]}]) is True
    assert wr._has_open_menu_page([
        {"screen": "navigation", "actions": ["Return"]},
        {"screen": "navigation", "actions": ["ShowMenu"]},
    ]) is True
    assert wr._has_open_menu_page([{"screen": "navigation", "actions": ["Return"]}]) is False

    out_false: dict[str, Any] = {}
    wr._add_title_guidance(out_false, {}, [{"id": "s1", "label": "Start", "actions": ["Start"]}], drawn=False)
    assert "warning" not in out_false

    out_label: dict[str, Any] = {}
    btn_start = {"id": "btn_start", "label": "New Game", "screen": "main_menu", "actions": ["Start"]}
    wr._add_title_guidance(
        out_label,
        {"_screen_texts": ["Title Heading"]},
        [btn_start],
    )
    assert "New Game" in out_label["warning"] and "_title_start_id" not in out_label

    out_digit: dict[str, Any] = {}
    btn_digit = {"id": "btn_1", "label": "1", "screen": "main_menu", "actions": ["Start"]}
    wr._add_title_guidance(out_digit, {}, [btn_digit])
    assert out_digit["_title_start_id"] == "btn_1" and out_digit["warning"] == wr._title_wait_hint()

    out_splash_skip: dict[str, Any] = {"text": "Opening narration"}
    wr._add_title_guidance(
        out_splash_skip,
        {"story": [{"text": "Opening"}]},
        [{"id": "s1", "label": "Start", "screen": "custom", "actions": ["Start"]}],
    )
    assert "warning" not in out_splash_skip

    out_start_menu: dict[str, Any] = {"text": "Splash"}
    wr._add_title_guidance(
        out_start_menu,
        {},
        [
            {"id": "s1", "label": "Start", "screen": "title", "actions": ["Start"]},
            {"id": "q1", "label": "Quit", "screen": "title", "actions": ["Quit"]},
            {"id": "b1", "label": "Back", "screen": "title", "actions": ["ShowMenu"]},
        ],
    )
    assert "Start" in out_start_menu["warning"]

    out_returned: dict[str, Any] = {"text": "The End", "endings": [{"id": "e1"}]}
    wr._add_title_guidance(
        out_returned,
        {},
        [{"id": "c1", "label": "Credits", "screen": "custom", "actions": ["NullAction"]}],
        drawn=True,
    )
    assert out_returned["warning"] == wr._title_wait_hint()


def test_wr06_transport_suspension_store_resets_and_stats_reconciliation() -> None:
    out_ok: dict[str, Any] = {}
    wr._surface_transport_suspension(out_ok, {"state": "healthy"})
    assert "transport" not in out_ok
    out_deg: dict[str, Any] = {}
    wr._surface_transport_suspension(
        out_deg, {"state": "suspended", "reason": "delivery_failed", "suspension_id": "s1"}
    )
    assert "transport" in out_deg and out_deg["transport"]["message"]

    events = [
        {"type": "stats_update", "changed": {"hp": 4, "_priv": 1}},
        {"type": "stats_update", "changed": {"hp": 5}},
        {"type": "stats_update", "changed": {"hp": 0}},
        {"type": "inventory_update", "inventory": [{"name": "Key", "quantity": 1}], "baseline_unchanged": True},
        {"type": "inventory_update", "inventory": ["StarterItem"]},
        {"type": "inventory_update", "inventory": ["wrong"], "post_terminal": True},
    ]
    data_res = fmt_mod.build_wait_data(events)
    wr._suppress_title_return_store_resets(
        data_res,
        {"stats": {"hp": 5}, "inventory": [{"name": "Key", "quantity": 1}]},
        events=events,
    )
    assert data_res["status"]["stats"][0]["value"] == 5
    assert data_res["status"]["inventory"] and data_res["status"].get("inventory_current") is True

    empty_reset_events = [
        {"type": "stats_update", "changed": {"hp": 0}},
        {"type": "inventory_update", "inventory": ["StarterItem"]},
    ]
    data_empty = fmt_mod.build_wait_data(empty_reset_events)
    wr._suppress_title_return_store_resets(
        data_empty,
        {"stats": {"hp": 5}, "inventory": []},
        events=empty_reset_events,
    )
    assert "status" not in data_empty

    stat_data: dict[str, Any] = {"status": {"stats": [{"stat": "hp", "value": 3, "delta": -1}]}}
    wr._reconcile_status_stats_with_current(
        stat_data,
        {"stats": {"hp": 7}},
        events=[{"type": "stats_update", "_ts": 10.0, "changed": {"hp": 3}}],
        game_state={"_stats_ts": 10.0},
    )
    assert stat_data["status"]["stats"][0]["value"] == 3 and stat_data["status"]["stats"][0]["delta"] == -1
    wr._reconcile_status_stats_with_current(
        stat_data,
        {"stats": {"hp": 7}},
        events=[{"type": "stats_update", "_ts": 10.0, "changed": {"hp": 3}}],
        game_state={"_stats_ts": 10.5},
    )
    assert stat_data["status"]["stats"][0] == {"stat": "hp", "value": 7}


# ---------------------------------------------------------------------------
# 3. Late transcript rescue, synthetic/auto-taken choices & decision merging
# ---------------------------------------------------------------------------


def test_wr07_late_transcript_rescue_and_rescued_filtering() -> None:
    assert wr.compute_late_transcript_anchor_seq(
        [{"type": "stats_update", "_seq": 9}], cursor=4, has_decision_surface=True
    ) == 4
    assert wr.compute_late_transcript_anchor_seq(
        [{"type": "dialogue", "_seq": 7}], cursor=4, has_decision_surface=True
    ) == 7
    assert wr.compute_late_transcript_anchor_seq(
        [], cursor=True, has_decision_surface=True
    ) == 0

    transcript = [
        {"_seq": 5, "type": "narration", "text": "old"},
        {"_seq": 6, "type": "narration", "text": "already-seen"},
        {"_seq": 7, "type": "narration", "text": "already-rescued"},
        {"_seq": 8, "type": "stats_update", "changed": {"hp": 1}},
        {"_seq": 9, "type": "choice_request", "id": "req-1"},
        {"_seq": 10, "type": "dialogue", "text": "trailing-answer"},
        {"_seq": 11, "type": "notification", "text": "toast-fence"},
        {"_seq": 12, "type": "narration", "text": "behind-toast"},
    ]
    picked = wr.select_late_transcript_candidates(
        transcript,
        last_seq=5,
        seen_seqs={6},
        rescued_seqs={7},
        pending_id="req-1",
    )
    assert [e["_seq"] for e in picked] == [10]

    assert wr.select_late_transcript_candidates(
        [{"_seq": 6, "type": "choice_resolved", "request_id": "req-1"}, {"_seq": 7, "type": "narration", "text": "after"}],
        last_seq=5, seen_seqs=set(), rescued_seqs=set(), pending_id="req-1",
    ) == []
    assert wr.select_late_transcript_candidates(
        [{"_seq": 6, "type": "choice_request", "id": "req-2"}, {"_seq": 7, "type": "narration", "text": "after"}],
        last_seq=5, seen_seqs=set(), rescued_seqs=set(), pending_id="req-1",
    ) == []

    trimmed = wr.trim_rescued_transcript_seqs(set(range(1, 520)), [520, 521])
    assert len(trimmed) == 256 and min(trimmed) == 266 and max(trimmed) == 521

    assert wr.filter_already_rescued_events([{"_seq": 3}], set()) is None
    assert wr.filter_already_rescued_events([{"_seq": 3}], {9}) is None
    assert wr.filter_already_rescued_events(
        [{"_seq": 3, "text": "drop"}, {"_seq": 4, "text": "keep"}], {3}
    ) == [{"_seq": 4, "text": "keep"}]


def test_wr08_synthetic_choice_and_auto_taken_suppression() -> None:
    d_synth: dict[str, Any] = {
        "pending": {"type": "choice"},
        "_pending_raw": {"type": "choice_request", "id": "", "choices": [{"label": "Go"}, {"label": "Stay"}]},
    }
    tx_match = {
        "transaction_state": "settled",
        "resolved_as": "choice",
        "initial_request_id": "req-init",
        "initial_request_signature": '{"choices": [{"label": "Go"}, {"label": "Stay"}]}',
    }
    d_keep_id = {
        "pending": {"type": "choice"},
        "_pending_raw": {"type": "choice_request", "id": "req-new", "choices": [{"label": "Go"}, {"label": "Stay"}]},
    }
    wr._suppress_resolved_synthetic_choice(d_keep_id, tx_match)
    assert "pending" in d_keep_id
    wr._suppress_resolved_synthetic_choice(d_synth, tx_match)
    assert "pending" not in d_synth and "_pending_raw" not in d_synth

    taken = wr.collect_data_auto_taken_labels({"earlier"}, {"status": {"auto_skipped": ["I Look Closer"]}})
    assert "earlier" in taken and fmt_mod._normalize_label("I Look Closer") in taken

    d_auto: dict[str, Any] = {
        "_pending_raw": {"_auto_advancing": True},
        "pending": {"type": "choice", "choices": [{"label": "I look closer"}]},
    }
    assert wr._drop_auto_taken_scene_row(d_auto, {"other"}) is False
    assert wr._drop_auto_taken_scene_row(d_auto, taken) is True
    assert "pending" not in d_auto

    act_res: dict[str, Any] = {
        "wait": {"_story_render_sections": [{"auto_taken_label": "Move on"}]},
        "_data": {
            "_pending_raw": {"_auto_advancing": True},
            "pending": {"type": "choice", "choices": [{"label": "Move on"}]},
        },
        "pending": "1: Move on",
    }
    assert wr.apply_drop_auto_taken_from_act_result(act_res, set()) is True
    assert "pending" not in act_res and act_res.get("story_continues") is True

    assert wr.should_forget_auto_taken_at_decision({
        "_pending_raw": {"_auto_advancing": True},
        "pending": {"type": "choice", "choices": [{"label": "Auto"}]},
    }) is False
    assert wr.should_forget_auto_taken_at_decision({
        "_pending_raw": {},
        "pending": {"type": "choice", "choices": [{"label": "Real choice"}]},
    }) is True
    assert wr.should_forget_auto_taken_at_decision({
        "pending": {"type": "input"},
    }) is True


def test_wr09_modal_stale_clear_screen_text_and_decision_merge() -> None:
    assert wr._modal_panel_screen_is_stale({"modal_overlay_screens": []}, {"modal_overlay_screens": []}) is False
    assert wr._modal_panel_screen_is_stale(
        {"modal_overlay_screens": []}, {"modal_overlay_screens": ["log_panel"], "overlay_active": True}
    ) is True
    assert wr._modal_panel_screen_is_stale(
        {"modal_overlay_screens": ["log_panel"], "overlay_active": True},
        {"modal_overlay_screens": ["log_panel"], "overlay_active": True},
    ) is False

    data_modal: dict[str, Any] = {
        "story": [
            {"source": "screen_text", "_screen_tags": ["old_popup"], "text": "Old popup"},
            {"source": "screen_text", "_screen_tags": ["keep_prompt"], "text": "Keep prompt"},
            {"source": "screen_text", "passive_overlay_snapshot": True, "text": "Terminal row"},
            {"source": "dialogue", "text": "Spoken"},
        ],
        "_overlay_active": True,
        "_screen_texts": ["Old panel"],
    }
    wr._clear_stale_screen_text_for_current_decision(
        data_modal, {"pending": {"type": "choice"}}, modal_panel_open=True
    )
    assert len(data_modal["story"]) == 4 and data_modal["_overlay_active"] is True

    wr._clear_stale_screen_text_for_current_decision(
        data_modal,
        {"pending": {"type": "choice"}, "_live_prompt_screens": ["keep_prompt"]},
        modal_panel_open=False,
    )
    assert [r["text"] for r in data_modal["story"]] == ["Old popup", "Keep prompt", "Terminal row", "Spoken"]
    assert "_overlay_active" not in data_modal and "_screen_texts" not in data_modal

    rest_raw = {
        "status": "running",
        "restoration": {"restore_id": "r1", "ready": False},
        "pending_request": {"id": "p1", "type": "choice_request", "choices": ["A"]},
        "game_state": {"choices": ["A"]},
        "screen": {"buttons": [{"id": "b1", "label": "B"}]},
    }
    built_rest = wr._build_decision_state_data(rest_raw)
    assert "pending" not in built_rest and built_rest["_restoration"]["restore_id"] == "r1"

    wait_d: dict[str, Any] = {
        "status": {"stats": [{"stat": "hp", "value": 9}]},
        "pending": {"id": "old"},
        "_pending_raw": {"id": "old"},
        "_screen_text_owners": ["old_owner"],
        "_footer": "  HP 9",
    }
    wr._merge_decision_data(
        wait_d,
        {"_screen_texts": ["New text"], "stats": {"hp": 5}, "_stats_summary": "HP 5"},
        replace_pending=True,
    )
    assert (
        "pending" not in wait_d
        and "_screen_text_owners" not in wait_d
        and "_footer" not in wait_d
    )

    wait_footer: dict[str, Any] = {"status": {"stats": [{"stat": "hp", "value": 5}]}}
    wr._merge_decision_data(wait_footer, {"stats": {"hp": 5}, "_stats_summary": "HP 5"})
    assert wait_footer["_footer"] == "  HP 5"


def test_wr10_unnamed_merge_observations_and_closed_stream_process() -> None:
    assert wr.decide_unnamed_pending_merge(
        {"buttons": [{"id": "b1"}]}, {}, unnamed_labels=[], acted_id=None
    ) is True
    assert wr.decide_unnamed_pending_merge(
        {}, {"_pending_raw": {"id": "req-1", "choices": [{"label": "A"}]}},
        unnamed_labels=wr._numbered_choice_labels([{"label": "A"}]),
        acted_id="req-1",
    ) is False
    assert wr.decide_unnamed_pending_merge(
        {}, {"_pending_raw": {"id": "req-2", "choices": [{"label": "A"}]}},
        unnamed_labels=wr._numbered_choice_labels([{"label": "A"}]),
        acted_id="req-1",
    ) is True

    assert wr._same_observation("a", {"_seq": 1}) is False
    assert wr._same_observation({"_seq": 4, "x": 1}, {"_seq": 4, "x": 2}) is True
    assert wr._same_observation({"_seq": 4}, {"_seq": 5}) is False
    assert wr._same_observation({"a": 1}, {"a": 1}) is True

    live_d = {"pending": 1, "buttons": 2, "unread_story": True, "playback_status": {"a": 1}, "story": ["keep"]}
    wr._strip_live_surface(live_d)
    assert live_d == {"story": ["keep"]}

    d_open = {"stream_closed": False}
    assert wr.resolve_closed_stream_process(d_open, "gone") is None
    d_gone: dict[str, Any] = {"stream_closed": True, "lifecycle": [{"type": "process_gone"}]}
    assert wr.resolve_closed_stream_process(d_gone, None) == "gone" and d_gone["process"] == "gone"
    d_res: dict[str, Any] = {
        "stream_closed": True,
        "lifecycle": [{"type": "reservation_ended", "process": "exiting"}],
    }
    assert wr.resolve_closed_stream_process(d_res, None) == "exiting"
    d_fallback: dict[str, Any] = {"stream_closed": True, "lifecycle": []}
    assert wr.resolve_closed_stream_process(d_fallback, None) is None and d_fallback["process"] == "unconfirmed"


# ---------------------------------------------------------------------------
# 4. Multi-render composition, status coalescing & story sections
# ---------------------------------------------------------------------------


def test_wr11_merge_status_output_and_delivery_gap_carrying() -> None:
    assert wr._merge_status_output(None, "HP: 5") == "HP: 5"
    assert wr._merge_status_output("HP: 5", None) == "HP: 5"
    assert wr._merge_status_output("HP: 5", "HP: 5") == "HP: 5"
    assert wr._merge_status_output("HP: 5  ", "  MP: 3") == "HP: 5\nMP: 3"
    assert wr._merge_status_output({"stats": [{"stat": "hp", "value": 5}]}, "waiting") == {
        "stats": [{"stat": "hp", "value": 5}]
    }
    assert wr._merge_status_output("waiting", {"stats": [{"stat": "hp", "value": 5}]}) == {
        "stats": [{"stat": "hp", "value": 5}]
    }

    s1 = {
        "stats": [{"stat": "hp", "value": 5, "delta": 2}],
        "inventory": ["Old"],
        "inventory_current": True,
        "notes": ["a"],
    }
    s2 = {
        "stats": [{"stat": "hp", "value": 5, "delta": 2}, {"stat": "hp", "value": 7}, {"stat": "mp", "value": 3, "delta": 1}],
        "inventory": ["New"],
        "notes": ["a", "b"],
    }
    merged = wr._merge_status_output(s1, s2)
    assert merged["inventory"] == ["New"] and "inventory_current" not in merged
    assert merged["stats"] == [{"stat": "hp", "value": 7}, {"stat": "mp", "value": 3, "delta": 1}]
    assert merged["notes"] == ["a", "b"]

    res: dict[str, Any] = {
        "delivery_gaps": [{"_occurrence_id": "g1", "text": "Gap 1"}],
        "control_notices": [{"text": "Notice 1"}],
        "endings": [{"seq": 10, "id": "e1"}],
        "command_results": [{"command": "save", "nonce": "n1", "success": False, "late_command_result": True, "error": "Save failed"}],
    }
    wait_r: dict[str, Any] = {
        "delivery_gaps": [{"_occurrence_id": "g1", "text": "Gap 1"}, {"_occurrence_id": "g2", "text": "Gap 2"}],
        "control_notices": [{"text": "Notice 1"}, {"text": "Notice 2"}],
        "endings": [{"seq": 10, "id": "e1"}, {"seq": 11, "id": "e2"}],
        "command_results": [{"command": "save", "nonce": "n2", "success": False, "late_command_result": True, "error": "Disk full"}],
    }
    wr._carry_delivery_gaps(res, wait_r)
    wr._set_command_results(res, wr._merged_command_results(res, wait_r))
    assert len(res["delivery_gaps"]) == 2 and "Gap 2" in res["delivery_note"]
    assert len(res["control_notices"]) == 2 and "Notice 2" in res["control_notice"]
    assert [e["seq"] for e in res["endings"]] == [10, 11]
    assert len(res["command_results"]) == 2 and res.get("command_result_note")


def test_wr12_complete_and_merge_followup_story_sections_and_co_terminal() -> None:
    out_plan = {
        "text": "Missing prologue\nFirst beat\nInterlude\nSecond beat\nEpilogue",
        "_story_render_sections": [
            {"channel": "text", "text": "First beat", "_bridge_seq": 10},
            {"channel": "text", "text": "Second beat", "_bridge_seq": 20},
        ],
    }
    completed = wr._complete_story_sections(out_plan)
    assert [s["text"] for s in completed] == [
        "Missing prologue",
        "First beat",
        "Interlude",
        "Second beat",
        "Epilogue",
    ]

    merged = wr._merge_followup_story_sections(
        [
            {"channel": "text", "text": "Line A", "_bridge_seq": 1},
            {"channel": "text", "text": "Line B", "_bridge_seq": 2},
        ],
        [
            {"channel": "text", "text": "Line A\nInserted before B\nLine B\nAppended tail"},
            {"channel": "text", "text": "Line C", "_bridge_seq": 3},
        ],
    )
    assert [s["text"] for s in merged] == [
        "Line A",
        "Inserted before B",
        "Line B",
        "Appended tail",
        "Line C",
    ]

    tail = "\n".join([
        "A very long first shared scene sentence that exceeds forty characters easily.",
        "A second substantial shared dialogue line in the same continuous beat.",
        "A third concluding shared narration sentence right before the choice.",
    ])
    assert wr._is_co_terminal_older_story_snapshot(
        tail,
        [{"channel": "text", "text": tail, "occurrence_ids": ["occ-1"]}],
        "Earlier history line\n" + tail,
        [{"channel": "text", "text": "Earlier history line\n" + tail}],
    ) is True
    assert wr._is_co_terminal_older_story_snapshot(
        tail,
        [{"channel": "text", "text": tail, "occurrence_ids": ["occ-1"]}],
        "Fresh replay line",
        [{"channel": "text", "text": "Fresh replay line", "occurrence_ids": ["occ-2"]}],
    ) is False


def test_wr13_adopt_render_keeping_story_and_rejected_occurrences() -> None:
    with pytest.raises(ValueError, match="rejected render cannot replace"):
        handlers._merge_newer_render({}, {}, keep_story=False, adopt_state=False)

    base: dict[str, Any] = {
        "text": "Spoken opening",
        "story": [{"type": "dialogue", "text": "Spoken opening", "_occurrence_id": "s1"}],
        "_story_rows": [{"type": "dialogue", "text": "Spoken opening", "_occurrence_id": "s1"}],
        "status": "HP: 4",
        "_data": {"status": {"stats": [{"stat": "hp", "value": 4}]}, "_overlay_active": True, "_overlay_snapshot_identity": "ov-1"},
        "_story_render_sections": [
            {"channel": "screen_text", "text": "Panel v1"},
            {"channel": "text", "text": "Spoken opening", "_bridge_seq": 2},
        ],
    }
    newer: dict[str, Any] = {
        "text": "Spoken continuation",
        "story": [{"type": "narration", "text": "Spoken continuation", "_occurrence_id": "s2"}],
        "_story_rows": [{"type": "narration", "text": "Spoken continuation", "_occurrence_id": "s2"}],
        "screen_text": "Panel v2",
        "pending": "1. Proceed",
        "status": "MP: 2",
        "_data": {"status": {"stats": [{"stat": "mp", "value": 2}]}, "_overlay_active": True, "_overlay_snapshot_identity": "ov-1"},
        "_story_render_sections": [
            {"channel": "text", "text": "Spoken continuation", "_bridge_seq": 5},
        ],
    }
    handlers._merge_newer_render(base, newer, keep_story=True, adopt_state=True)
    assert "Spoken opening" in base["text"] and "Spoken continuation" in base["text"]
    assert base["pending"] == "1. Proceed"
    assert "HP: 4" in base["status"] and "MP: 2" in base["status"]

    rej_target: dict[str, Any] = {
        "text": "Initial line",
        "pending": "1. Stay here",
        "story": [{"type": "narration", "text": "Initial line", "_occurrence_id": "o1"}],
        "_story_rows": [{"type": "narration", "text": "Initial line", "_occurrence_id": "o1"}],
    }
    rej_wait: dict[str, Any] = {
        "text": "Rescued NVL beat",
        "pending": "1. Wrong menu",
        "story": [
            {"type": "narration", "text": "Rescued NVL beat", "_occurrence_id": "o2"},
            {"type": "narration", "source": "screen_text", "text": "Droppable panel"},
        ],
        "_data": {"story": [{"type": "narration", "source": "narration", "text": "Rescued NVL beat"}]},
    }
    handlers._merge_newer_render(rej_target, rej_wait, keep_story=True, adopt_state=False)
    assert rej_target["pending"] == "1. Stay here"
    assert "Rescued NVL beat" in rej_target["text"]
    assert rej_target[wr._SCRIPT_STORY_MARKER] is True


# ---------------------------------------------------------------------------
# 5. Input guidance, confirm-hook progress, transcript entries & rewind landing
# ---------------------------------------------------------------------------


def test_wr14_input_guidance_and_confirm_hook_progress_reconciliation() -> None:
    assert wr._with_input_guidance({"success": True, "reason": "input_outcome_unknown"}) == {
        "success": True,
        "reason": "input_outcome_unknown",
    }
    g_unk = wr._with_input_guidance({"reason": "input_outcome_unknown", "request_id": "inp-1"})
    assert "(request_id inp-1)" in g_unk["warning"]

    g_pend = wr._with_input_guidance({
        "reason": "input_confirmation_pending",
        "input_pending": True,
        "accepted": True,
        "request_id": "inp-2",
        "message": "Waiting for native confirmation",
    })
    assert "warning" not in g_pend and g_pend["message"].endswith("(request_id inp-2)")

    g_user = wr._with_input_guidance({
        "reason": "input_resolved_by_user",
        "message": "The user completed this input; that value is authoritative.",
    })
    assert g_user["warning"] == g_user["message"]

    res_hook: dict[str, Any] = {
        "request_id": "inp-1",
        "input_nonce": "in1",
        "auto_confirm_nonce": "hk-1",
        "auto_confirm_unconfirmed": True,
        "auto_confirm_message": "Confirm uncertain",
        "_after_input_text": {"command": "after_input_text", "nonce": "hk-1", "pending": True, "secret": "drop"},
        "command_results": [
            {"command": "after_input_text", "nonce": "hk-other", "success": True, "click_executed": True},
            {"command": "after_input_text", "nonce": "hk-1", "success": True, "click_executed": True},
        ],
    }
    assert wr._late_input_confirmation(res_hook)["nonce"] == "hk-1"

    wr._clear_input_confirm_alarm_after_progress(
        res_hook,
        {
            "_data": {"pending": {"type": "choice", "choices": [{"label": "Next choice"}]}},
            "command_results": [{"command": "after_input_text", "nonce": "hk-1", "success": True}],
        },
    )
    assert (
        res_hook["auto_confirm_superseded"] == "unconfirmed"
        and "auto_confirm_unconfirmed" not in res_hook
        and res_hook["auto_confirm_skipped"] == "input_progressed"
        and "secret" not in res_hook["auto_confirm_receipt"]
    )

    res_open: dict[str, Any] = {
        "request_id": "inp-1",
        "input_nonce": "in1",
        "auto_confirm_unconfirmed": True,
    }
    wr._clear_input_confirm_alarm_after_progress(
        res_open,
        {"_data": {"pending": {"type": "input", "id": "inp-2"}}, "command_results": []},
    )
    assert res_open["auto_confirm_after_progress"] is True and res_open["auto_confirm_unconfirmed"] is True


def test_wr15_transcript_cursor_and_rendered_transcript_entries() -> None:
    base_row = {"_seq": 5, "type": "choice_request", "id": "c1", "choices": ["A", "B"]}
    cur_orig = wr._transcript_event_cursor(base_row)
    stamped = dict(
        base_row,
        full_items=[{"label": "A"}, {"label": "B"}],
        _post_render_items=True,
        _pre_render_full_items=None,
        _pre_render_had_items=False,
    )
    assert wr._transcript_event_cursor(stamped) == cur_orig

    had_items = dict(base_row, full_items=[{"label": "A"}])
    cur_had = wr._transcript_event_cursor(had_items)
    stamped_had = dict(
        had_items,
        full_items=[{"label": "A"}, {"label": "B"}],
        _post_render_items=True,
        _pre_render_full_items=[{"label": "A"}],
        _pre_render_had_items=True,
    )
    assert wr._transcript_event_cursor(stamped_had) == cur_had

    events = [
        {"_seq": 1, "type": "choice_request", "id": "c1", "choices": ["Go"]},
        {"_seq": 2, "type": "game_state", "choices": ["Go"], "full_items": [{"label": "Go"}, {"label": "Locked", "disabled": True}]},
        {
            "_seq": 3,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["term"],
            "overlay_texts": ["Booting"],
        },
        {
            "_seq": 4,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["term"],
            "overlay_texts": ["Booting", "Ready"],
            "overlay_texts_by_screen": {"term": ["Booting", "Ready"]},
            "overlay_generations": {"term": "g1"},
            "overlay_retained_screens": ["term"],
        },
        {"_seq": 5, "type": "game_resumed", "reason": "rollback"},
        {
            "_seq": 6,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["term"],
            "overlay_texts": ["Booting", "Ready"],
            "passive_overlay_delta": [],
        },
    ]
    entries = wr._rendered_transcript_entries(events, verbose=True)
    joined = "\n".join(text for _, _, text in entries)
    assert "Locked" in joined and "Booting" in joined and "Ready" in joined


def test_wr16_rewind_landing_split_status_hold_and_outcome_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_text_interface(monkeypatch, ["mcp"])
    res_split: dict[str, Any] = {"warning": "Tail note."}
    waited_failed = {
        "transaction": {"action_nonce": "act-9", "transaction_state": "failed", "error": "Button disabled"},
        "text": "Landed line",
        "ok": False,
        "error": "Button disabled",
    }
    cleaned = wr._split_earlier_action(res_split, waited_failed)
    assert (
        "transaction" not in cleaned
        and cleaned["text"] == "Landed line"
        and res_split["earlier_action"]["action_nonce"] == "act-9"
        and "Your earlier action (action_nonce act-9) failed: Button disabled. Tail note." == res_split["warning"]
    )

    landing = {
        "rows": [{"_seq": 10, "type": "game_resumed", "reason": "rollback"}, {"_seq": 11, "type": "dialogue", "text": "Rewound speech"}],
        "status": {"rewind_hold": True, "rewind_nonce": "rw-1", "rewind_returned": True, "pause_reason": "held_for_advance"},
        "pending_type": "choice_request",
        "truncated": True,
    }
    assert wr._landing_screen_gone({"stream_closed": True}, landing) is True
    assert wr._landing_screen_gone({"lifecycle": [{"type": "game_resumed", "seq": 10}]}, landing) is False
    assert wr._landing_screen_gone({"lifecycle": [{"type": "game_resumed", "seq": 12}]}, landing) is True

    dropped: dict[str, Any] = {
        "unread_story": True,
        "_data": {"playback_status": dict(landing["status"], auto_reading=False)},
    }
    wr._drop_landing_hold(dropped, landing)
    assert "unread_story" not in dropped
    assert "rewind_hold" not in dropped.get("playback_status", {})
    assert "came back to where it started" in dropped["pacing_guidance"]

    st_out: dict[str, Any] = {}
    wr._state_landing_outcome(st_out, landing)
    assert st_out["_rewind_returned"] is True and "rewind_history" in st_out
    assert "landed on a menu" in st_out["pacing_guidance"]

    app_out: dict[str, Any] = {"_data": {"playback_status": {"rewind_nonce": "rw-1"}, "unread_story": True}}
    wr._apply_landing_status(app_out, landing, "rw-1", "fallback")
    assert app_out["_rewind_returned"] is True and app_out.get("pacing_guidance")

    rendered = wr.build_rewind_landing_render(landing, fmt="text")
    rep: dict[str, Any] = {"wait": rendered}
    handlers._merge_newer_render(rep, rendered, keep_story=False)
    wr.finalize_rewind_landing_reply(rep, landing)
    assert "restored menu" in rep["pacing_guidance"]
    assert "omitted" in rep["warning"] and "rewind_history" in rep

    assert wr._rewind_outcome_message({"_rewind_returned": True}, {}, None, 1) is None
    assert wr._rewind_outcome_message({}, {"command_nonce": "n"}, "choice", 2) == "Rewound."
    assert wr._rewind_outcome_message({}, {}, None, 1) == "Rewound one step."
    assert wr._rewind_outcome_message({}, {}, "choice", 1) == "Rewound to the last choice you made."
    assert wr._rewind_outcome_message({}, {}, "choice", 3) == "Rewound 3 choices back."
    assert "wait" in wr.story_landed_note() and "state" in wr.rewind_landing_unread_note()


# ---------------------------------------------------------------------------
# 6. Handlers caller seams & Hypothesis property invariants
# ---------------------------------------------------------------------------


def test_wr17_handlers_caller_seams_monkeypatch_and_delegation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_wr17").install(monkeypatch)
    try:
        client, shim, _ = transport.provision_slot("owned-wr-seams")
        ctx = HandlerContext(client)

        # 1. _auto_taken_labels mutates ctx._auto_taken_labels in place & _forget_auto_taken_at_decision clears it
        ctx._auto_taken_labels = {"seed"}
        out_taken = handlers._auto_taken_labels(ctx, {"status": {"auto_skipped": ["Step Forward"]}})
        assert out_taken is ctx._auto_taken_labels and "step forward" in ctx._auto_taken_labels
        handlers._forget_auto_taken_at_decision(
            ctx, {"pending": {"type": "choice", "choices": [{"label": "Real Option"}]}, "_pending_raw": {}}
        )
        assert ctx._auto_taken_labels == set()

        # 2. _remember_stream_process updates ctx.client._stream_process
        data_closed: dict[str, Any] = {"stream_closed": True, "lifecycle": [{"type": "process_exiting"}]}
        handlers._remember_stream_process(ctx, data_closed)
        assert client._stream_process == "exiting" and data_closed["process"] == "exiting"

        # 3. Monkeypatching handlers._keep_rejected_render_occurrences intercepts handlers._merge_newer_render
        intercepted: list[str] = []
        from vnflight import wait_handlers as _wait_handlers
        monkeypatch.setattr(
            _wait_handlers,
            "_keep_rejected_render_occurrences",
            lambda r, w: intercepted.append("kept"),
        )
        handlers._merge_newer_render({"text": "a"}, {"text": "b"}, keep_story=True, adopt_state=False)
        assert intercepted == ["kept"]

        # 4. Monkeypatching handlers._merge_newer_render intercepts handlers._adopt_settle_render
        merged_calls: list[bool] = []
        monkeypatch.setattr(
            _act_settle_handlers,
            "_merge_newer_render",
            lambda r, n, *, keep_story, adopt_state=True: merged_calls.append(keep_story),
        )
        res_settle: dict[str, Any] = {"text": "Script line", "_carries_script_story": True}
        handlers._adopt_settle_render(res_settle, {"text": "Next"}, stale_scrape_risk=True)
        assert merged_calls == [True] and res_settle["wait"] == {"text": "Next"}
        _ = shim
    finally:
        transport.close()


@given(
    prev_stats=st.lists(
        st.fixed_dictionaries({
            "stat": st.sampled_from(["hp", "mp", "gold"]),
            "value": st.integers(-10, 50),
            "delta": st.integers(-5, 5),
        }),
        max_size=4,
    ),
    curr_stats=st.lists(
        st.fixed_dictionaries({
            "stat": st.sampled_from(["hp", "mp", "gold"]),
            "value": st.integers(-10, 50),
        }),
        max_size=4,
    ),
    inv=st.lists(st.sampled_from(["Key", "Torch", "Map"]), max_size=3),
)
def test_wr18_property_merge_status_output_idempotence_and_order(
    prev_stats: list[dict[str, Any]],
    curr_stats: list[dict[str, Any]],
    inv: list[str],
) -> None:
    s1 = {"stats": prev_stats, "inventory": ["Old"]}
    s2 = {"stats": curr_stats, "inventory": inv, "inventory_current": True}
    assert wr._merge_status_output(s1, s1) == s1
    merged = wr._merge_status_output(s1, s2)
    assert merged["inventory"] == inv and merged.get("inventory_current") is True
    stat_names = [e["stat"] for e in merged["stats"]]
    assert len(stat_names) == len(set(stat_names))
    latest_expected: dict[str, int] = {}
    for entry in prev_stats + [e for e in curr_stats if e not in prev_stats]:
        latest_expected[entry["stat"]] = entry["value"]
    for entry in merged["stats"]:
        assert entry["value"] == latest_expected[entry["stat"]]


# ---------------------------------------------------------------------------
# 7. Boundary, branch & caller-seam killers across wait_reconcile & handlers
# ---------------------------------------------------------------------------


def test_wr19_external_link_and_apply_transaction_boundaries() -> None:
    non_str_warn: dict[str, Any] = {
        "external_link_returned": True,
        "opened": False,
        "outcome_unconfirmed": True,
        "warning": 42,
    }
    wr._surface_external_link_uncertainty(non_str_warn)
    assert non_str_warn["warning"].endswith("do not repeat the action just to open the URL.")

    still_exec: dict[str, Any] = {
        "recovery_required": True,
        "outcome_unconfirmed": True,
        "retry_safe": False,
        "reason": "shim_result_unconfirmed",
    }
    wr._apply_transaction_to_output(
        still_exec,
        {"action_nonce": "n-exec", "transaction_state": "executing"},
    )
    assert still_exec["recovery_required"] is True and still_exec["retry_safe"] is False

    act_settled: dict[str, Any] = {
        "recovery_required": True,
        "outcome_unconfirmed": True,
        "retry_safe": False,
        "reason": "shim_result_unconfirmed",
    }
    wr._apply_transaction_to_output(
        act_settled,
        {"action_nonce": "n-act", "operation": "act", "transaction_state": "settled"},
    )
    assert (
        "recovery_required" not in act_settled
        and "outcome_unconfirmed" not in act_settled
        and "retry_safe" not in act_settled
        and act_settled["ok"] is True
        and act_settled["success"] is True
    )

    still_rec: dict[str, Any] = {"ok": True, "success": True}
    wr._apply_transaction_to_output(
        still_rec,
        {"action_nonce": "n-rec2", "transaction_state": "executing", "recovery_required": True},
    )
    assert still_rec["ok"] is False and still_rec["success"] is False


def test_wr20_open_menu_page_and_title_guidance_boundaries() -> None:
    assert wr._has_open_menu_page([
        {"screen": "custom", "actions": ["Return"]},
        {"screen": "custom", "actions": ["ShowMenu"]},
    ]) is False
    assert wr._has_open_menu_page([
        {"screen": "navigation", "actions": ["Quit"]},
        {"screen": "navigation", "actions": ["ShowMenu"]},
    ]) is False

    out_empty_btns: dict[str, Any] = {}
    wr._add_title_guidance(
        out_empty_btns,
        {"_screen_texts": ["Heading"], "story": [{"text": "Line"}]},
        [],
    )
    assert out_empty_btns["warning"] == wr._title_wait_hint()

    out_ltt: dict[str, Any] = {"text": "Returned"}
    wr._add_title_guidance(
        out_ltt,
        {"lifecycle": [{"type": "left_to_title"}]},
        [{"id": "c1", "label": "Credits", "screen": "custom", "actions": ["NullAction"]}],
        drawn=True,
    )
    assert out_ltt["warning"] == wr._title_wait_hint()

    out_not_ltt: dict[str, Any] = {"text": "Opening"}
    wr._add_title_guidance(
        out_not_ltt,
        {"lifecycle": [{"type": "game_started"}]},
        [{"id": "c1", "label": "Credits", "screen": "custom", "actions": ["NullAction"]}],
        drawn=True,
    )
    assert "warning" not in out_not_ltt

    out_quick: dict[str, Any] = {"text": "Story"}
    wr._add_title_guidance(
        out_quick,
        {},
        [
            {"id": "s1", "label": "Start", "screen": "quick_menu", "actions": ["Start"]},
            {"id": "q1", "label": "Quit", "screen": "quick_menu", "actions": ["Quit"]},
        ],
    )
    assert "warning" not in out_quick

    out_picker: dict[str, Any] = {"text": "Choose difficulty"}
    wr._add_title_guidance(
        out_picker,
        {},
        [
            {"id": "s1", "label": "Easy", "screen": "picker", "actions": ["Start"]},
            {"id": "b1", "label": "Back", "screen": "picker", "actions": ["ShowMenu"]},
        ],
    )
    assert "warning" not in out_picker

    out_mismatch: dict[str, Any] = {}
    wr._add_title_guidance(
        out_mismatch,
        {"_interactions": [{"id": "other_id", "label": "Start"}]},
        [{"id": "real_id", "label": "Start", "screen": "main_menu", "actions": ["Start"]}],
    )
    assert out_mismatch["_title_start_id"] == "real_id"

    out_keep: dict[str, Any] = {"warning": "Keep existing"}
    wr._add_title_guidance(out_keep, {}, [])
    assert out_keep["warning"] == "Keep existing"


def test_wr21_store_resets_and_stats_reconciliation_boundaries() -> None:
    wr._suppress_title_return_store_resets({}, {"stats": {"hp": 1}})
    d_none: dict[str, Any] = {"status": {"stats": [{"stat": "hp", "value": 1}]}}
    wr._suppress_title_return_store_resets(d_none, None)
    assert d_none["status"]["stats"][0]["value"] == 1

    stat_evts = [
        {"type": "stats_update", "changed": {"hp": 0}},
        {"type": "stats_update", "changed": {"hp": 5}},
        {"type": "stats_update", "changed": {"hp": 0, "vanished": 9}},
        {"type": "stats_update", "changed": {"hp": 99}, "late_delivery": True},
        {"type": "stats_update", "changed": {"hp": 88}, "post_terminal": True},
    ]
    d_stats = fmt_mod.build_wait_data(stat_evts[:3])
    wr._suppress_title_return_store_resets(d_stats, {"stats": {"hp": 5}}, events=stat_evts)
    assert d_stats["status"]["stats"] == [{"stat": "hp", "value": 5}]

    inv_evts = [
        {"type": "inventory_update", "inventory": ["EarlyDraft"]},
        {"type": "inventory_update", "inventory": ["Torch"], "baseline": True},
        {"type": "inventory_update", "inventory": ["ResetStarter"]},
        {"type": "inventory_update", "changed": [{"name": "Gem", "delta": 1}]},
        {"type": "inventory_update", "inventory": ["LateIgnored"], "late_delivery": True},
    ]
    d_inv: dict[str, Any] = {"status": {"inventory": ["ResetStarter"], "inventory_current": True}}
    wr._suppress_title_return_store_resets(d_inv, {"inventory": ["Torch"]}, events=inv_evts)
    assert d_inv["status"]["inventory"] == ["Gem (+1)"]
    assert "inventory_current" not in d_inv["status"]

    rec_data: dict[str, Any] = {
        "status": {"stats": ["not-dict", {"stat": "hp", "value": 3, "delta": 1}]}
    }
    wr._reconcile_status_stats_with_current(rec_data, {"stats": {"hp": 9}}, events=[], game_state={})
    assert rec_data["status"]["stats"][1]["value"] == 3
    wr._reconcile_status_stats_with_current(
        rec_data,
        {"stats": {"hp": 9}},
        events=[
            {"type": "narration", "text": "skip"},
            {"type": "stats_update", "_ts": "bad", "changed": {"hp": 1}},
            {"type": "stats_update", "_ts": 4.0, "changed": {"hp": 3}},
        ],
        game_state={"_stats_ts": 5.0},
    )
    assert rec_data["status"]["stats"][1] == {"stat": "hp", "value": 9}


def test_wr22_rescued_seqs_synthetic_and_auto_taken_boundaries() -> None:
    exact_512 = wr.trim_rescued_transcript_seqs(set(range(512)), [])
    assert len(exact_512) == 512
    assert wr.filter_already_rescued_events(["raw", {"_seq": 2}, {"_seq": 3}], {2}) == [
        "raw",
        {"_seq": 3},
    ]

    for bad_tx in (
        None,
        {"transaction_state": "applied", "resolved_as": "choice", "initial_request_id": "r1"},
        {"transaction_state": "settled", "resolved_as": "button", "initial_request_id": "r1"},
        {"transaction_state": "settled", "resolved_as": "choice", "initial_request_id": ""},
        {"transaction_state": "settled", "resolved_as": "choice", "initial_request_id": "r1", "settled_pending": {"id": "p"}},
        {"transaction_state": "settled", "resolved_as": "choice", "initial_request_id": "r1", "initial_request_signature": "bad"},
        {"transaction_state": "settled", "resolved_as": "choice", "initial_request_id": "r1", "initial_request_signature": "[1]"},
        {"transaction_state": "settled", "resolved_as": "choice", "initial_request_id": "r1", "initial_request_signature": '{"choices": ["Other"]}'},
    ):
        sample = {
            "pending": {"type": "choice"},
            "_pending_raw": {"type": "choice_request", "id": "", "choices": ["Go"]},
        }
        wr._suppress_resolved_synthetic_choice(sample, bad_tx)
        assert "pending" in sample

    assert wr._drop_auto_taken_scene_row({"_pending_raw": None, "pending": {"type": "choice"}}, {"go"}) is False
    assert wr._drop_auto_taken_scene_row({"_pending_raw": {"_auto_advancing": False}, "pending": {"type": "choice"}}, {"go"}) is False
    assert wr._drop_auto_taken_scene_row({"_pending_raw": {"_auto_advancing": True}, "pending": {"type": "input"}}, {"go"}) is False
    assert wr._drop_auto_taken_scene_row(
        {
            "_pending_raw": {"_auto_advancing": True},
            "pending": {"type": "choice", "choices": [{"label": "Go"}, {"label": "Stay"}]},
        },
        {"go"},
    ) is False

    nested_res: dict[str, Any] = {
        "_story_rows": [
            {"source": "narration", "label": "Ignore"},
            {"source": "auto_skipped", "label": "Outer take"},
        ],
        "wait": {"_data": {"story": [{"source": "auto_skipped", "label": "Inner take"}]}},
        "_data": {
            "_pending_raw": {"_auto_advancing": True},
            "pending": {"type": "choice", "choices": [{"label": "Inner take"}]},
        },
        "pending": "1: Inner take",
        "stream_closed": True,
    }
    assert wr._result_auto_taken_labels(nested_res) == {"outer take", "inner take"}
    assert wr.apply_drop_auto_taken_from_act_result({"no_data": True}, set()) is False
    assert wr.apply_drop_auto_taken_from_act_result(
        {"_data": {"_pending_raw": {"_auto_advancing": True}, "pending": {"type": "choice", "choices": [{"label": "Unseen"}]}}},
        set(),
    ) is False
    assert wr.apply_drop_auto_taken_from_act_result(nested_res, set()) is True
    assert "story_continues" not in nested_res

    assert wr.should_forget_auto_taken_at_decision({
        "pending": {"type": "choice", "choices": [{"label": "Locked", "disabled": True}, {"caption": True, "label": "Hdr"}]},
    }) is False
    assert wr.should_forget_auto_taken_at_decision({
        "buttons": [{"id": "b1", "label": "Proceed", "category": "choices", "actions": ["Jump"]}],
    }) is True


def test_wr23_clear_stale_screen_text_and_decision_merge_edges() -> None:
    no_surface: dict[str, Any] = {
        "story": [{"source": "screen_text", "_screen_tags": ["p1"], "text": "Popup"}]
    }
    wr._clear_stale_screen_text_for_current_decision(
        no_surface, {"_live_prompt_screens": ["other"]}, modal_panel_open=False
    )
    assert len(no_surface["story"]) == 1

    all_stale: dict[str, Any] = {
        "story": [{"source": "screen_text", "_screen_tags": ["old"], "text": "Old"}],
    }
    wr._clear_stale_screen_text_for_current_decision(
        all_stale,
        {"_live_prompt_screens": ["live"], "buttons": [{"id": "b1"}], "_overlay_active": True},
        modal_panel_open=False,
    )
    assert [r["text"] for r in all_stale["story"]] == ["Old"]  # Its only delivery.

    second_pass_empty: dict[str, Any] = {
        "story": [{"source": "screen_text", "text": "Untagged panel"}],
    }
    wr._clear_stale_screen_text_for_current_decision(
        second_pass_empty,
        {"buttons": [{"id": "b1"}]},
        modal_panel_open=False,
    )
    assert "story" not in second_pass_empty

    ready_rest = wr._build_decision_state_data({
        "status": "running",
        "restoration": {"restore_id": "r1", "ready": True},
        "pending_request": {"id": "p1", "type": "input_request", "prompt": "Name?"},
        "game_state": {},
        "screen": {},
    })
    assert ready_rest["pending"]["type"] == "input"
    cur_dec = wr._build_current_decision_data(
        gs={"stats": {"hp": 2}},
        screen={"buttons": [{"id": "b1", "label": "Look"}]},
        pending=None,
    )
    assert cur_dec["buttons"]

    keep_footer: dict[str, Any] = {
        "status": {"stats": ["skip", {"stat": "hp", "value": 5}]},
        "_footer": "  Existing",
    }
    wr._merge_decision_data(
        keep_footer, {"stats": {"hp": 5}, "_stats_summary": "HP 5"}, replace_footer=False
    )
    assert keep_footer["_footer"] == "  Existing"
    wr._merge_decision_data(
        keep_footer, {"stats": {"hp": 5}, "_stats_summary": "HP 5"}, replace_footer=True
    )
    assert keep_footer["_footer"] == "  HP 5"

    assert wr.decide_unnamed_pending_merge({}, {}, unnamed_labels=[], acted_id=None) is False
    assert wr.decide_unnamed_pending_merge(
        {},
        {"_pending_raw": {"id": "r2", "choices": [{"label": "X"}]}},
        unnamed_labels=wr._numbered_choice_labels([{"label": "Y"}]),
        acted_id="r1",
    ) is False
    assert wr._same_observation({"_seq": True, "a": 1}, {"_seq": 1, "a": 2}) is False
    assert wr._same_observation({"_seq": 1}, {"other": 1}) is False
    assert wr.resolve_closed_stream_process({"stream_closed": True, "process": "unconfirmed"}, "gone") is None
    assert wr.resolve_closed_stream_process({"stream_closed": True, "process": "gone"}, None) == "gone"


def test_wr24_delivery_gaps_occurrences_and_consumed_status_edges() -> None:
    gaps = wr._merged_delivery_gaps(
        {"delivery_gaps": [{"_bridge_seq": 4, "text": "g4"}, {"text": "anon"}]},
        {"delivery_gaps": [
            {"_bridge_seq": 4, "text": "g4"},
            {"_bridge_seq": 5, "text": "g5"},
            {"text": "anon"},
            {"text": "anon-2"},
        ]},
    )
    assert [g["text"] for g in gaps] == ["g4", "anon", "g5", "anon-2"]

    occs = wr._merged_occurrences(
        {"lifecycle": [{"type": "a"}, {"type": "b", "seq": 2}]},
        {"lifecycle": [
            {"type": "a"},
            {"type": "c"},
            {"type": "b", "seq": 2, "extra": 1},
            {"type": "d", "seq": 3},
        ]},
    )
    assert [r["type"] for r in occs["lifecycle"]] == ["a", "b", "c", "d"]

    assert wr._consumed_status("not-a-dict") is None  # type: ignore[arg-type]
    assert wr._consumed_status({wr._DELIVERED_STATUS_KEY: {"stats": [{"stat": "hp", "value": 1}]}}) == {
        "stats": [{"stat": "hp", "value": 1}]
    }
    assert wr._consumed_status({"_data": {"status": {}}, "status": "waiting"}) is None
    assert wr._consumed_status({"_data": {"status": {"stats": [{"stat": "hp", "value": 1}]}}, "status": ""}) is None

    merged = wr._merge_status_output(
        {"stats": ["bad", {}, {"stat": "hp", "value": 3, "delta": 1}], "tags": ["t1"], "mode": "old"},
        {"stats": [{"stat": "hp", "value": 4}, {"stat": "mp", "value": 2}], "tags": ["t1", "t2"], "mode": "new"},
    )
    assert merged["stats"] == [{"stat": "hp", "value": 4}, {"stat": "mp", "value": 2}]
    assert merged["tags"] == ["t1", "t2"] and merged["mode"] == "new"


def test_wr25_story_sections_overlay_replace_and_co_terminal_edges() -> None:
    empty_sec = [{"channel": "text", "text": "Only"}]
    assert wr._complete_story_sections({"text": "", "_story_render_sections": empty_sec}) == empty_sec

    out_reorder = {
        "text": "Late earlier\nDup\nAnchor\nDup",
        "_story_render_sections": [
            {"channel": "screen_text", "text": "HUD"},
            {"channel": "text", "text": ""},
            {"channel": "text", "text": "Not in prose", "_bridge_seq": 1},
            {"channel": "text", "text": "Anchor", "_bridge_seq": 2},
            {"channel": "text", "text": "Late earlier", "_bridge_seq": 3},
            {"channel": "text", "text": "Dup", "_bridge_seq": 4},
            {"channel": "text", "text": "Dup", "_bridge_seq": 5},
        ],
    }
    comp = wr._complete_story_sections(out_reorder)
    assert [s["text"] for s in comp if s["text"]] == [
        "HUD", "Not in prose", "Anchor", "Late earlier", "Dup", "Dup"
    ]

    f_merged = wr._merge_followup_story_sections(
        [
            {"channel": "text", "text": "First", "_bridge_seq": 1, "occurrence_ids": ["o1"]},
            {"channel": "text", "text": "Second", "_bridge_seq": 2, "occurrence_ids": ["o2"]},
            {"channel": "text", "text": "Third", "_bridge_seq": 3, "occurrence_ids": ["o3"]},
        ],
        [
            {"channel": "text", "text": "Second\n\nFirst\nBefore third"},
            {"channel": "text", "text": "Third", "_bridge_seq": 3, "occurrence_ids": ["o3"]},
        ],
    )
    assert [s["text"] for s in f_merged] == ["First", "Second", "Before third", "Third"]

    assert wr._active_overlay_snapshot_replaces_previous({"_data": "bad"}, {"_data": {}}) is False
    assert wr._active_overlay_snapshot_replaces_previous(
        {"_data": {"_overlay_active": True, "_overlay_snapshot_identity": "ov1"}},
        {"_data": {"_overlay_active": False, "_overlay_snapshot_identity": "ov1"}, "screen_text": "X"},
    ) is False
    assert wr._active_overlay_snapshot_replaces_previous(
        {"_data": {"_overlay_active": True, "_overlay_snapshot_identity": "ov1"}},
        {"_data": {"_overlay_active": True, "_overlay_snapshot_identity": "ov1"}, "screen_text": ""},
    ) is False
    assert wr._active_overlay_snapshot_replaces_previous(
        {"_data": {"_overlay_active": True, "_overlay_snapshot_identity": "ov1"}},
        {"_data": {"_overlay_active": True, "_overlay_snapshot_identity": "ov2"}, "screen_text": "X"},
    ) is False
    assert wr._active_overlay_snapshot_replaces_previous(
        {"_data": {"_overlay_active": True, "_overlay_snapshot_identity": "ov1"}},
        {"_data": {"_overlay_active": True, "_overlay_snapshot_identity": "ov1"}, "screen_text": "X"},
    ) is True

    assert wr._is_co_terminal_older_story_snapshot("", [], "abc", []) is False
    assert wr._is_co_terminal_older_story_snapshot("abc", [], "", []) is False
    l40 = "A" * 40
    l39 = "B" * 39
    tail_120 = f"{l40}\n{l40}\n{l40}"
    tail_119 = f"{l40}\n{l40}\n{l39}"
    assert wr._is_co_terminal_older_story_snapshot(f"{l40}\n{l40}", [], f"Old\n{l40}\n{l40}", []) is False
    assert wr._is_co_terminal_older_story_snapshot(tail_120, [], tail_120, []) is False
    assert wr._is_co_terminal_older_story_snapshot(tail_119, [], f"Old\n{tail_119}", []) is False
    assert wr._is_co_terminal_older_story_snapshot(
        tail_120,
        [{"channel": "text", "text": tail_120, "occurrence_ids": ["o1"]}],
        f"Old\n{tail_120}",
        [{"channel": "text", "text": f"Old\n{tail_120}", "occurrence_ids": ["o2"]}],
    ) is True


def test_wr26_adopt_render_and_story_retention_edges() -> None:
    res_carry: dict[str, Any] = {
        "screen_text": ["Overlay line 1"],
        "_overlay_deliveries": [
            {"id": 1, "channel": "screen_text", "text": "Overlay line 1", "_bridge_seq": 2},
            {"id": 2, "channel": "screen_text", "text": "Overlay line 2"},
        ],
    }
    wr._adopt_render(
        res_carry,
        {"text": "Anon snapshot", "_story_render_sections": [{"channel": "text", "text": "Anon snapshot"}]},
    )
    assert res_carry["text"] == "Anon snapshot"
    assert isinstance(res_carry["screen_text"], list)

    l40 = "C" * 40
    tail = f"{l40}\n{l40}\n{l40}"
    keep_res: dict[str, Any] = {
        "text": "",
        "_data": {"_overlay_active": True, "_overlay_snapshot_identity": "ov-same"},
        "_overlay_deliveries": [{"id": 3, "channel": "story", "text": l40}],
        "_story_render_sections": [
            {"channel": "screen_text", "text": "Transient modal"},
            {"channel": "screen_text", "text": "Identified toast", "occurrence_ids": ["t1"]},
            {"channel": "text", "text": tail, "occurrence_ids": ["s1"]},
        ],
    }
    newer_co: dict[str, Any] = {
        "text": f"Older line\n{tail}",
        "screen_text": "Replaced modal",
        "pending": "1. Act",
        "_data": {
            "_overlay_active": True,
            "_overlay_snapshot_identity": "ov-same",
            "story": [{"text": "Older line"}],
        },
        "_story_render_sections": [{"channel": "text", "text": f"Older line\n{tail}"}],
    }
    wr._adopt_render_keeping_story(keep_res, newer_co)
    assert "Older line" not in keep_res["text"] and keep_res["pending"] == "1. Act"
    assert keep_res["wait"]["_data"]["story"] == []
    sec_texts = [s["text"] for s in keep_res["_story_render_sections"]]
    assert "Transient modal" not in sec_texts and "Identified toast" in sec_texts

    rej_same: dict[str, Any] = {"text": "Same beat", "status": "HP: 1"}
    wr._keep_rejected_render_occurrences(rej_same, {"status": "MP: 2"})
    assert "MP: 2" in rej_same["status"] and wr._SCRIPT_STORY_MARKER not in rej_same
    wr._keep_rejected_render_occurrences(
        rej_same,
        {"text": "Same beat", "_data": {"story": [{"type": "narration", "source": "narration", "text": "Same beat"}]}},
    )
    assert rej_same["text"] == "Same beat" and wr._SCRIPT_STORY_MARKER not in rej_same

    assert wr.decide_settle_render_story_retention({}, {"text": ""}, stale_scrape_risk=False) == (False, False)
    assert wr.decide_settle_render_story_retention({"text": "Panel"}, {}, stale_scrape_risk=False) == (True, False)
    assert wr.decide_settle_render_story_retention({"text": "Panel"}, {}, stale_scrape_risk=True) == (False, False)
    assert wr.decide_settle_render_story_retention({"text": "Panel"}, {"text": "New"}, stale_scrape_risk=False) == (False, False)


def test_wr27_input_guidance_and_hook_receipt_edges() -> None:
    assert wr._with_input_guidance("not-a-dict") == "not-a-dict"  # type: ignore[arg-type]
    assert wr._with_input_guidance({"error": "failed"}) == {"error": "failed"}
    already_id = wr._with_input_guidance({
        "reason": "input_confirmation_pending",
        "input_pending": True,
        "accepted": True,
        "request_id": "inp-9",
        "message": "Already mentions inp-9",
    })
    assert already_id["message"] == "Already mentions inp-9"

    assert wr._is_own_hook_row({"input_nonce": "in9"}, {"nonce": ""}) is False
    assert wr._is_own_hook_row(
        {"input_nonce": "in9"},
        {"command": "after_input_text", "nonce": "input-hook-in9-1"},
    ) is True
    assert wr._is_own_hook_row(
        {"input_nonce": "in9"},
        {"command": "save", "nonce": "input-hook-in9-1"},
    ) is False

    assert wr._late_input_confirmation({"auto_confirm_unconfirmed": False}) is None
    assert wr._late_input_confirmation({
        "auto_confirm_unconfirmed": True,
        "auto_confirm_nonce": "hk-1",
        "command_results": [
            "bad",
            {"nonce": "hk-1", "success": True, "click_executed": False},
            {"nonce": "hk-1", "success": True, "click_executed": True, "outcome_unconfirmed": True},
            {"nonce": "hk-1", "success": True, "click_executed": True, "auto_confirm_skipped": "none"},
        ],
    }) is None

    late_fail = wr._late_hook_receipt(
        {"auto_confirm_nonce": "hk-2"},
        [
            "bad",
            {"nonce": "hk-2", "success": False, "outcome_unconfirmed": True},
            {"nonce": "other", "success": True},
            {"nonce": "hk-2", "success": False, "pending": True},
            {"nonce": "hk-2", "success": False, "error": "button_gone"},
        ],
    )
    assert late_fail is not None and late_fail["error"] == "button_gone"

    err_only: dict[str, Any] = {
        "auto_confirm_error": "hook failed",
        "_after_input_text": {"command": "after_input_text", "nonce": "hk-e", "success": False},
    }
    wr._clear_input_confirm_alarm_after_progress(err_only, {"error": "wait_err"})
    assert "auto_confirm_after_progress" not in err_only
    wr._clear_input_confirm_alarm_after_progress(
        err_only,
        {"buttons": [{"id": "b1", "label": "Next", "category": "choices", "actions": ["Jump"]}]},
    )
    assert err_only["auto_confirm_after_progress"] is True and "auto_confirm_late_receipt" not in err_only

    unconf_fail: dict[str, Any] = {"auto_confirm_unconfirmed": True, "auto_confirm_nonce": "hk-f"}
    wr._clear_input_confirm_alarm_after_progress(
        unconf_fail,
        {
            "pending": {"type": "choice", "choices": [{"label": "Go"}]},
            "command_results": [{"command": "after_input_text", "nonce": "hk-f", "success": False}],
        },
    )
    assert unconf_fail["auto_confirm_after_progress"] is True
    assert unconf_fail["auto_confirm_late_receipt"]["success"] is False


def test_wr28_rendered_transcript_entries_choice_and_contrib_overlays() -> None:
    events = [
        {"_seq": 1, "type": "choice_request", "id": "c1", "choices": [{"label": "A"}, {"text": "B"}]},
        {"_seq": 2, "type": "narration", "text": "skip"},
        {"_seq": 3, "type": "game_state", "choices": ["Other"], "full_items": [{"label": "Wrong"}]},
        {
            "_seq": 4,
            "type": "game_state",
            "choices": ["A", "B"],
            "full_items": [{"label": "A"}, {"label": "B"}, {"label": "Hidden", "is_disabled": True}],
        },
        {"_seq": 5, "type": "choice_request", "id": "c2", "choices": ["Only"]},
        {"_seq": 6, "type": "choice_resolved", "request_id": "c2"},
        {
            "_seq": 7,
            "type": "game_state",
            "choices": ["Only"],
            "full_items": [{"label": "Only"}, {"label": "TooLate", "is_disabled": True}],
        },
        {
            "_seq": 8,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1", "p2"],
            "overlay_texts": ["L1", "L2", "Side"],
            "overlay_texts_by_screen": {"p1": ["L1", "L2"], "p2": ["Side"]},
            "overlay_generations": {"p1": "g1"},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 9,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": [],
            "overlay_texts_by_screen": {"p1": []},
            "overlay_generations": {"p1": "g1"},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 10,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": ["L1"],
            "overlay_texts_by_screen": {"p1": ["L1"]},
            "overlay_generations": {"p1": "g1"},
            "overlay_retained_screens": ["p1"],
        },
    ]
    entries = wr._rendered_transcript_entries(events, verbose=False)
    rendered = "\n".join(text for _, _, text in entries)
    assert "Hidden" in rendered and "TooLate" not in rendered and "L1" in rendered


def test_wr28b_rendered_transcript_entries_aggregate_and_reset_transitions() -> None:
    events = [
        {
            "_seq": 8,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1", "p2"],
            "overlay_texts": ["L1", "Side"],
            "overlay_texts_by_screen": {"p1": ["L1"], "p2": ["Side"]},
            "overlay_generations": {"p1": "g1"},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 11,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": ["L1", "AggLine"],
            "overlay_generations": {"p1": "g1"},
        },
        {
            "_seq": 12,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": ["L1"],
            "overlay_generations": {"p1": "g1"},
        },
        {
            "_seq": 13,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1", "p2"],
            "overlay_texts": ["L1", "BackContrib", "Temp"],
            "overlay_texts_by_screen": {"p1": ["L1", "BackContrib"], "p2": ["Temp"]},
            "overlay_generations": {"p1": "g1"},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 14,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": [],
            "overlay_texts": [],
        },
    ]
    entries = wr._rendered_transcript_entries(events, verbose=False)
    rendered = "\n".join(text for _, _, text in entries)
    assert "AggLine" in rendered and "BackContrib" in rendered


def test_wr29_rewind_landing_cli_and_hold_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_text_interface(monkeypatch, ["cli"])
    assert wr._split_earlier_action({}, {"transaction": {}}) == {"transaction": {}}
    assert wr._split_earlier_action(
        {}, {"transaction": {"action_nonce": "a1", "transaction_state": "settled"}}
    )["transaction"]["action_nonce"] == "a1"
    r_ref: dict[str, Any] = {}
    wr._split_earlier_action(
        r_ref, {"transaction": {"action_nonce": "a2", "transaction_state": "rejected"}}
    )
    assert r_ref["warning"] == "Your earlier action (action_nonce a2) was refused."

    landing_in = {
        "rows": [{"_seq": 10, "type": "game_resumed"}],
        "status": {"rewind_hold": True, "rewind_nonce": "rw-2"},
        "pending_type": "input_request",
        "truncated": True,
    }
    assert wr._landing_screen_gone({"_data": {"_title_boundary": True}}, landing_in) is True
    assert wr._landing_screen_gone({"lifecycle": ["bad", {"type": "game_started"}, {"type": "game_resumed"}]}, landing_in) is False
    assert wr._landing_screen_gone({"lifecycle": [{"type": "left_to_title"}]}, landing_in) is True

    drop_plain: dict[str, Any] = {"playback_status": {"rewind_hold": True, "pause_reason": "fixed_rollback"}}
    wr._drop_landing_hold(drop_plain, {"status": {}})
    assert "playback_status" not in drop_plain and "pacing_guidance" not in drop_plain

    st_in: dict[str, Any] = {}
    wr._state_landing_outcome(st_in, landing_in)
    assert "input prompt" in st_in["pacing_guidance"] and "rewind_history" not in st_in
    st_plain: dict[str, Any] = {}
    wr._state_landing_outcome(st_plain, {"rows": landing_in["rows"], "status": {}})
    assert "current screen" in st_plain["pacing_guidance"]

    app_empty: dict[str, Any] = {"_data": {}, "wait": "not-dict"}
    wr._apply_landing_status(app_empty, {"status": {"rewind_returned": True}}, "rw-2", "Fallback guidance")
    assert app_empty["pacing_guidance"] == "Fallback guidance"
    app_other: dict[str, Any] = {"_data": {"playback_status": {"rewind_nonce": "other", "rewind_returned": True, "auto_reading": True}}}
    wr._apply_landing_status(
        app_other,
        {"status": {"rewind_hold": True, "rewind_returned": True, "pause_reason": "held_for_advance"}},
        "rw-2",
        None,
    )
    assert "came back to where it started" in app_other["pacing_guidance"]

    built_menu = wr.build_rewind_landing_render(
        {"rows": landing_in["rows"], "status": {}, "pending_type": "choice_request"}, fmt="text"
    )
    assert built_menu["pacing_guidance"] == "This rewind landed on a restored menu, held for inspection."
    fin_cli = wr.finalize_rewind_landing_reply({"warning": "Custom"}, landing_in)
    assert "Read them with" not in fin_cli["warning"] and fin_cli["warning"].endswith("Custom")

    assert wr._rewind_outcome_message({"wait": {"playback_status": {"rewind_returned": True}}}, {}, None, 1) is None
    assert wr._rewind_outcome_message({"_rewind_returned": "yes"}, {}, None, 1) == "Rewound one step."


@pytest.mark.parametrize("fmt", ["text", "quiet", "json"])
def test_multiline_clue_preceding_a_repeated_scene_retains_all_fresh_occurrences(fmt):
    from vnflight.wait_format import build_wait_data, format_wait_text

    tail = ["The final gate has closed. No more of us can pass.",
            "A whisper echoes in the lab where it all began.",
            "The guards are here to take us home at last."]

    def render(start, lines):
        data = build_wait_data([dict(type="narration", story_id="%032x" % i, _seq=i,
                                     _source_id="fixture", _source_seq=i, text=line)
                                for i, line in enumerate(lines, start)])
        return dict(format_wait_text(data, fmt=fmt), _data=data)

    clue = "The clue reads:\nThe password is ONYX."
    result = render(5, tail)
    handlers._merge_newer_render(result, render(8, [clue] + tail), keep_story=True)
    if fmt == "json":
        assert [row["text"] for row in result["story"]] == tail + [clue] + tail
    else:
        text = handlers.render_tool_result_text(result)
        assert text.count(clue) == 1
        assert all(text.count(line) == 2 for line in tail)
        assert text.index(tail[-1]) < text.index(clue) < text.rindex(tail[0])
