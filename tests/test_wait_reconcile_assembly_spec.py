"""Executable specification for wait reconciliation assembly, handler seams, transcript cursors, prefetch/navigation currency, modal settled snapshots, and promotion hops."""
from __future__ import annotations

from vnflight import act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface
from pathlib import Path
from typing import Any
import pytest
from vnflight import format as fmt_mod
from vnflight import handlers
from vnflight import wait_reconcile as wr
from vnflight.handlers import HandlerContext
from in_memory_bridge_transport import InMemoryBridgeTransport
import pytest
from host_spec_helpers import MockClient, MockWaitResult
from vnflight.handlers import HandlerContext, handle_wait, render_tool_result_text
import pytest
from vnflight import handlers


def test_wr30_handlers_late_transcript_and_settle_story_seams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = InMemoryBridgeTransport(tmp_path / "bridge_wr30").install(monkeypatch)
    try:
        client, _, _ = transport.provision_slot("owned-wr30-seams")
        ctx = HandlerContext(client)
        monkeypatch.setattr(
            client,
            "transcript",
            lambda **_: [
                {"_seq": 5, "type": "choice_request", "id": "req-5"},
                {"_seq": 6, "type": "dialogue", "text": "Rescued tail"},
            ],
        )
        monkeypatch.setattr(client, "claim_prefetched_visible_prefix", None, raising=False)
        monkeypatch.setattr(client, "claim_undelivered_action_events", None, raising=False)

        class _WaitStub:
            events = [{"_seq": 5, "type": "choice_request", "id": "req-5"}]
            pending = {"id": "req-5"}
            transaction = None

        w_stub = _WaitStub()
        handlers._merge_late_transcript_events(ctx, w_stub)
        assert 6 in ctx.overlay.transcript_rescued_seqs
        next_stub = _WaitStub()
        next_stub.events = [{"_seq": 6, "type": "dialogue", "text": "Rescued tail"}, {"_seq": 7, "type": "narration", "text": "Fresh"}]
        handlers._drop_already_rescued_transcript_events(ctx, next_stub)
        assert [e["_seq"] for e in next_stub.events] == [7]

        settle_res: dict[str, Any] = {"text": "Script line", "_carries_script_story": True}
        handlers._adopt_settle_render(settle_res, {"pending": "1. Next"}, stale_scrape_risk=False)
        assert settle_res[handlers._SCRIPT_STORY_MARKER] is True
    finally:
        transport.close()


def test_wr31_title_guidance_and_store_resets_exact_killers() -> None:
    out_two_starts: dict[str, Any] = {}
    wr._add_title_guidance(
        out_two_starts,
        {"_screen_texts": ["Heading"]},
        [
            {"id": "n0", "label": "Banner", "screen": "main_menu", "actions": None},
            {"id": "s1", "label": "Route A", "screen": "main_menu", "actions": ["Start"]},
            {"id": "s2", "label": "Route B", "screen": "main_menu", "actions": ["Start"]},
        ],
    )
    assert "warning" not in out_two_starts

    out_back_quit: dict[str, Any] = {"text": "Splash"}
    wr._add_title_guidance(
        out_back_quit,
        {},
        [
            {"id": "s1", "label": "Play", "screen": "title", "actions": ["Start"]},
            {"id": "q1", "label": "Back", "screen": "title", "actions": ["Quit"]},
        ],
    )
    assert "Play" in out_back_quit["warning"]

    no_stats_list: dict[str, Any] = {"status": {"notes": ["keep"]}}
    wr._suppress_title_return_store_resets(
        no_stats_list,
        {"stats": {"hp": 1}, "inventory": ["Sword"]},
        events=[{"type": "stats_update", "changed": {"hp": 9}}, {"type": "inventory_update", "inventory": ["Sword"]}],
    )
    assert "stats" not in no_stats_list["status"] and "inventory" not in no_stats_list["status"]

    chain_evts: list[Any] = [
        "not-a-dict",
        {"type": "stats_update", "changed": {"hp": 3, "mp": 2}},
        {"type": "stats_update", "changed": {"hp": 5}},
        {"type": "stats_update", "changed": {"hp": 0, "ghost": None}},
    ]
    d_chain = fmt_mod.build_wait_data([e for e in chain_evts if isinstance(e, dict)])
    wr._suppress_title_return_store_resets(
        d_chain, {"stats": {"hp": 5, "mp": 2}}, events=chain_evts  # type: ignore[arg-type]
    )
    assert d_chain["status"]["stats"] == [
        {"stat": "hp", "value": 5},
        {"stat": "mp", "value": 2},
    ]

    inv_chain: list[Any] = [
        "not-a-dict",
        {"type": "inventory_update", "inventory": ["Early"]},
        {"type": "inventory_update", "inventory": ["Final"], "baseline": True},
        {"type": "inventory_update", "inventory": ["PostIgnored"], "post_terminal": True},
        {"type": "inventory_update", "changed": [{"name": "A", "delta": 1}]},
        {"type": "inventory_update", "changed": [{"name": "B", "delta": 1}]},
    ]
    d_inv: dict[str, Any] = {"status": {"inventory": ["Wrong"]}}
    wr._suppress_title_return_store_resets(
        d_inv, {"inventory": ["Final"]}, events=inv_chain  # type: ignore[arg-type]
    )
    assert d_inv["status"]["inventory"] == ["A (+1)", "B (+1)"]

    inv_pre_and_unchanged = [
        {"type": "inventory_update", "inventory": ["Draft"]},
        {"type": "inventory_update", "inventory": ["Final"], "changed": [{"name": "Final", "delta": 1}]},
    ]
    d_unch: dict[str, Any] = {"status": {"inventory": ["Final"]}}
    wr._suppress_title_return_store_resets(
        d_unch, {"inventory": ["Final"]}, events=inv_pre_and_unchanged
    )
    assert d_unch["status"]["inventory"] == ["Draft", "Final (+1)"]


def test_wr32_synthetic_reconcile_status_stats_current() -> None:
    rec_d: dict[str, Any] = {"status": {"stats": [{"stat": "hp", "value": 2}]}}
    wr._reconcile_status_stats_with_current(
        rec_d,
        {"stats": {"hp": 6}},
        events=["not-a-dict", {"type": "stats_update", "_ts": 1.0, "changed": {"hp": 2}}],  # type: ignore[list-item]
        game_state={"_stats_ts": 2.0},
    )
    assert rec_d["status"]["stats"][0]["value"] == 6

    tx_settled = {
        "transaction_state": "settled",
        "resolved_as": "choice",
        "initial_request_id": "r1",
        "initial_request_signature": '{"choices": [{"caption": "Chapter One"}]}',
    }
    non_dict_raw: dict[str, Any] = {"_pending_raw": "bad", "pending": {"type": "choice"}}
    wr._suppress_resolved_synthetic_choice(non_dict_raw, tx_settled)
    assert "pending" in non_dict_raw

    diff_cap: dict[str, Any] = {
        "_pending_raw": {"type": "choice_request", "id": "", "choices": [{"caption": "Chapter Two"}]},
        "pending": {"type": "choice"},
    }
    wr._suppress_resolved_synthetic_choice(diff_cap, tx_settled)
    assert "pending" in diff_cap

    assert wr._drop_auto_taken_scene_row({"_pending_raw": {"_auto_advancing": True}, "pending": "bad"}, {"x"}) is False
    d_mixed = {
        "_pending_raw": {"_auto_advancing": True},
        "pending": {
            "type": "choice",
            "choices": ["bad", {"label": "Off", "disabled": True}, {"label": "Cap", "caption": True}, {"label": "Real"}],
        },
    }
    assert wr._drop_auto_taken_scene_row(d_mixed, {"real"}) is True

    sec_res: dict[str, Any] = {
        "_data": "bad",
        "_story_render_sections": ["bad", {"auto_taken_label": 99}, {"auto_taken_label": "SecLabel"}],
    }
    assert wr._result_auto_taken_labels(sec_res) == {"seclabel"}

    sess_only_res: dict[str, Any] = {
        "_data": {
            "_pending_raw": {"_auto_advancing": True},
            "pending": {"type": "choice", "choices": [{"label": "FromSession"}]},
        },
        "pending": "1: FromSession",
    }
    assert wr.apply_drop_auto_taken_from_act_result(sess_only_res, {"fromsession"}) is True

    keep_scr: dict[str, Any] = {"story": [{"source": "screen_text", "text": "Live panel"}]}
    wr._clear_stale_screen_text_for_current_decision(
        keep_scr, {"_screen_texts": ["Live panel"], "buttons": [{"id": "b1"}]}, modal_panel_open=False
    )
    assert len(keep_scr["story"]) == 1

    built_gs = wr._build_current_decision_data(gs={"stats": {"hp": 7}}, screen={}, pending=None)
    assert built_gs["stats"] == {"hp": 7}


def test_wr32_synthetic_merge_decision_data_buttons() -> None:
    md_data: dict[str, Any] = {
        "buttons": [{"id": "keep_btn"}],
        "pending": {"id": "old_p"},
        "_screen_text_owners": ["old_owner"],
    }
    wr._merge_decision_data(
        md_data,
        {"_screen_texts": ["T"], "_screen_text_owners": ["new_owner"]},
        replace_pending=True,
    )
    assert "pending" not in md_data and md_data["buttons"] == [{"id": "keep_btn"}]
    assert md_data["_screen_text_owners"] == ["new_owner"]

    closed_d: dict[str, Any] = {
        "stream_closed": True,
        "lifecycle": [{"type": "reservation_ended", "process": ""}, {"type": "other", "process": "bogus"}],
    }
    assert wr.resolve_closed_stream_process(closed_d, None) is None
    assert closed_d["process"] == "unconfirmed"


def test_wr33_composition_merged_delivery_gaps_merge() -> None:
    gaps = wr._merged_delivery_gaps(
        {"delivery_gaps": [{"_occurrence_id": "occ-1", "_bridge_seq": 10, "text": "g1"}]},
        {"delivery_gaps": [{"_occurrence_id": "occ-1", "_bridge_seq": 11, "text": "g1"}]},
    )
    assert len(gaps) == 1

    ms = wr._merge_status_output(
        {"inventory": ["A"], "stats": None, "tags": None},
        {"inventory": ["B"], "inventory_current": True, "stats": [{"stat": "hp", "value": 1}], "tags": ["x"]},
    )
    assert ms["inventory_current"] is True and ms["tags"] == ["x"] and ms["stats"][0]["value"] == 1

    consumed_partial = wr._complete_story_sections({
        "text": "Alpha\nBeta",
        "_story_render_sections": [
            {"channel": "text", "text": "Beta", "tag": "b"},
            {"channel": "text", "text": "Alpha\nBeta", "tag": "ab"},
        ],
    })
    assert [s["text"] for s in consumed_partial] == ["Alpha", "Beta", "Alpha\nBeta"]

    cursor_order = wr._complete_story_sections({
        "text": "Dup\nAnchor\nDup\nAfter",
        "_story_render_sections": [
            {"channel": "text", "text": "Anchor", "tag": "a"},
            {"channel": "text", "text": "Dup", "tag": "d2"},
        ],
    })
    assert [(s["text"], s.get("tag")) for s in cursor_order] == [
        ("Dup", None),
        ("Anchor", "a"),
        ("Dup", "d2"),
        ("After", None),
    ]

    cursor_advance = wr._complete_story_sections({
        "text": "B\nA\nB\nB",
        "_story_render_sections": [
            {"channel": "text", "text": "A\nB", "tag": "ab"},
            {"channel": "text", "text": "B", "tag": "b2"},
        ],
    })
    assert [(s["text"], s.get("tag")) for s in cursor_advance] == [
        ("B", None),
        ("A\nB", "ab"),
        ("B", "b2"),
    ]


def test_wr33_composition_merge_followup_story_sections() -> None:
    f_zero = wr._merge_followup_story_sections(
        [
            {"channel": "text", "text": "Rep", "occurrence_ids": ["o1"]},
            {"channel": "text", "text": "Rep", "occurrence_ids": ["o2"]},
        ],
        [
            {"channel": "screen_text", "text": "Panel\nTwo"},
            {"channel": "text", "text": "BeforeZero"},
            {"channel": "text", "text": "Rep", "occurrence_ids": ["o1"]},
            {"channel": "text", "text": "BetweenReps\nRep"},
        ],
    )
    assert [s["text"] for s in f_zero if s["channel"] == "text"] == [
        "BeforeZero\nBetweenReps",
        "Rep",
        "Rep",
    ]

    l40 = "D" * 40
    tail = f"{l40}\n{l40}\n{l40}"
    assert wr._is_co_terminal_older_story_snapshot(
        tail,
        [{"channel": "text", "text": l40, "occurrence_ids": ["p1"]}],
        f"Old\n{tail}",
        [
            {"channel": "screen_text", "text": "Multi\nPanel", "occurrence_ids": ["sc1"]},
            {"channel": "text", "text": "Old", "occurrence_ids": ["n0"]},
            {"channel": "text", "text": l40, "occurrence_ids": ["n1"]},
            {"channel": "text", "text": l40, "occurrence_ids": ["n2"]},
            {"channel": "text", "text": l40, "occurrence_ids": ["n3"]},
        ],
    ) is False


def test_wr34_adopt_render_and_input_hook_exact_killers() -> None:
    r_no_merge: dict[str, Any] = {
        "status": "HP: 1",
        "_data": {"status": {"stats": [{"stat": "hp", "value": 1}]}},
    }
    wr._adopt_render(
        r_no_merge,
        {
            "status": "MP: 2",
            "_story_render_sections": [
                {"channel": "screen_text", "text": "Panel", "_bridge_seq": 1},
                {"channel": "text", "text": "Spoken", "occurrence_ids": ["o1"]},
            ],
        },
        merge_status=False,
    )
    assert r_no_merge["status"] == "MP: 2" and r_no_merge["text"] == "Spoken"

    r_keep_deliv: dict[str, Any] = {
        "text": "Intro",
        "story": [{"type": "narration", "text": "Intro", "_occurrence_id": "s1"}],
        "_overlay_deliveries": [
            {"id": 1, "channel": "story", "text": "StoryOv"},
            {"id": 2, "channel": "screen_text", "text": "PanelOv"},
        ],
    }
    wr._adopt_render_keeping_story(
        r_keep_deliv,
        {"text": "Intro\nNext", "story": [{"type": "narration", "text": "Next", "_occurrence_id": "s2"}]},
    )
    ids = {rec["id"] for rec in r_keep_deliv.get("_overlay_deliveries", [])}
    assert ids == {1, 2}

    rej_rows_only: dict[str, Any] = {"story": [{"type": "narration", "text": "Start", "_occurrence_id": "a"}]}
    wr._keep_rejected_render_occurrences(
        rej_rows_only,
        {
            "story": [
                "not-a-dict",
                {"type": "choice", "text": "Skip"},
                {"type": "dialogue", "source": "screen_text", "text": "SkipPanel"},
                {"type": "dialogue", "source": "dialogue", "text": "KeptRow", "_occurrence_id": "b"},
            ],
            "_data": {"story": [{"type": "dialogue", "source": "dialogue", "text": "KeptRow"}]},
        },
    )
    assert rej_rows_only[wr._SCRIPT_STORY_MARKER] is True
    assert [r["text"] for r in rej_rows_only["story"]] == ["Start", "KeptRow"]

    handlers._merge_newer_render("bad", {}, keep_story=False)  # type: ignore[arg-type]
    handlers._merge_newer_render({}, "bad", keep_story=False)


def test_wr34b_input_guidance_and_hook_exact_killers() -> None:
    g_unacc = wr._with_input_guidance({
        "reason": "input_confirmation_pending",
        "input_pending": True,
        "accepted": False,
        "message": "Not accepted yet",
    })
    assert "warning" in g_unacc
    g_nomsg = wr._with_input_guidance({
        "reason": "input_confirmation_pending",
        "input_pending": True,
        "accepted": True,
    })
    assert "warning" in g_nomsg
    g_pend_only = wr._with_input_guidance({
        "reason": "custom_pending",
        "input_pending": True,
        "request_id": "r9",
        "message": "Pending custom",
    })
    assert g_pend_only["message"] == "Pending custom (request_id r9)"
    g_neither = wr._with_input_guidance({
        "reason": "custom_other",
        "input_pending": False,
        "request_id": "r9",
        "message": "Stay plain",
    })
    assert g_neither["message"] == "Stay plain"

    assert wr._is_own_hook_row({"auto_confirm_nonce": "hk"}, {"nonce": 123}) is False
    assert wr._is_own_hook_row(
        {"auto_confirm_nonce": 123, "input_nonce": "in1"},
        {"command": "after_input_text", "nonce": "input-hook-in1-1"},
    ) is True
    assert wr._late_hook_receipt(
        {"auto_confirm_nonce": "hk"},
        [{"nonce": "hk", "success": False, "pending": "no"}],
    ) is not None
    assert wr._late_hook_receipt(
        {"auto_confirm_nonce": "hk"},
        [{"nonce": "hk", "success": None, "pending": False}],
    ) is None

    alarm: dict[str, Any] = {"auto_confirm_unconfirmed": True, "request_id": "r1"}
    wr._clear_input_confirm_alarm_after_progress(alarm, "not-a-dict")
    wr._clear_input_confirm_alarm_after_progress(alarm, {"pending": {"type": "choice", "choices": ["bad"]}})
    wr._clear_input_confirm_alarm_after_progress(alarm, {"pending": "bad"})
    assert "auto_confirm_after_progress" not in alarm


def test_wr35_transcript_cursor() -> None:
    c1 = wr._transcript_event_cursor({"b": 1, "a": "caf\u00e9"})
    c2 = wr._transcript_event_cursor({"a": "caf\u00e9", "b": 1})
    c_ascii = wr._transcript_event_cursor({"a": "caf\\u00e9", "b": 1})
    assert c1 == c2 and c1 != c_ascii


def test_wr35_transcript_rendered_entries() -> None:
    events = [
        {
            "_seq": 1,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1", "p2"],
            "overlay_texts": ["Keep1", "Keep2", "DropP2"],
            "overlay_texts_by_screen": {"p1": ["Keep1", "Keep2"], "p2": ["DropP2"]},
            "overlay_generations": "not-a-dict",
            "overlay_retained_screens": ["p1"],
        },
        {"_seq": 2, "type": "narration", "text": "Between"},
        {"_seq": 3, "type": "screen_content", "texts": ["DirectModal"]},
        {
            "_seq": 4,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1", "p2"],
            "overlay_texts": ["AfterEmpty"],
            "overlay_texts_by_screen": {"p1": [], "p2": ["AfterEmpty"]},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 5,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1", "p2"],
            "overlay_texts": ["Keep1", "AfterShrink"],
            "overlay_texts_by_screen": {"p1": ["Keep1"], "p2": ["AfterShrink"]},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 6,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": ["DiffSingle"],
            "overlay_texts_by_screen": {"p1": ["DiffSingle"]},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 7,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": [],
            "overlay_texts": [],
        },
        {
            "_seq": 8,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1", "p2"],
            "overlay_texts": ["DiffSingle", "AfterShrink"],
            "overlay_texts_by_screen": {"p1": ["DiffSingle"], "p2": ["AfterShrink"]},
        },
    ]
    entries = wr._rendered_transcript_entries(events, verbose=False)
    by_idx = {idx: txt for idx, _, txt in entries}
    assert "DirectModal" in by_idx[2]
    assert "AfterEmpty" in by_idx[3]
    assert "AfterShrink" in by_idx[4]
    assert "DiffSingle" in by_idx[5]
    assert "DiffSingle" not in by_idx[7] and "AfterShrink" in by_idx[7]


def test_wr35_transcript_rendered_entries_c() -> None:
    agg_events = [
        {
            "_seq": 1,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["a1"],
            "overlay_texts": ["Row1", "Row2"],
            "overlay_generations": {"a1": "g1"},
        },
        {
            "_seq": 2,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["a1"],
            "overlay_texts": ["NonPrefix"],
            "overlay_generations": {"a1": "g1"},
        },
        {
            "_seq": 3,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["a1"],
            "overlay_texts": ["NonPrefix"],
            "overlay_generations": {"a1": "g2"},
        },
    ]
    agg_by_idx = {idx: txt for idx, _, txt in wr._rendered_transcript_entries(agg_events, verbose=False)}
    assert "NonPrefix" in agg_by_idx[1] and "NonPrefix" in agg_by_idx[2]


def test_wr36_rewind_landing_exact_killers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_text_interface(monkeypatch, ["mcp"])
    assert wr._split_earlier_action({}, {"transaction": "bad"}) == {"transaction": "bad"}
    r_fb: dict[str, Any] = {"warning": 99}
    wr._split_earlier_action(
        r_fb,
        {"transaction": {"action_nonce": "a3", "transaction_state": "failed", "error": ""}, "error": "fallback err"},
    )
    assert r_fb["warning"] == "Your earlier action (action_nonce a3) failed: fallback err."
    r_num_err: dict[str, Any] = {}
    wr._split_earlier_action(
        r_num_err,
        {"transaction": {"action_nonce": "a4", "transaction_state": "failed", "error": 123}},
    )
    assert r_num_err["warning"] == "Your earlier action (action_nonce a4) failed."

    assert wr._landing_screen_gone(
        {"lifecycle": ["bad", {"type": "left_to_title"}]},
        {"rows": ["bad"]},
    ) is True

    st_non_bool: dict[str, Any] = {}
    wr._state_landing_outcome(
        st_non_bool,
        {
            "status": {"rewind_hold": True, "rewind_returned": "yes", "pause_reason": "held_for_advance"},
            "pending_type": "choice_request",
        },
    )
    assert "came back" not in st_non_bool["pacing_guidance"]
    st_held: dict[str, Any] = {}
    wr._state_landing_outcome(
        st_held,
        {"status": {"rewind_hold": True, "pause_reason": "held_for_advance"}},
    )
    assert "holds the game" in st_held["pacing_guidance"] and "current screen" in st_held["pacing_guidance"]

    nested_hold: dict[str, Any] = {
        "_data": {},
        "wait": {
            "_data": {
                "playback_status": {
                    "rewind_nonce": "rw-n",
                    "rewind_hold": True,
                    "pause_reason": "held_for_advance",
                },
                "unread_story": True,
            }
        },
    }
    wr._apply_landing_status(
        nested_hold,
        {"status": {"rewind_nonce": "rw-n", "rewind_hold": True, "pause_reason": "held_for_advance"}},
        "rw-n",
        "Fallback",
    )
    w_guid = nested_hold["wait"]["pacing_guidance"]
    assert "holds the game" in w_guid and "unread story" in w_guid

    strip_ret: dict[str, Any] = {
        "_data": {
            "playback_status": {
                "rewind_nonce": "other",
                "rewind_returned": True,
                "rewind_hold": True,
                "pause_reason": "held_for_advance",
            }
        }
    }
    wr._apply_landing_status(strip_ret, {"status": {"rewind_returned": False}}, "rw-n", None)
    assert "came back" not in strip_ret["pacing_guidance"]

    b_non_bool = wr.build_rewind_landing_render(
        {
            "rows": None,
            "status": {"rewind_hold": True, "rewind_returned": "yes", "pause_reason": "held_for_advance"},
            "pending_type": "choice_request",
        },
        fmt="text",
    )
    assert b_non_bool["pacing_guidance"] == "This rewind landed on a restored menu, held for inspection."
    assert not b_non_bool["_data"].get("stream_closed")

    fin_empty = wr.finalize_rewind_landing_reply({}, {"truncated": True, "rows": []})
    assert "omitted" not in fin_empty["warning"]


def test_wr37_final_boundary_and_cursor_killers() -> None:
    import hashlib
    import json

    ev = {"a": "caf\u00e9", "b": 1}
    expected_cur = hashlib.sha256(
        json.dumps(ev, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:20]
    assert wr._transcript_event_cursor(ev) == expected_cur

    ms_order = wr._merge_status_output(
        {"inventory": ["A"]},
        {"inventory_current": True, "inventory": ["B"]},
    )
    assert ms_order.get("inventory_current") is True

    f_end_at_zero = wr._merge_followup_story_sections(
        [
            {"channel": "text", "text": "Rep", "occurrence_ids": ["o1"]},
            {"channel": "text", "text": "Rep", "occurrence_ids": ["o2"]},
        ],
        [
            {"channel": "text", "text": "BeforeZero"},
            {"channel": "text", "text": "Rep", "occurrence_ids": ["o1"]},
        ],
    )
    assert [s["text"] for s in f_end_at_zero if s["channel"] == "text"] == [
        "BeforeZero",
        "Rep",
        "Rep",
    ]

    l40 = "E" * 40
    tail = f"{l40}\n{l40}\n{l40}"
    assert wr._is_co_terminal_older_story_snapshot(
        tail,
        None,  # type: ignore[arg-type]
        f"Old\n{tail}",
        [{"channel": "text", "text": l40, "occurrence_ids": ["n1"]}],
    ) is False

    r_deliv_only: dict[str, Any] = {
        wr._DELIVERED_STATUS_KEY: "HP: 1",
        "story": [{"type": "narration", "text": "A", "_occurrence_id": "a1"}],
    }
    wr._adopt_render_keeping_story(
        r_deliv_only,
        {"status": "MP: 2", "_story_rows": None},
    )
    assert r_deliv_only["status"] == "MP: 2"

    assert wr._is_own_hook_row({"input_nonce": "in1"}, {"command": "after_input_text", "nonce": ["bad"]}) is False
    assert wr._late_input_confirmation({
        "auto_confirm_unconfirmed": True,
        "auto_confirm_nonce": "hk",
        "command_results": [
            {"nonce": "hk", "success": False, "click_executed": True},
            {"nonce": "hk", "success": True, "click_executed": True},
        ],
    }) is not None
    assert wr._late_hook_receipt(
        {"auto_confirm_nonce": "hk"},
        [{"nonce": "hk", "success": False, "pending": False, "execution_pending": False, "acceptance_unknown": False}],
    ) is not None


def test_wr38_final_overlay_and_landing_boolean_killers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_text_interface(monkeypatch, ["mcp"])
    contrib_then_reorder = [
        {
            "_seq": 1,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": ["Line1", "Line2"],
            "overlay_texts_by_screen": {"p1": ["Line1", "Line2"]},
            "overlay_generations": {"p1": "g1"},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 2,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p2", "p1"],
            "overlay_texts": ["P2", "Line1"],
            "overlay_texts_by_screen": {"p2": ["P2"], "p1": ["Line1"]},
            "overlay_generations": {"p1": "g1"},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 3,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": [],
            "overlay_texts_by_screen": {"p1": []},
            "overlay_generations": {"p1": "g1"},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 4,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": ["Line1", "Line2", "Line3"],
            "overlay_texts_by_screen": {"p1": ["Line1", "Line2", "Line3"]},
            "overlay_generations": {"p1": "g1"},
            "overlay_retained_screens": ["p1"],
        },
        {
            "_seq": 5,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": [],
            "overlay_texts_by_screen": {"p1": []},
            "overlay_generations": {"p1": "g1"},
        },
        {
            "_seq": 6,
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_screens": ["p1"],
            "overlay_texts": ["Line1"],
            "overlay_texts_by_screen": {"p1": ["Line1"]},
            "overlay_generations": {"p1": "g1"},
        },
    ]
    by_idx = {idx: txt for idx, _, txt in wr._rendered_transcript_entries(contrib_then_reorder)}
    assert "Line1" not in by_idx[1] and "P2" in by_idx[1]
    assert "Line2" not in by_idx[3] and "Line3" in by_idx[3]
    assert "Line1" in by_idx[5]

    agg_shrink = [
        {"_seq": 1, "type": "screen_content", "passive_overlay_snapshot": True, "overlay_screens": ["a"], "overlay_texts": ["R1", "R2"]},
        {"_seq": 2, "type": "screen_content", "passive_overlay_snapshot": True, "overlay_screens": ["a"], "overlay_texts": ["R1"]},
        {"_seq": 3, "type": "screen_content", "passive_overlay_snapshot": True, "overlay_screens": ["a"], "overlay_texts": ["R1", "R2", "R3"]},
    ]
    agg_idx = {idx: txt for idx, _, txt in wr._rendered_transcript_entries(agg_shrink)}
    assert 1 not in agg_idx and "R3" in agg_idx[2]


def test_wr39_final_landing_boolean_killers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_text_interface(monkeypatch, ["mcp"])
    false_ret = {
        "rows": [],
        "status": {"rewind_hold": True, "rewind_returned": False, "pause_reason": "held_for_advance"},
        "pending_type": "choice_request",
    }
    st_false: dict[str, Any] = {}
    wr._state_landing_outcome(st_false, false_ret)
    assert "holds the game" not in st_false["pacing_guidance"]
    b_false = wr.build_rewind_landing_render(false_ret, fmt="text")
    assert b_false["pacing_guidance"] == "This rewind landed on a restored menu, held for inspection."

    same_rw: dict[str, Any] = {
        "_data": {
            "playback_status": {"rewind_nonce": "rw-s", "rewind_hold": True, "pause_reason": "held_for_advance"},
            "unread_story": False,
        }
    }
    wr._apply_landing_status(
        same_rw,
        {"status": {"rewind_nonce": "rw-s", "rewind_returned": True, "rewind_hold": True, "pause_reason": "held_for_advance"}},
        "rw-s",
        None,
    )
    assert same_rw["pacing_guidance"].count("came back") == 1


def test_wr40a_timeline_boundary_prefetch_survives_state_then_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from vnflight.client import BridgeClient
    from vnflight.handlers import _observe_timeline_boundaries, handle_tool

    for b_type, reason in (("game_started", None), ("game_resumed", "rollback"), ("game_resumed", "load")):
        cl_b = BridgeClient("http://127.0.0.1:1")
        ctx_b = HandlerContext(cl_b)
        marker = {"type": b_type, "reason": reason, "_seq": 10, "_source_id": "shim", "_source_seq": 90}
        fresh = {"type": "dialogue", "text": "Restored story", "_seq": 11}
        future = {"type": "dialogue", "text": "Prefetched later", "_seq": 13}
        earlier = {"type": "dialogue", "text": "Shown before marker", "_seq": 9}
        snap_row = {"type": "dialogue", "text": "Snapshot", "restored_snapshot": True, "_seq": 7}
        stale_menu = {"type": "choice_request", "id": "old-menu", "_seq": 8}
        cl_b._hold_events([snap_row, stale_menu, earlier, marker, fresh, future])
        _observe_timeline_boundaries(ctx_b, ["not-dict", marker, fresh])
        if reason == "load":
            assert cl_b._prefetched_events == [marker, fresh, future]
            assert cl_b._load_parked_unread == [9]
        else:
            assert cl_b._prefetched_events == [snap_row, earlier, marker, fresh, future]
            assert not getattr(cl_b, "_load_parked_unread", None)
        _observe_timeline_boundaries(ctx_b, [marker, fresh])

    cl_int = BridgeClient("http://127.0.0.1:1")
    ctx_int = HandlerContext(cl_int)
    ev_int = [
        {"type": "ending", "ending": "A", "_seq": 1},
        {"type": "game_started", "_seq": 2},
        {"type": "narration", "text": "Earlier run", "_seq": 3},
        {"type": "game_resumed", "reason": "rollback", "_seq": 4},
        {"type": "narration", "text": "Restored run", "_seq": 5},
    ]
    cl_int._hold_events(ev_int)
    _observe_timeline_boundaries(ctx_int, ev_int)
    assert cl_int._prefetched_events == ev_int

    transport = InMemoryBridgeTransport(tmp_path / "bridge_wr40a").install(monkeypatch)
    try:
        for cmd_name in ("start", "rewind"):
            for out_fmt in ("text", "json"):
                cl_p, shim_p, _ = transport.provision_slot(f"owned-pf-{cmd_name}-{out_fmt}")
                ctx_p = HandlerContext(cl_p, output_format=out_fmt)
                shim_p.push_event({"type": "narration", "text": "Old story"})
                cl_p.poll(timeout=0)
                before_seq = cl_p.cursor
                nonce_p = f"owned-{cmd_name}"
                assert cl_p._post("/command", {"name": cmd_name, "nonce": nonce_p, "args": {}})[0] == 200
                assert shim_p.poll_command()["nonce"] == nonce_p
                shim_p.push_event({"type": "command_result", "command": cmd_name, "nonce": nonce_p, "success": True})
                shim_p.push_event({"type": "game_started"} if cmd_name == "start" else {"type": "game_resumed", "reason": "rollback"})
                for ln in ("Fresh first line.", "Fresh second line."):
                    shim_p.push_event({"type": "dialogue", "character": "Guide", "text": ln})
                shim_p.push_request({"type": "choice_request", "id": "new-menu", "choices": ["Continue", "Wait"]})
                rec_p = cl_p._wait_command_result(cmd_name, timeout=1, after_seq=before_seq, match=lambda e, _n=nonce_p: e.get("nonce") == _n, command_nonce=nonce_p)
                assert rec_p["success"]
                held_p = list(cl_p._prefetched_events)
                handle_tool(ctx_p, "state", {})
                assert cl_p._prefetched_events == held_p
                res_w = handle_tool(ctx_p, "wait", {"timeout": 0.2, "_min_wait": 0})
                txt_w = res_w.get("text", "") if out_fmt == "text" else json.dumps(res_w.get("story", []))
                assert txt_w.count("Fresh first line.") == 1 and txt_w.index("Fresh first line.") < txt_w.index("Fresh second line.")
    finally:
        transport.close()


def test_wr40b_withheld_menu_story_fence_blocks_act_until_wait_delivers_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch
    from vnflight.client import preserve_prefetched_events
    from vnflight.handlers import handle_tool

    transport = InMemoryBridgeTransport(tmp_path / "bridge_wr40b").install(monkeypatch)
    try:
        row_kinds = {
            "stats": {"type": "stats_update", "changed": {"gold": 15}, "previous": {"gold": 10}, "stats": {"gold": 15}},
            "notice": {"type": "notification", "text": "Bell sounds."},
            "line": {"type": "narration", "text": "A stranger blocks the gate."},
        }
        for kind, row_ev in row_kinds.items():
            for route in ("number", "previous_label", "state_then_number", "unpolled_number", "new_label", "unpolled_new_label", "new_label_after_withhold", "unshown_label_after_withhold"):
                cl_q, shim_q, gs_q = transport.provision_slot(f"q-{kind}-{route}")
                assert gs_q is not None
                ctx_q = HandlerContext(cl_q, output_format="json")
                shim_q.push_request({"type": "choice_request", "id": "first", "choices": ["Go", "Leave"]})
                handle_tool(ctx_q, "state", {})
                shim_q.push_event(dict(row_ev))
                shim_q.push_request({"type": "choice_request", "id": "second", "choices": ["Open gate", "Leave"]})
                if not route.startswith("unpolled"):
                    ev_q = cl_q.poll(timeout=0.5)
                    preserve_prefetched_events(cl_q, [e for e in ev_q if e.get("type") != "choice_request"])
                    live_q = handlers.handle_state(ctx_q, {"brief": False})
                    with patch.dict(handlers._HANDLERS, act=lambda _c, _a, _lv=live_q: dict(_lv, ok=True, transaction_state="applied", execution_applied=True)):
                        handle_tool(ctx_q, "act", {"target": "Go"})
                if route.endswith("_after_withhold"):
                    cl_q.presented_decision = None
                if route == "state_then_number":
                    assert not handle_tool(ctx_q, "state", {}).get("pending")
                tgt_q = {"previous_label": "Leave", "new_label": "Open gate", "unpolled_new_label": "Open gate", "new_label_after_withhold": "Open gate", "unshown_label_after_withhold": "Gamma"}.get(route, "1")
                ref_q = handle_tool(ctx_q, "act", {"target": tgt_q, "wait": False})
                assert ref_q.get("reason") == "unread_story" and gs_q.consume_command() is None
                if route == "unshown_label_after_withhold":
                    waited_q = handle_tool(ctx_q, "wait", {"timeout": 0.5})
                    assert waited_q.get("pending") and handle_tool(ctx_q, "act", {"target": "1", "wait": False}).get("ok") is not False
                transport.manager.free_with_status(shim_q.slot_id)
    finally:
        transport.close()


def test_wr41a_navigation_back_recovery_currency_and_story_delivery_agreement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from vnflight.client import BridgeClient
    from vnflight.handlers import _decision_prefix_delivered, _kept_rewind_landing, _story_row_delivered, _undelivered_story_count, handle_tool

    cl_d = BridgeClient("http://127.0.0.1:1")
    cl_d.cursor = 10
    rows_d = [
        {"type": "dialogue", "character": "A", "text": "seen", "_seq": 9},
        {"type": "dialogue", "character": "A", "text": "act-delivered", "_seq": 11, "action_id": 7},
        {"type": "dialogue", "character": "A", "text": "waiting", "_seq": 12},
        {"type": "dialogue", "character": "A", "text": "snap", "_seq": 13, "restored_snapshot": True},
    ]
    cl_d.state = lambda: {"transcript": ["bad", {"_seq": "bad"}, *rows_d]}  # type: ignore[method-assign]
    cl_d._record_delivered_action_events([(7, 11)])
    ctx_d = HandlerContext(cl_d)
    assert [_story_row_delivered(ctx_d, r) for r in rows_d[:3]] == [True, True, False]
    assert _undelivered_story_count(ctx_d) == 1
    assert not _decision_prefix_delivered(ctx_d, {"transcript": rows_d[:3], "pending_request": {"type": "choice_request", "id": "m", "_seq": 14}})
    cl_d.cursor = 12
    assert _undelivered_story_count(ctx_d) == 0
    assert _decision_prefix_delivered(ctx_d, {"transcript": rows_d[:3], "pending_request": {"type": "choice_request", "id": "m", "_seq": 14}})

    assert _kept_rewind_landing(HandlerContext(SimpleNamespace(rewind_landing=lambda _n: {"abandoned": True}, _private_read_depth=0)), "rw1", 1e9) == {"abandoned": True}
    assert _kept_rewind_landing(HandlerContext(SimpleNamespace(rewind_landing=lambda _n: {"rows": []}, _private_read_depth=0)), "rw1", 1e9) is None
    assert _kept_rewind_landing(HandlerContext(SimpleNamespace(rewind_landing=lambda _n: {"rows": ["bad"]}, _private_read_depth=0)), "rw1", 1e9) is None

    transport = InMemoryBridgeTransport(tmp_path / "bridge_wr41a").install(monkeypatch)
    try:
        cl_q, shim_q, _ = transport.provision_slot("owned-quit-wait")
        assert cl_q._post("/command", {"name": "quit", "nonce": "q-1", "args": {}})[0] == 200
        assert shim_q.poll_command()["nonce"] == "q-1"
        shim_q.push_event({"type": "command_result", "command": "quit", "nonce": "q-1", "success": True, "pending": True, "execution_pending": True, "reason": "quit_requested"})
        q_out = cl_q._wait_command_result("quit", timeout=0.5, match=lambda e: e.get("nonce") == "q-1", command_nonce="q-1")
        assert q_out.get("transaction_state") == "executing" and q_out.get("command_nonce") == "q-1"

        cl_b, shim_b, gs_b = transport.provision_slot("back-currency")
        assert gs_b is not None
        ctx_b = HandlerContext(cl_b, output_format="text")
        shim_b.push_event({"type": "dialogue", "character": "Guide", "text": "Pick a road."})
        shim_b.push_request({"type": "choice_request", "id": "m1", "choices": ["Go left", "Go right"]})
        shim_b.push_event({"type": "screen_content", "screens": ["preferences"], "texts": ["Prefs"], "buttons": []})
        handle_tool(ctx_b, "wait", {"timeout": 0.3, "_min_wait": 0})

        def _hook_b(method: str, path_q: str, status: int, _out: bytes) -> None:
            if method == "POST" and path_q.endswith("/command") and status == 200:
                cmd = shim_b.poll_command()
                if cmd and cmd.get("name") == "back":
                    shim_b.push_event({"type": "command_result", "command": "back", "nonce": cmd["nonce"], "instance_id": cmd["instance_id"], "reset_generation": cmd["reset_generation"], "success": True, "presentation_ready": True, "context": {"context": "in_game"}, "screen_content": {"screens": ["choice"], "texts": [], "buttons": []}, "game_state": {"interactions": [], "choices": ["Go left", "Go right"]}, "pending_request": {"type": "choice_request", "id": "m1", "choices": ["Go left", "Go right"]}})

        transport.after_dispatch_hooks.append(_hook_b)
        first_b = handle_tool(ctx_b, "back", {})
        transport.after_dispatch_hooks.pop()
        b_nonce = first_b.get("command_nonce") or first_b.get("nonce")
        shim_b.push_event({"type": "choice_made", "request_id": "m1", "choice": "Go left"})
        shim_b.push_event({"type": "dialogue", "character": "Guide", "text": "Bandits!"})
        shim_b.push_request({"type": "choice_request", "id": "m2", "choices": ["Fight", "Flee"]})
        shim_b.push_event({"type": "game_state", "interactions": [], "choices": ["Fight", "Flee"]})
        handle_tool(ctx_b, "wait", {"timeout": 0.3, "_min_wait": 0})
        again_b = handle_tool(ctx_b, "back", {"command_nonce": b_nonce})
        assert again_b.get("presentation_superseded") is True and not again_b.get("pending") and cl_b.last_choices == ["Fight", "Flee"]
        failed_back = gs_b._command_result_view_locked({"type": "command_result", "command": "back", "nonce": "b-fail", "success": False, "pending_request": {"id": "m1"}})
        assert not failed_back.get("presentation_superseded")
    finally:
        transport.close()


def test_wr41b_rewind_and_advance_unread_story_warnings_and_repeated_landings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.handlers import handle_tool

    transport = InMemoryBridgeTransport(tmp_path / "bridge_wr41b").install(monkeypatch)
    try:
        for tool_nm in ("rewind", "advance"):
            cl_u, shim_u, _ = transport.provision_slot(f"{tool_nm}-unread")
            ctx_u = HandlerContext(cl_u, output_format="text")
            shim_u.push_event({"type": "dialogue", "character": "Guide", "text": "Seen."})
            handle_tool(ctx_u, "wait", {"timeout": 0.2, "_min_wait": 0})

            def _ans_u(m: str, p: str, s: int, _o: bytes, _sh: Any = shim_u, _t: str = tool_nm) -> None:
                if m == "POST" and p.endswith("/command") and s == 200:
                    c = _sh.poll_command()
                    if c:
                        _sh.push_event({"type": "command_result", "command": _t, "nonce": c["nonce"], "success": True})

            transport.after_dispatch_hooks.append(_ans_u)
            assert not handle_tool(ctx_u, tool_nm, {}).get("unread_story")
            for i in (1, 2, 3):
                shim_u.push_event({"type": "dialogue", "character": "Guide", "text": f"Unread {i}."})
            res_u = handle_tool(ctx_u, tool_nm, {})
            transport.after_dispatch_hooks.pop()
            if tool_nm == "rewind":
                assert res_u["unread_story"] is True and res_u["warning"].startswith("3 story line(s)")
            else:  # advance reads them itself
                assert not res_u.get("unread_story") and "story line(s)" not in str(res_u.get("warning"))
                assert [f"Unread {i}." in res_u["text"] for i in (1, 2, 3)] == [True] * 3

        cl_r, shim_r, _ = transport.provision_slot("rewind-repeat")
        ctx_r = HandlerContext(cl_r, output_format="text")
        shim_r.push_event({"type": "context", "context": "in_game"})
        for i in (1, 2, 3):
            shim_r.push_event({"type": "dialogue", "character": "Guide", "text": f"Line {i}."})
        handle_tool(ctx_r, "wait", {"timeout": 0.2, "_min_wait": 0})
        lines_iter = iter(["Line 2.", "Line 1.", "Line 1."])

        def _ans_r(m: str, p: str, s: int, _o: bytes) -> None:
            if m == "POST" and p.endswith("/command") and s == 200:
                c = shim_r.poll_command()
                if c:
                    shim_r.push_event({"type": "command_result", "command": "rewind", "nonce": c["nonce"], "success": True})
                    shim_r.push_event({"type": "game_resumed", "reason": "rollback", "rewind_nonce": c["nonce"]})
                    shim_r.push_event({"type": "dialogue", "character": "Guide", "text": next(lines_iter)})
                    shim_r.push_event({"type": "game_state", "playback_status": {"pause_reason": "held_for_advance", "line_awaits_click": True, "rewind_nonce": c["nonce"]}})

        transport.after_dispatch_hooks.append(_ans_r)
        r1 = handle_tool(ctx_r, "rewind", {})
        r2 = handle_tool(ctx_r, "rewind", {})
        assert "Line 2." in r1["text"] and not r1.get("unread_story") and "Line 1." in r2["text"] and not r2.get("unread_story")
        shim_r.push_event({"type": "dialogue", "character": "Guide", "text": "A new reply."})
        r3 = handle_tool(ctx_r, "rewind", {})
        transport.after_dispatch_hooks.pop()
        assert r3["unread_story"] is True and r3["warning"].startswith("1 story line(s)")
    finally:
        transport.close()


def test_wr42_after_input_hook_first_submission_identity_and_click_deferral(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.handlers import _run_after_input_text_hook

    transport = InMemoryBridgeTransport(tmp_path / "bridge_wr42").install(monkeypatch)
    try:
        client, shim, gs = transport.provision_slot("owned-input-hook")
        assert gs is not None
        dispatched_nonces: list[str] = []
        hook_texts: list[str] = []
        replies = iter([
            {"success": True, "auto_confirm_skipped": "no_confirm_screen"},
            {"success": True, "auto_confirm_skipped": "input_progressed"},
        ])

        def _hook_dispatch(method: str, path_q: str, status: int, _out: bytes) -> None:
            if method == "POST" and path_q.endswith("/command") and status == 200:
                cmd = shim.poll_command()
                if cmd and cmd.get("name") == "after_input_text":
                    dispatched_nonces.append(cmd["nonce"])
                    hook_texts.append(cmd["args"]["text"])
                    rep = next(replies)
                    shim.push_event(dict(type="command_result", command="after_input_text", nonce=cmd["nonce"], **rep))

        transport.after_dispatch_hooks.append(_hook_dispatch)
        res1: dict[str, Any] = {"input_nonce": "owned-input", "success": True}
        _run_after_input_text_hook(
            HandlerContext(client=client),
            res1,
            "owned-text",
            deadline=transport.clock.monotonic() + 2.0,
        )
        transport.after_dispatch_hooks.pop()
        assert hook_texts == ["owned-text", "owned-text"]
        assert dispatched_nonces == ["input-hook-owned-input-0", "input-hook-owned-input-1"]
        assert res1["auto_confirm_skipped"] == "input_progressed"
        assert not gs.pending_commands

        replies_unc = iter([{"success": True, "pending": True, "auto_confirm_skipped": "no_confirm_screen"}])
        transport.after_dispatch_hooks.append(
            lambda m, p, s, _o: (
                shim.push_event(dict(type="command_result", command="after_input_text", nonce=c["nonce"], **next(replies_unc)))
                if (m == "POST" and p.endswith("/command") and s == 200 and (c := shim.poll_command()))
                else None
            )
        )
        res_unc: dict[str, Any] = {"input_nonce": "unc-in", "success": True}
        _run_after_input_text_hook(HandlerContext(client=client), res_unc, "txt", deadline=transport.clock.monotonic() + 2.0)
        transport.after_dispatch_hooks.pop()
        assert "auto_confirm_skipped" not in res_unc

        client.poll(timeout=0)
        client._prefetched_events.clear()

        def _click_hook(m: str, p: str, s: int, _o: bytes) -> None:
            if m == "POST" and p.endswith("/command") and s == 200:
                c = shim.poll_command()
                if c:
                    shim.push_event({"type": "command_result", "command": "after_input_text", "nonce": c["nonce"], "success": True, "click_executed": True})
                    shim.push_event({"type": "narration", "text": "Confirmed via button."})
                    shim.push_request({"type": "choice_request", "id": "after-click", "choices": ["Continue"]})

        transport.after_dispatch_hooks.append(_click_hook)
        res_clk: dict[str, Any] = {"input_nonce": "clk-in", "success": True}
        _run_after_input_text_hook(HandlerContext(client=client), res_clk, "txt", deadline=transport.clock.monotonic() + 0.5)
        transport.after_dispatch_hooks.pop()
        assert res_clk.get("auto_confirmed") is True and not gs.pending_commands

        fail_dispatched: list[str] = []
        transport.after_dispatch_hooks.append(
            lambda m, p, s, _o: (
                (fail_dispatched.append(c["nonce"]), shim.push_event({"type": "command_result", "command": "after_input_text", "nonce": c["nonce"], "success": False, "auto_confirm_skipped": "no_confirm_screen", "error": "hook boom"}))
                if (m == "POST" and p.endswith("/command") and s == 200 and (c := shim.poll_command()))
                else None
            )
        )
        res_fail: dict[str, Any] = {"input_nonce": "fail-in", "success": True}
        _run_after_input_text_hook(HandlerContext(client=client), res_fail, "txt", deadline=transport.clock.monotonic() + 1.0)
        transport.after_dispatch_hooks.pop()
        assert len(fail_dispatched) == 1 and "auto_confirm_error" in res_fail
    finally:
        transport.close()


def _make_wr43_peer(tmp_path: Path, sub: str) -> tuple[Any, Any]:
    from vnflight.bridge import GameState
    from vnflight.client import BridgeClient

    g = GameState(storage_dir=str(tmp_path / sub))
    g.configure_identity(1, "probe")
    c = BridgeClient()

    def _get(path: str, params: Any = None, **_kw: Any) -> tuple[int, Any]:
        p = params or {}
        if path == "/state":
            return 200, g.get_state(since=int(p.get("since", 0)))
        if path == "/transaction":
            if "ack" in p:
                return (200 if g.acknowledge_action_events(p["action_nonce"], int(p["ack"])) == "ok" else 500), {}
            return 200, {"transaction": g.get_action_transaction(p["action_nonce"])}
        if path == "/screen":
            return 200, g.get_screen_response()
        if path == "/pending":
            return 200, {"pending": g.get_pending_request()}
        if path == "/status":
            return 200, {"status": "running"}
        if path == "/game_state":
            return 200, {"game_state": g.get_game_state()}
        raise AssertionError(path)

    c._get = _get  # type: ignore[method-assign]
    g.push_event({"type": "context", "context": "in_game"})
    return g, c


def test_wr43a_action_nonce_drag_preflight_carry_story_and_save_scan_guards(
    tmp_path: Path,
    simulated_host_time: Any,
) -> None:
    _ = simulated_host_time
    from vnflight.save_scan import bounded_save_scan

    g0, c0 = _make_wr43_peer(tmp_path, "p0")
    try:
        for nm in ("act", "adjust", "drag"):
            for bad_n in (None, "", "  ", 42):
                a_in: dict[str, Any] = {"target": "Go", "action_nonce": bad_n}
                if nm == "adjust":
                    a_in["value"] = 0.5
                if nm == "drag":
                    a_in["source"] = "Src"
                assert handlers.handle_tool(HandlerContext(c0), nm, a_in)["reason"] == "invalid_arguments"
        for bad_drag in ({"source": "", "target": "Dst"}, {"source": "Src", "target": "  "}, {"source": None, "target": "Dst"}, {"source": "Src", "target": "Dst", "by": "invalid"}):
            r_dr = handlers.handle_drag(HandlerContext(c0), bad_drag)
            assert r_dr["operation"] == "drag" and r_dr["ok"] is False

        g0.push_event({"type": "narration", "text": "Before."})
        c0.poll()
        assert g0.submit_command_with_ack({"name": "act", "nonce": "n1", "reset_generation": g0.reset_generation, "args": {"index": 1}})[0] and g0.consume_command()
        g0.push_event({"type": "command_result", "command": "act", "success": True, "nonce": "n1"})
        g0.push_event({"type": "narration", "text": "Last words."})
        assert any(e.get("text") == "Last words." for e in c0.wait(timeout=0.1, action_nonce="n1").events)
        g0.push_event({"type": "narration", "text": "Unread."})
        g0.reset(source={"_shim_instance": "old", "carry_story": True})
        assert [e["text"] for e in c0.poll() if e["type"] == "narration"] == ["Unread."]
    finally:
        g0._durability.close()
        g0._close_log()

    win = handlers._StoryWindow(0, 240, 20)
    assert win.new_story({"type": "screen_text", "overlay_screens": ["health"], "passive_overlay_delta": ["health 3"], "overlay_texts": ["health 3"]})
    assert not win.new_story({"type": "screen_text", "overlay_screens": ["health"], "passive_overlay_delta": ["health 4"], "overlay_texts": ["health 4"]})
    for n in range(1050):
        assert win.new_story({"type": "screen_text", "text": "Ch " + chr(0x4E00 + n)})
    assert len(win._screen_lines) == 1024

    local_saves = tmp_path / "local_saves"
    local_saves.mkdir()
    assert handlers.handle_save_scan(None, {"path": str(local_saves)}).get("reason") != "invalid_arguments"
    assert handlers.handle_save_scan(None, {"path": 123})["reason"] == "invalid_arguments"
    for p_bad in (r"\\example\share", "//example/share", r"\\?\C:\saves", r"\\.\C:\saves"):
        assert handlers.handle_save_scan(None, {"path": p_bad})["reason"] == "invalid_arguments"
    assert bounded_save_scan(Path(r"\\example\share"))["error"] == "invalid_arguments"


@pytest.mark.parametrize("failed", [True, False])
def test_wr43b_late_load_recovery_skips_story_before_newest_load_and_reusable_act(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed: bool,
) -> None:
    from in_memory_bridge_transport import SimulatedTransportClock

    gl, cl = _make_wr43_peer(tmp_path, f"pl_{failed}")
    try:
        gl.push_event({"type": "narration", "text": "Before."})
        cl.poll()
        cmd_l = {"name": "load", "nonce": "n1", "instance_id": gl.instance_id, "reset_generation": gl.reset_generation, "args": {"slot": "1-owned"}}
        assert gl.submit_command_with_ack(cmd_l)[0] and gl.consume_command()
        if failed:
            cl._pending_load = {"nonce": "n1", "instance_id": gl.instance_id, "start_seq": 2, "start_generation": gl.reset_generation, "args": cmd_l["args"]}
        else:
            gl.push_event({"type": "command_result", "command": "load", "success": True, "nonce": "n1", "restore_id": "first", "slot": "1-owned"})
            gl.push_event({"type": "game_resumed", "reason": "load", "command_nonce": "n1", "restore_id": "first"})
            gl.push_event({"type": "load_ready", "command_nonce": "n1", "restore_id": "first", "pending_request": None, "screen_content": {}, "game_state": {}})
        gl.push_event({"type": "narration", "text": "Abandoned between saves."})
        if failed:
            gl.push_event({"type": "command_result", "command": "load", "success": False, "nonce": "n1", "command_retired": True, "mutation_may_have_applied": True, "execution_pending": False, "reason": "load_failed_label", "retry_safe": False})
        gl.push_event({"type": "game_resumed", "reason": "load", "restore_id": "second"})
        gl.push_event({"type": "load_ready", "restore_id": "second", "pending_request": None, "screen_content": {}, "game_state": {}})
        gl.push_event({"type": "narration", "text": "Current line."})
        cl._post = lambda *_a, **_kw: (409, {})  # type: ignore[method-assign]
        res_l = handlers.handle_load(HandlerContext(cl), {"command_nonce": "n1"})
        rows_l = cl.poll()
        assert "Abandoned between saves." not in str((rows_l, res_l))
        rendered_l = handlers.render_tool_result_text(res_l) + "\n".join(e.get("text", "") for e in rows_l)
        assert rendered_l.count("Current line.") == 1 and rendered_l.count("1 unread line(s)") == 1
    finally:
        gl._durability.close()
        gl._close_log()

    if failed:
        from vnflight import act_settle, bridge as bridge_mod, client as client_mod, presentation_lane, settle, slot_transactions

        from clock_helpers import FULL_HOST_CLOCK_MODULES, install_clock

        clk = install_clock(monkeypatch, SimulatedTransportClock(), FULL_HOST_CLOCK_MODULES)
        gr, cr = _make_wr43_peer(tmp_path, "p_reusable")
        try:
            gr._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE = 0.0
            gr.push_event({"type": "game_state", "interactions": [{"id": "go", "type": "other", "source": "button", "index": 1, "screen": "hub", "display_label": "Go", "label": "Go"}]})
            gr.push_event({"type": "screen_content", "screens": ["hub"], "buttons": [{"label": "Go", "screen": "hub"}]})
            deliv_r: list[str] = []

            def _post_r(path: str, body: dict[str, Any], **_kw: Any) -> tuple[int, Any]:
                ok_r, msg_r, ack_r = gr.submit_command_with_ack(body)
                cmd_r = gr.consume_command() if ok_r else None
                if cmd_r:
                    deliv_r.append(cmd_r["nonce"])
                    gr.push_event({"type": "command_result", "command": "act", "success": True, "nonce": cmd_r["nonce"], "resolved_as": "button"})
                    gr.push_event({"type": "notification", "text": "Counter +1"})
                return (200 if ok_r else 409), dict(ack_r, message=msg_r)

            cr._post = _post_r  # type: ignore[method-assign]
            ctx_r = HandlerContext(cr)
            cr.poll()
            for _ in range(2):
                handlers.handle_tool(ctx_r, "act", {"target": "Go", "action_nonce": "valid", "wait": False, "timeout": 1.0})
            assert deliv_r == ["valid"]
        finally:
            gr._durability.close()
            gr._close_log()


def test_wr44_host_input_request_finished_item() -> None:
    from vnflight import (
        input_contract,
        lifecycle,
        log_retention,
        owned_notes,
        presentation,
        presentation_lane,
        presented_table,
        process_ownership,
        refusal_log,
        result_json,
        settle,
    )

    assert input_contract.input_request_finished({"type": "input_request", "id": "r1"}, [{"type": "narration", "request_id": "r1"}, {"type": "input_resolved", "request_id": "r2"}]) is False
    assert input_contract.input_request_finished({"type": "input_request", "id": "r1"}, [{"type": "input_resolved", "request_id": "r1"}]) is True
    assert lifecycle.item_is_disabled({"enabled": True, "sensitive": True}) is False
    assert lifecycle.item_is_disabled({"enabled": False}) is True
    lc_end = lifecycle.classify_lifecycle({"status": "ended", "context": {"context": "in_game"}, "pending_request": {"type": "choice_request", "choices": ["A"]}, "game_state": {}, "screen": {"screens": ["choice"]}})
    assert lc_end["suppress_raw_ended"] is True
    lc_gm = lifecycle.classify_lifecycle({"status": "running", "context": {"context": "game_menu"}, "pending_request": {"type": "choice_request", "choices": ["A"]}, "game_state": {}, "screen": {"screens": ["preferences"]}})
    assert lc_gm["suspended_game_menu_pending"] is False
    lc_menu_only = lifecycle.classify_lifecycle({"status": "running", "context": {"context": "in_game"}, "pending_request": {"type": "choice_request", "choices": ["A"]}, "game_state": {}, "screen": {"screens": ["menu"]}})
    assert lc_menu_only["stale_menu_overlay"] is True


def test_wr44_host_log_retention_disabled_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    from types import SimpleNamespace
    from vnflight import (
        input_contract,
        lifecycle,
        log_retention,
        owned_notes,
        presentation,
        presentation_lane,
        presented_table,
        process_ownership,
        refusal_log,
        result_json,
        settle,
    )
    from vnflight.client import BridgeClient
    from vnflight.credentials import Credential, CredentialBinding

    monkeypatch.setenv("VNFLIGHT_LOG_RETENTION", "false")
    assert log_retention._log_retention_disabled() is True
    monkeypatch.setenv("VNFLIGHT_LOG_RETENTION", "1")
    assert log_retention._log_retention_disabled() is False
    ldir = tmp_path / "logs"
    ldir.mkdir()
    (ldir / log_retention.OWNED_LOGS_MANIFEST).write_text("bridge-1.log\nbridge-2.log\n", encoding="utf-8")
    for idx, age in enumerate((10.0, 999999.0), 1):
        fp = ldir / f"bridge-{idx}.log"
        fp.write_bytes(b"x" * 16)
        os.utime(fp, (1_700_000_000.0 - age, 1_700_000_000.0 - age))
    log_retention._last_prune_at.clear()
    monkeypatch.setattr(log_retention, "LOG_RETENTION_LIMITS", {"bridge-": (1, 1024)})
    assert log_retention.prune_owned_logs(str(ldir), now=1_700_000_000.0, force=False) == ["bridge-2.log"]
    assert log_retention.prune_owned_logs(str(ldir), now=1_700_000_000.0, force=False) == []

    note_p = tmp_path / "owned.note.json"
    assert owned_notes.write_owned_note(note_p, {"k": 1}) is True
    with monkeypatch.context() as mp:
        mp.setattr(owned_notes.JsonlStore, "stage", lambda *_a: pytest.fail("Should skip rewrite when bytes match"))
        assert owned_notes.write_owned_note(note_p, {"k": 1}) is True

    ctx_pl = HandlerContext(BridgeClient("http://127.0.0.1:1"))
    assert presentation_lane._presentation_watchdog_at(ctx_pl, "wait", {"timeout": 10}, 100.0) == 115.0
    assert presentation_lane._presentation_watchdog_at(ctx_pl, "state", {"timeout": 10}, 100.0) == 405.0
    snap_before = presentation_lane._binding_snapshot(ctx_pl)
    ctx_pl.overlay.timeline_source_sequences["s1"] = 5
    presentation_lane._finish_binding_transition(ctx_pl, snap_before, forced=False)
    assert ctx_pl.overlay.timeline_source_sequences == {"s1": 5}
    presentation_lane._finish_binding_transition(ctx_pl, snap_before, forced=True)
    assert ctx_pl.overlay.timeline_source_sequences == {}
    assert presentation_lane.run_public_tool(ctx_pl, "wait", {}, lambda *_a: "raw-non-dict") == "raw-non-dict"

    d_only: dict[str, Any] = {}
    r_only: dict[str, Any] = {}
    presentation.set_presentation(d_only, snapshot={"s": 1}, decision={"surface": "a"})
    presentation.set_presentation(r_only, snapshot={"s": 2}, decision={"surface": "b"})
    assert presented_table.rendered_binding({"buttons": "1: Go", "_data": d_only})[2] == {"s": 1}
    assert presented_table.rendered_binding({"buttons": "1: Go", **r_only})[2] == {"s": 2}

    with pytest.raises(ValueError):
        process_ownership.capture_registered_process(0)

    cl_rf = BridgeClient("http://127.0.0.1:9")
    cl_rf.credential = Credential("slot", CredentialBinding("http://127.0.0.1:9", "bl-1", "gl-1", 1), "tok")
    cl_rf.session_runtime = SimpleNamespace(data_dir=None)
    monkeypatch.setattr(refusal_log, "user_data_dir", lambda: tmp_path / "udir")
    assert str(tmp_path / "udir") in str(refusal_log.refusal_log_path(cl_rf))
    assert "\\u2603" in refusal_log._refusal_log_line({"msg": "\u2603"})

    fj_app = result_json.friendly_json_result("act", {"ok": True, "action_outcome": "applied", "transaction": {"reason": "r-app"}, "wait": {"text": "w"}, "keep": 1, "drop_none": None})
    assert fj_app["text"] == "w" and "drop_none" not in fj_app and "reason" not in fj_app and fj_app["keep"] == 1
    fj_fail = result_json.friendly_json_result("act", {"ok": False, "action_outcome": "failed", "transaction": {"reason": "r-fail"}})
    assert fj_fail.get("reason") == "r-fail"

    obs_a = settle._ActSettleObserver(
        SimpleNamespace(client=SimpleNamespace()),
        pre_surface_sig=None,
        story_entry=False,
        rescrape_expected=False,
        issued_at=10.0,
    )
    obs_a._source_id, obs_a._source_seq, obs_a._admission_seq = "s1", None, None
    assert obs_a.anchored is False
    obs_a.evidence({"_data": {"story": [{"type": "notification", "text": "N", "source": "story"}, {"type": "narration", "text": "L", "source": "story"}]}, "text": "L"}, now=11.0)
    assert "notification" not in (obs_a._script_story_signature or "") and "narration" in (obs_a._script_story_signature or "")


def test_wr45_completed_input_preserves_story_handback_and_cli_mcp_refusal_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from types import SimpleNamespace
    from vnflight import cli, lib, mcp, session_runtime
    from vnflight.client import BridgeClient

    for ending in ("choice_withdrawn", "choice_resolved", "input_resolved"):
        from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

        now = [1000.0]
        with monkeypatch.context() as mp:
            install_clock(mp, SimpleNamespace(monotonic=lambda: now[0]), HANDLER_CLOCK_MODULES)
            handback = handlers._WaitStoryHandback(None, seconds=20, armed=True, since=now[0])
            assert not handback([{"type": ending}, {"type": "narration", "text": "Story continues"}])
            for elapsed in range(1, 21):
                now[0] = 1000.0 + elapsed
                assert bool(handback([{"type": "narration", "text": "Another line"}])) == (elapsed == 20)

    calls_w: list[str] = []
    stub_cl = SimpleNamespace(calls=calls_w, wait=lambda **_kw: calls_w.append("wait"))
    with monkeypatch.context() as mp:
        mp.setattr(cli, "_make_session", lambda *_a: stub_cl)
        mp.setattr(cli, "_save_session", lambda *_a: None)
        for blank_nonce in ("", " "):
            parsed_w = cli.build_parser().parse_args(["wait", "--action-nonce", blank_nonce, "--timeout", "1"])
            assert cli.cmd_wait(parsed_w, object()) == 1 and not calls_w

    cmd_calls: list[str] = []
    save_cl = BridgeClient("http://127.0.0.1:1")
    monkeypatch.setattr(save_cl, "command", lambda *_a, **_kw: cmd_calls.append("command"))
    norm_args = mcp.normalize_tool_arguments({"name": "save", "args": {"name": None}})
    save_rep = handlers.handle_tool(HandlerContext(save_cl), "command", norm_args)
    assert save_rep.get("reason") == "invalid_save_arguments" and not cmd_calls

    import time as std_time
    (tmp_path / "game").mkdir()
    (tmp_path / "owned.cmd").write_text("@echo off", encoding="utf-8")
    (tmp_path / "owned.cmd").chmod(0o755)
    (tmp_path / "game" / lib.LAUNCH_FILE_NAME).write_text(
        json.dumps({"launch_id": "other", "written_at": std_time.time()}), encoding="utf-8"
    )
    game_entry = {"id": "new", "launch_cmd": "owned.cmd", "handoff": "environment"}
    monkeypatch.setattr(lib, "discover_games", lambda *_: [game_entry])
    monkeypatch.setattr(lib, "shim_report", lambda *_: (None, None))
    monkeypatch.setattr(lib, "_find_game_install_path", lambda *_: tmp_path)
    runtime = SimpleNamespace(
        data_dir=tmp_path / "private",
        refresh=lambda: {"reservations": {}},
        binding=SimpleNamespace(bridge_url="http://127.0.0.1:8385", bridge_launch_id="test"),
    )
    l_cl = BridgeClient()
    l_cl.slot_prefix = "/1"
    l_cl.session_runtime = runtime
    l_cl.credential = SimpleNamespace(binding=SimpleNamespace(game_launch_id="old"))
    l_cl.is_up = lambda **_kw: True
    monkeypatch.setattr(
        session_runtime,
        "probe_bridge",
        lambda *_a, **_k: {"bridge_launch_id": "test", "shim_protocol_version": session_runtime.SHIM_PROTOCOL_VERSION},
    )
    ctx_l = HandlerContext(l_cl, games_dir=tmp_path)
    cli_runs: list[Any] = []
    ctx_l.hooks.run_cli = lambda *a, **_kw: cli_runs.append(a) or {"error": "unexpected command"}
    l_params = mcp.apply_private_launch_policy("launch", {"game_id": "new"}, shared_bridge=False)
    l_res = handlers.handle_tool(ctx_l, "launch", l_params)
    assert not cli_runs and l_cl.slot_prefix == "/1"
    assert l_res.get("reason") == "launch_preflight_failed" and "unclaimed" in l_res["error"]


def test_wr46_input_success_with_trailing_read_outage_delivers_both_across_formats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clock_helpers import HOST_CLOCK_MODULES, install_clock
    from in_memory_bridge_transport import SimulatedTransportClock
    from vnflight import client as client_mod, mcp
    from vnflight.client import BridgeClient

    clock = install_clock(monkeypatch, SimulatedTransportClock(), HOST_CLOCK_MODULES)
    monkeypatch.setattr(
        client_mod,
        "bridge_urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("simulated bridge outage")),
    )

    for rows in (False, True):
        for fmt in ("text", "json", "debug"):
            for status in (0, 403, 500):
                cl = BridgeClient()
                cl.slot_prefix = "/test"
                cl._bridge_up = True
                cl.is_up = lambda _c=cl, **_kw: _c._bridge_up  # type: ignore[method-assign]
                base_state = {
                    "status": "running",
                    "instance_id": "game",
                    "reset_generation": 0,
                    "transcript": [],
                    "game_state": {},
                    "pending_request": {"type": "input_request", "id": "name", "prompt": "Name?"},
                }
                done: list[str] = []

                def _get(path: str, *_a: Any, _d: list[str] = done, _r: bool = rows, _s: int = status, _cl: BridgeClient = cl, _bs: dict[str, Any] = base_state, **_kw: Any) -> tuple[int, Any]:
                    if path == "/input-result":
                        if _d:
                            _d.append("confirmed")
                            return 200, {"status": "resolved", "request_id": "name", "instance_id": "game", "reset_generation": 0, "success": True, "input_nonce": "i1", "masked": True, "attempt_matches": True, "resolved_by": "external"}
                        return 200, {"status": "available", "request_id": "name", "instance_id": "game", "reset_generation": 0}
                    if path == "/state" and len(_d) < 2:
                        return 200, dict(_bs)
                    if path == "/state" and _r and len(_d) == 2:
                        _d.append("story")
                        return 200, dict(_bs, pending_request=None, event_counter=1, transcript=[{"type": "narration", "text": "A bell rings.", "_seq": 1}])
                    if path == "/screen" and _r:
                        return 200, {"screen": {}}
                    if _s:
                        _cl._mark_up()
                        _cl.last_http_status = _s
                        _cl.last_http_error = "read failed"
                        return _s, {"error": "read failed"}
                    _cl._bridge_up = False
                    return 0, {}

                def _post(path: str, _data: Any, *_a: Any, _d: list[str] = done, **_kw: Any) -> tuple[int, Any]:
                    assert path == "/act"
                    _d.append("sent")
                    return 200, {"ok": True}

                cl._get, cl._post = _get, _post
                ctx = HandlerContext(cl, output_format="json" if fmt == "debug" else fmt)
                res = handlers.handle_tool(ctx, "input_text", {"text": "Sam", "wait": True, "timeout": 0.4})
                rendered = mcp._mcp_result_text("input_text", {}, res, fmt)
                assert res["action_outcome"] == "applied" and done.count("sent") == 1
                if rows:
                    assert "A bell rings." in rendered
                assert "bridge" in rendered.lower() and "do not resend" in rendered.lower()


def test_wr47_caller_boundary_external_link_act_and_rewind_landing_application(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from in_memory_bridge_transport import InMemoryBridgeTransport

    transport = InMemoryBridgeTransport(tmp_path / "bridge_wr47").install(monkeypatch)
    try:
        client, shim, _ = transport.provision_slot("owned-wr47-caller")
        ctx = HandlerContext(client, output_format="json")

        shim.push_request({
            "id": "menu-link",
            "type": "choice_request",
            "choices": [{"label": "Visit manual"}, {"label": "Continue story"}],
        })
        shim.push_event({
            "type": "game_state",
            "interactions": [
                {"id": "c0", "index": 1, "type": "choice", "source": "choice", "display_label": "Visit manual", "action_strs": ["OpenURL('https://manual.example')"]},
                {"id": "c1", "index": 2, "type": "choice", "source": "choice", "display_label": "Continue story", "action_strs": ["Return(1)"]},
            ],
        })
        st0 = handlers.handle_tool(ctx, "state", {})
        assert "error" not in st0 and st0.get("pending") is not None

        def _drive_shim(method: str, path_q: str, status: int, _out: bytes) -> None:
            if method != "POST" or not path_q.endswith("/command") or status != 200:
                return
            cmd = shim.poll_command()
            if cmd is None:
                return
            if cmd["name"] == "act":
                shim.push_event({
                    "type": "command_result", "command": "act", "nonce": cmd["nonce"],
                    "action_id": cmd.get("action_id", 1), "success": True, "execution_applied": True,
                    "external_link_returned": True, "opened": False, "outcome_unconfirmed": True,
                    "urls": ["https://manual.example"],
                })
            elif cmd["name"] == "rewind":
                rw_nonce = cmd["nonce"]
                shim.timeline_serial += 1
                shim.push_event({
                    "type": "command_result", "command": "rewind", "nonce": rw_nonce,
                    "success": True, "execution_applied": True,
                })
                shim.push_event({
                    "type": "game_resumed", "reason": "rollback", "rewind_nonce": rw_nonce,
                    "timeline_serial": shim.timeline_serial,
                })
                shim.push_event({
                    "type": "dialogue", "speaker": "Guide", "text": "Back at the crossroads.",
                    "timeline_serial": shim.timeline_serial,
                })
                shim.push_request({
                    "id": "menu-restored", "type": "choice_request",
                    "choices": [{"label": "North"}, {"label": "South"}],
                })
                shim.push_event({
                    "type": "game_state", "timeline_serial": shim.timeline_serial,
                    "playback_status": {"rewind_hold": True, "rewind_nonce": rw_nonce, "pause_reason": "held_for_advance"},
                    "interactions": [
                        {"id": "r0", "index": 1, "type": "choice", "source": "choice", "display_label": "North", "action_strs": ["Return(0)"]},
                        {"id": "r1", "index": 2, "type": "choice", "source": "choice", "display_label": "South", "action_strs": ["Return(1)"]},
                    ],
                })

        transport.after_dispatch_hooks.append(_drive_shim)

        act_rep = handlers.strip_internal_result_fields(handlers.handle_tool(ctx, "act", {"target": 1, "timeout": 1.0}))
        assert act_rep["external_link_returned"] is True and act_rep["urls"] == ["https://manual.example"]
        assert "do not repeat the action just to open the url" in str(act_rep.get("warning", "")).lower()
        assert not any(k.startswith("_") and k != "_footer" for k in act_rep)

        rw_rep = handlers.strip_internal_result_fields(handlers.handle_tool(ctx, "rewind", {"timeout": 1.5}))
        assert rw_rep["action_outcome"] == "applied"
        cursor_after_first = client.cursor
        shim.push_event({"type": "narration", "text": "Unread after landing", "timeline_serial": shim.timeline_serial})
        rw_replay = handlers.strip_internal_result_fields(
            handlers.handle_tool(ctx, "rewind", {"command_nonce": rw_rep["command_nonce"], "timeout": 1.0})
        )
        assert rw_replay["action_outcome"] == "applied" and client.cursor == cursor_after_first
    finally:
        transport.close()


def test_wr48_failed_act_recovery_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight.client import BridgeClient

    for verdict in (
        {"_resync_failed": "Action surface changed"},
        {"transaction_state": "failed"},
        {"transaction": {"transaction_state": "rejected"}},
    ):
        res_f = {"ok": False, "success": False, "error": "No active choice request", **verdict}
        with monkeypatch.context() as mp:
            mp.setattr(_act_settle_handlers, "handle_wait", lambda *_a, **_k: pytest.fail("Drained unrelated story"))
            mp.setattr(_act_settle_handlers, "_wait_for_rendered_state_change", lambda *_a, **_k: pytest.fail("Recovered scene"))
            out_f = handlers._recover_failed_act_after_advance(
                HandlerContext(BridgeClient("http://127.0.0.1:1")), res_f,
                {"pending": {"choices": ["Old"]}}, ("old",), {"target": "1"},
            )
            assert out_f == res_f and out_f["ok"] is False

    with monkeypatch.context() as mp:
        ctx_rs = HandlerContext(BridgeClient("http://127.0.0.1:1"))
        before_s = {"pending": {"choices": [{"index": 1, "label": "Left"}]}}
        after_s = {"story": [{"type": "narration", "text": "Other branch"}], "pending": {"choices": [{"index": 1, "label": "Continue"}]}}
        mp.setattr(_act_settle_handlers, "_target_was_visible_before_act", lambda *_a: True)
        mp.setattr(_act_settle_handlers, "_run_resync_for_act_retry", lambda *_a, **_k: {"ok": True})
        mp.setattr(ctx_rs.client, "pending", lambda: None)
        mp.setattr(_act_settle_handlers, "handle_state", lambda *_a, **_k: after_s)
        mp.setattr(_act_settle_handlers, "handle_wait", lambda *_a, **_k: pytest.fail("Consumed other branch"))
        base_err = {"ok": False, "success": False, "error": "No active choice request"}
        ref_rs = handlers._retry_failed_act_after_resync(ctx_rs, base_err, target="1", act_target="1", pre_rendered=before_s)
        assert "surface changed" in ref_rs["_resync_failed"]
        out_rs = handlers._recover_failed_act_after_advance(ctx_rs, ref_rs, before_s, ("old",), {"target": "1"})
        assert out_rs["ok"] is False and out_rs["error"] == base_err["error"] and "story" not in out_rs


def test_wr49_decision_prefix_delivered_and_rescued_transcript_dedup() -> None:
    from types import SimpleNamespace

    cl_p = SimpleNamespace(cursor=4, _prefetched_events=[])
    ctx_p = SimpleNamespace(client=cl_p, overlay=SimpleNamespace(transcript_rescued_seqs=set()))
    raw_p = {"pending_request": {"_seq": 8}, "transcript": [{"type": "narration", "_seq": 6, "text": "Before"}]}
    assert not handlers._decision_prefix_delivered(ctx_p, raw_p)
    cl_p.cursor, cl_p._prefetched_events = 8, raw_p["transcript"]
    assert not handlers._decision_prefix_delivered(ctx_p, raw_p)
    cl_p._prefetched_events = []
    assert handlers._decision_prefix_delivered(ctx_p, raw_p)

    ctx_r = SimpleNamespace(overlay=SimpleNamespace(transcript_rescued_seqs={5}))
    res_r = SimpleNamespace(events=[{"type": "game_started", "_seq": 4}, {"type": "narration", "_seq": 5, "text": "LATE"}])
    handlers._drop_already_rescued_transcript_events(ctx_r, res_r)
    assert [e["_seq"] for e in res_r.events] == [4] and ctx_r.overlay.transcript_rescued_seqs == {5}


def test_wr49_unread_story_fence_and_load_readiness_continuation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clock_helpers import HOST_CLOCK_MODULES, install_clock
    from types import SimpleNamespace
    from in_memory_bridge_transport import InMemoryBridgeTransport, SimulatedTransportClock
    from host_spec_helpers import MockClient, MockWaitResult
    from host_spec_helpers import load_readiness_client as load_client, load_readiness_frame as load_frame, load_readiness_reader as load_reader
    from vnflight.client import BridgeClient

    clock = install_clock(monkeypatch, SimulatedTransportClock(), HOST_CLOCK_MODULES)
    m_cl = MockClient()
    m_cl.cursor = 6
    m_cl._wait_result = MockWaitResult(events=[{"type": "narration", "text": "First", "_seq": 6}])
    m_cl._state = {
        "status": "waiting_for_input", "event_counter": 9,
        "pending_request": {"type": "choice_request", "id": "next", "_seq": 9, "choices": ["Choose now"]},
        "transcript": [{"type": "narration", "text": "Before menu", "_seq": 7}],
    }
    m_ctx = HandlerContext(client=m_cl)
    out_w1 = handlers.handle_wait(m_ctx, {"timeout": 0.1})
    assert "First" in out_w1.get("text", "") and not out_w1.get("pending") and "Choose now" not in str(out_w1)
    m_cl.cursor = 9
    m_cl._wait_result = MockWaitResult(events=m_cl._state["transcript"], pending=m_cl._state["pending_request"])
    out_w2 = handlers.handle_wait(m_ctx, {"timeout": 0.1})
    assert "Before menu" in out_w2.get("text", "") and "Choose now" in str(out_w2.get("pending"))

    for with_nar in (False, True):
        ctx_ov = HandlerContext(client=BridgeClient())
        ov_rows: list[dict[str, Any]] = [
            {"type": "screen_content", "_seq": 10, "passive_overlay_snapshot": True, "passive_overlay_delta": ["LAST ANSWER"], "overlay_texts": ["LAST ANSWER"], "overlay_screens": ["terminal"]},
            {"type": "game_resumed", "reason": "rollback", "_seq": 11},
        ]
        if with_nar:
            ov_rows.insert(0, {"type": "narration", "_seq": 9, "text": "Before"})
        ev_box = SimpleNamespace(events=ov_rows)
        assert [r["text"] for r in handlers._book_drained_overlay_events(ctx_ov, ev_box)] == ["LAST ANSWER"]
        assert ev_box.events[-2]["texts"] == ["LAST ANSWER"] and ev_box.events[-1]["type"] == "game_resumed"

    lc = load_client()
    l_state = load_frame(ready=True, rows=[{"type": "game_resumed", "reason": "load", "_seq": 11, "command_nonce": "load"}, {"type": "narration", "text": "Restored prose", "_seq": 12}])
    l_state["status"] = "waiting_for_input"
    load_reader(monkeypatch, lc, [l_state])
    monkeypatch.setattr(lc, "screen", lambda **_kw: {})
    l_out = handlers.handle_load(HandlerContext(lc), {"slot": "checkpoint", "command_nonce": "load", "_transport_deadline": clock.monotonic() + 1.0})
    assert handlers.render_tool_result_text(l_out).count("[Game loaded:") == 1

    transport = InMemoryBridgeTransport(tmp_path / "bridge_wr48").install(monkeypatch)
    try:
        peer, _shim, gs = transport.provision_slot("owned-missing-receipt")
        assert gs is not None
        gs.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Go"]})
        assert gs.submit_command_with_ack({"name": "act", "args": {"index": 1}, "nonce": "lost", "reset_generation": 0})[0]
        gs.consume_command()
        gs._act_transactions["lost"]["dispatched_at"] -= gs._ACTION_LEASE_TTL + 1
        out_lost = handlers.handle_wait(HandlerContext(peer), {"action_nonce": "lost", "timeout": 0.5})
        assert not out_lost["ok"] and out_lost["outcome_unconfirmed"] and not out_lost["retry_safe"]
        assert "ask the game owner to stop" in handlers.render_tool_result_text(out_lost)
    finally:
        transport.close()


import pytest

from host_spec_helpers import MockClient, MockWaitResult
from vnflight.handlers import HandlerContext, handle_wait, render_tool_result_text


@pytest.mark.parametrize("live_state_available", [False, True])
def test_wr_mss_scoped_wait_fetches_modal_body_instead_of_game_state_witness(
    simulated_host_time, live_state_available,
):
    client = MockClient()
    button = {
        "label": "CLOSE", "screen": "archive_panel", "actions": ["Return"],
        "category": "navigation", "index": 1,
    }
    game_state = {
        "type": "game_state", "_seq": 22,
        "_source_id": "shim", "_source_seq": 12,
        "modal_overlay_screens": ["archive_panel"],
        "screen_buttons": [button],
        "interactions": [{
            "id": "archive_panel:CLOSE", "display_label": "CLOSE",
            "screen": "archive_panel", "type": "choice", "index": 1,
            "action_names": ["Return"], "category": "navigation",
        }],
    }
    client._game_state = game_state if live_state_available else None
    client._screen = {
        "type": "screen_content", "_seq": 20,
        "_source_id": "shim", "_source_seq": 10,
        "overlay_active": True,
        "modal_overlay_screens": ["archive_panel"],
        "texts": ["ARCHIVE", "Selected record description."],
        "overlay_texts": ["ARCHIVE", "Selected record description."],
        "buttons": [button],
    }
    client._wait_result = MockWaitResult(
        screen=game_state,
        events=[
            {"type": "screen_text", "texts": ["Selected record description."],
             "screens": ["archive_panel"], "_seq": 21, "action_id": 26},
            {"type": "inventory_update", "items": [{"name": "Receipt"}]},
            {"type": "narration", "text": "A genuinely separate observation.",
             "_seq": 23},
            {"type": "narration", "text": "A genuinely separate observation.",
             "_seq": 24},
        ],
        transaction={
            "action_id": 26, "action_nonce": "preview",
            "transaction_state": "settled", "resolved_as": "button",
            "interaction_type": "info",
        },
    )

    result = handle_wait(
        HandlerContext(client=client), {"action_nonce": "preview", "timeout": 2},
    )
    rendered = render_tool_result_text(result)

    assert "ARCHIVE" in rendered
    assert rendered.count("Selected record description.") == 1
    assert rendered.count("A genuinely separate observation.") == 2
    assert "Receipt" in rendered
    assert result["_data"]["_overlay_active"] is True
    assert len([call for call in client.calls if call[0] == "wait"]) == 1


import pytest

from vnflight import handlers


def test_wr_psh_a_consumed_status_survives_two_promotions():
    result = {'text': 'older', 'status': '[inventory updated] bread',
              '_data': {'status': {'inventory': ['bread']}}}
    handlers._merge_newer_render(result, {'text': 'w1', 'status': 'advancing', '_data': {'status': 'advancing'}}, keep_story=False)
    handlers._merge_newer_render(result, {'text': 'w2', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    assert 'bread' in result['status'] and 'Waiting for choice' in result['status']
    assert result['status'].count('bread') == 1


def test_wr_psh_absorbing_a_wait_does_not_repeat_an_ending_by_sequence():
    result = {'text': 'kept', 'endings': [{'seq': 5, 'name': 'good'}]}
    handlers._merge_newer_render(result, {'endings': [{'seq': 5, 'name': 'good', 'text': 'The End'}],
                                                    'lifecycle': [{'seq': 6, 'kind': 'game_ended'}]}, keep_story=True, adopt_state=False)
    assert len(result['endings']) == 1 and result['lifecycle'] == [{'seq': 6, 'kind': 'game_ended'}]


def test_wr_psh_a_recovered_observation_keeps_a_status_consumed_two_promotions_ago():
    # The non-current render once read the marker the promotion had replaced.
    result = {'text': 'older', 'status': '[inventory updated] bread',
              '_data': {'status': {'inventory': ['bread']}}}
    handlers._merge_newer_render(result, {'text': 'w1', 'status': 'advancing', '_data': {}}, keep_story=False)
    handlers._merge_newer_render(result, {'text': 'w2', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    result['surface_current'] = False
    text = handlers.render_tool_result_text(result)
    assert 'bread' in text and 'Waiting for choice' not in text


def _psh_consumed():
    return {'text': 'A gift arrived.', 'status': '[inventory updated] bread',
            '_data': {'status': {'inventory': ['bread']}}}


def _psh_carried_by(path):
    if path == 'story_preserving':
        result = _psh_consumed()
        handlers._merge_newer_render(result, {'text': 'Next line.', '_data': {}}, keep_story=True)
    else:
        result = {'text': 'Current screen.', '_data': {}}
        handlers._merge_newer_render(result, _psh_consumed(), keep_story=True, adopt_state=False)
    return result


@pytest.mark.parametrize('path', ['story_preserving', 'absorb'])
def test_wr_psh_every_carry_path_keeps_a_consumed_status_for_later_hops(path):
    # The preserving and absorbing paths once kept the display string but not its consumed provenance.
    result = _psh_carried_by(path)
    handlers._merge_newer_render(result, {'text': 'Next screen.', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    handlers._merge_newer_render(result, {'text': 'Last screen.', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    assert result['status'].count('bread') == 1 and 'Waiting for choice' in result['status']
    result['surface_current'] = False
    text = handlers.render_tool_result_text(result)
    assert 'bread' in text and 'Waiting for choice' not in text


def test_wr_psh_two_consumed_updates_are_both_kept_once():
    result = _psh_consumed()
    second = {'text': 'Coins.', 'status': '[stats updated] coins +2', '_data': {'status': {'coins': 2}}}
    handlers._merge_newer_render(result, second, keep_story=False)
    handlers._merge_newer_render(result, {'text': 'Then.', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    assert result['status'].count('bread') == 1 and result['status'].count('coins +2') == 1


def test_wait_rechecks_unread_question_before_binding_a_successor(tmp_path, monkeypatch):
    from urllib.parse import urlsplit
    transport = InMemoryBridgeTransport(tmp_path).install(monkeypatch)
    try:
        client, _, game = transport.provision_slot("changing-menu")
        ctx = HandlerContext(client)
        game.set_pending_request(dict(type="choice_request", id="first", choices=["North", "South"]))
        reads = None

        def change_during_recheck(method, url, data):
            nonlocal reads
            if reads is None and "/transcript" in url:
                reads = 0
            if reads is not None and urlsplit(url).path.endswith("/state") and "since" not in url:
                reads += 1
                if reads == 1:
                    game.push_event(dict(type="choice_resolved", request_id="first", id="first", label="South"))
                if reads == 2:
                    game.push_event(dict(type="narration", text="Which planet has rings?"))
                    game.set_pending_request(dict(type="choice_request", id="second", choices=["Earth", "Saturn"]))

        transport.before_dispatch_hooks.append(change_during_recheck)
        first = handlers.handle_tool(ctx, "wait", dict(timeout=2, _public_wait=True))
        assert first["unread_story"] and not first.get("pending")
        assert "Earth" not in render_tool_result_text(first)
        handlers.handle_tool(ctx, "act", dict(target="1", wait=False, action_nonce="early"))
        assert game.consume_command() is None
        next_wait = handlers.handle_tool(ctx, "wait", dict(timeout=2, _public_wait=True))
        text = render_tool_result_text(next_wait)
        assert text.index("Which planet has rings?") < text.index("1: Earth") < text.index("2: Saturn")
    finally:
        transport.close()


@pytest.fixture
def late_save_failure(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from vnflight.reader_continuation import attach_reader
    transport = InMemoryBridgeTransport(tmp_path).install(monkeypatch)
    try:
        client, _, game = transport.provision_slot("owned-reader")
        client.session_runtime = SimpleNamespace(path=tmp_path / "synthetic-agent.json")
        game.push_event(dict(type="game_state", see_visuals=True))
        game.push_event(dict(type="narration", text="Already read."))
        ctx = HandlerContext(client)
        assert attach_reader(ctx, mark_new=False)
        client.poll(timeout=0)
        receipt = client.command("save", slot="owned-slot", _deadline=transport.clock.monotonic() + 0.1)
        nonce = receipt["command_nonce"]
        assert nonce in client._command_receipt_watches
        assert game.consume_command()["nonce"] == nonce
        ctx.reader_continuation.save(ctx)
        game.push_event(dict(type="command_result", command="save", nonce=nonce,
                             success=False, error="Simulated failure."))
        yield ctx, game, nonce
    finally:
        transport.close()


def test_state_waits_for_late_save_failure_before_offering_exit(late_save_failure):
    ctx, game, nonce = late_save_failure
    game.set_pending_request(dict(type="choice_request", id="question", choices=["Exit", "Continue"]))
    for _ in range(2):
        result = handlers.handle_tool(ctx, "state", {})
        assert result["unread_story"] and "Exit" not in render_tool_result_text(result)
        assert nonce in ctx.client._command_receipt_watches
    handlers.handle_tool(ctx, "act", dict(target=1, wait=False, action_nonce="early"))
    assert game.consume_command() is None
    text = render_tool_result_text(handlers.handle_tool(ctx, "wait", dict(timeout=1, _public_wait=True)))
    assert text.index("Simulated failure.") < text.index("1: Exit")
    assert nonce not in ctx.client._command_receipt_watches


def test_reader_restart_delivers_late_command_failure_exactly_once(late_save_failure):
    from vnflight.client import BridgeClient
    from vnflight.reader_continuation import attach_reader
    ctx, game, nonce = late_save_failure
    game.push_event(dict(type="narration", text="The cat sits on the mat."))

    def restart():
        client = BridgeClient(ctx.client.bridge_url, credential=ctx.client.credential)
        client.session_runtime = ctx.client.session_runtime
        restored = HandlerContext(client)
        assert attach_reader(restored)
        return restored

    resumed = restart()
    assert resumed.client._command_receipt_watches == {nonce: "save"}
    result = handlers.handle_tool(resumed, "wait", dict(timeout=1, _public_wait=True))
    text = render_tool_result_text(result)
    assert text.count(nonce) == 1
    assert text.index("Simulated failure.") < text.index("The cat sits on the mat.")
    resumed.reader_continuation.save(resumed)
    assert restart().client._command_receipt_watches == {}
