"""Contract specification for act_resolution handler seams, binding authority, label fences, and duplicate button identity."""

from __future__ import annotations

from vnflight import act_handlers as _act_handlers
from format_helpers import patch_text_interface
from types import SimpleNamespace
from typing import Any
from hypothesis import strategies as st
import pytest
from vnflight import act_resolution as ar
from vnflight import format as fmt_mod
from vnflight.decision import decision_target_key
from vnflight.presentation import set_presentation
from vnflight.presented_table import PresentedTable
from host_spec_helpers import (
    _validate_pre_act,
    _resolve_drag,
    _resolve_numeric,
    _resolve_label,
    _decide_binding,
)


def test_ar16_handlers_pre_act_surface_and_drag_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight import handlers as hm
    from vnflight.handlers import HandlerContext, _ActCall

    src_d = {"id": "d-src", "source": "input", "display_label": "Gem", "operations": ["drag_source"]}
    dst_d = {"id": "d-dst", "source": "input", "display_label": "Slot", "operations": ["drop_target"]}
    dec = {"request_id": None, "surface": "sd", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}
    ctrls = [
        {"number": 1, "id": "d-src", "label": "Gem", "source": "input"},
        {"number": 2, "id": "d-dst", "label": "Slot", "source": "input"},
    ]
    tbl = PresentedTable.from_dict(
        {"decision": dec, "controls": ctrls, "delivered": ctrls, "interactions": [src_d, dst_d], "snapshot": {"sd": 1}}
    )
    pd = {"_controls": ctrls, "_interactions": [src_d, dst_d]}
    set_presentation(pd, snapshot={"sd": 1}, decision=dec)

    from vnflight import format as fmt_mod

    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    monkeypatch.setattr(_act_handlers, "read_table", lambda *_a, **_k: tbl)
    monkeypatch.setattr(_act_handlers, "handle_state", lambda _ctx, _p: {"_data": pd, "buttons": "1. Gem"})

    client = SimpleNamespace(
        instance_id="i1",
        _instance_reset_generation=0,
        last_rendered_epoch=("i1", 0),
        reservation_ended=False,
        observed_actionable_snapshot={"other": 9},
    )
    ctx = HandlerContext(client)
    call = _ActCall(target=None, params={"source": "Gem", "drop_target": "Slot"}, act_deadline=999.0, operation="drag")
    assert hm._read_pre_act_surface(ctx, call) is None
    assert call.pre_actionable_snapshot == {"sd": 1} and call.expected_snapshot == {"sd": 1}
    assert call.pre_state_sig is not None

    assert hm._resolve_drag_pair(ctx, call) is None
    assert call.target_str == "d-src" and call.drag_target == "d-dst"

    call_bad_drag = _ActCall(target=None, params={"source": "Missing", "drop_target": "Slot"}, act_deadline=999.0, operation="drag")
    assert hm._read_pre_act_surface(ctx, call_bad_drag) is None
    r_drag_err = hm._resolve_drag_pair(ctx, call_bad_drag)
    assert r_drag_err is not None and r_drag_err["reason"] == "drag_target_unavailable"


def test_ar16_handlers_visibility_retry_timeline_start_and_target_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight import handlers as hm
    from vnflight.handlers import HandlerContext, _ActCall

    snap_with_start = {"screen": {"buttons": [{"label": "Start"}]}}
    tbl = PresentedTable.from_dict({"snapshot": snap_with_start})
    reads = [
        {"_data": {"_lifecycle": {"context": "main_menu"}, "buttons": []}},
        {
            "pending": "1. Start",
            "_data": {
                "_lifecycle": {"context": "main_menu"},
                "pending": {"id": "req-title", "type": "choice", "choices": [{"label": "Start", "index": 1}]},
                "buttons": [{"label": "Start", "action_names": ["Start"]}],
            },
        },
    ]
    monkeypatch.setattr(_act_handlers, "read_table", lambda *_a, **_k: tbl)
    monkeypatch.setattr(_act_handlers, "handle_state", lambda _ctx, _p: reads.pop(0) if len(reads) > 1 else reads[0])
    monkeypatch.setattr(hm.time, "sleep", lambda _s: None)

    client = SimpleNamespace(
        instance_id="i1",
        _instance_reset_generation=0,
        last_rendered_epoch=("i1", 0),
        reservation_ended=False,
        observed_actionable_snapshot=snap_with_start,
        _prefetched_events=[{"type": "narration", "text": "Old"}],
    )
    ctx = HandlerContext(client)
    call = _ActCall(target="Start", params={}, act_deadline=hm.time.monotonic() + 5.0)
    assert hm._read_pre_act_surface(ctx, call) is None
    assert call.starts_timeline is True and len(call.old_timeline_held) == 1
    assert (
        call.pre_pending_id == "req-title"
        and call.pre_state_sig == hm._state_signature(call.pre_state_result)
        and call.pre_actionable_snapshot == snap_with_start
    )

    # Label target seam: expected_decision set on call, stale epoch short-circuits before client.state(), and matched_updates populate _retry_match.
    btn_itr = {"id": "b-go", "source": "button", "type": "topic", "display_label": "Proceed", "enabled": True}
    tk = decision_target_key(btn_itr)
    dec_live = {"request_id": None, "timeline_serial": 1, "interaction_owner": "hub", "epoch": 1, "instance_id": "i1", "reset_generation": 0, "surface": "s1", "target_occurrences": {tk: 1}}
    pd_lbl = {"_interactions": [btn_itr]}
    set_presentation(pd_lbl, snapshot={"s": 1}, decision=dec_live)

    call_stale = _ActCall(target="Proceed", params={}, act_deadline=999.0)
    call_stale.is_numeric, call_stale.target_str, call_stale.by = False, "Proceed", "auto"
    call_stale.pre_data, call_stale.pre_state_result = pd_lbl, {}
    call_stale.expected_epoch = ("other-inst", 0)
    call_stale.table = PresentedTable()
    r_ep = hm._resolve_act_target(ctx, call_stale)
    assert r_ep is not None and r_ep["_stale_numeric_act"] is True and call_stale.expected_decision == dec_live

    retry_box: dict[str, Any] = {}
    client.state = lambda timeout=3.0: {"decision": dec_live, "game_state": {"interactions": [btn_itr]}}
    monkeypatch.setattr(_act_handlers, "shown_fence", lambda _c: {"decision": dict(dec_live, target_occurrences={tk: 0})})
    monkeypatch.setattr(_act_handlers, "_decision_prefix_delivered", lambda *_a, **_k: False)
    call_fence = _ActCall(target="Proceed", params={"_retry_match": retry_box}, act_deadline=999.0)
    call_fence.is_numeric, call_fence.target_str, call_fence.by = False, "Proceed", "auto"
    call_fence.pre_data, call_fence.pre_state_result = pd_lbl, {}
    call_fence.expected_epoch = ("i1", 0)
    call_fence.table = PresentedTable()
    r_unread = hm._resolve_act_target(ctx, call_fence)
    assert r_unread is not None and r_unread["reason"] == "unread_story" and retry_box.get("id") == "b-go"

    # _bind_numeric_act_target seam: try_recovery invokes _recover_numeric_act_during_autoadvance only when True.
    rec_calls: list[Any] = []
    monkeypatch.setattr(
        _act_handlers,
        "_recover_numeric_act_during_autoadvance",
        lambda *_a: (rec_calls.append(1), {"ok": True, "_recovered_after_advance": True})[1],
    )
    call_num = _ActCall(target=1, params={}, act_deadline=999.0)
    call_num.is_numeric, call_num.idx, call_num.do_wait = True, 1, True
    call_num.read_request_id, call_num.pre_pending_id = "r1", None
    call_num.read_choices = ["A"]
    call_num.read_actionable_snapshot = call_num.pre_actionable_snapshot = None
    call_num.pre_data = {}
    call_num.pre_state_result = {"_data": {}}
    call_num.pre_state_sig = ("sig",)
    r_rec = hm._bind_numeric_act_target(ctx, call_num)
    assert r_rec == {"ok": True, "_recovered_after_advance": True} and len(rec_calls) == 1


# ---------------------------------------------------------------------------
# AR17: Tuple-element & flag invariants across numeric, label, and binding paths
# ---------------------------------------------------------------------------


def test_ar17_numeric_refusal_tuples_flags_and_stale_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import format as fmt_mod

    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}
    c_row = [{"number": 1, "label": "Attack", "source": "choice", "index": 1}]
    c_itr = {"source": "choice", "type": "choice", "display_label": "Attack", "index": 1}
    tbl = PresentedTable.from_dict(
        {"request_id": "r1", "decision": dec, "controls": c_row, "delivered": c_row, "interactions": [c_itr]}
    )
    pd = {"_controls": c_row, "_interactions": [c_itr], "_pending_raw": {"choices": ["Attack"]}}
    set_presentation(pd, snapshot={"s": 1}, decision=dec)

    def _num(**kw: Any) -> tuple[Any | None, dict[str, Any] | None, bool]:
        base = dict(
            target_str="1",
            by="auto",
            idx=1,
            operation="act",
            do_wait=True,
            starts_timeline=False,
            table=tbl,
            pre_data=pd,
            pre_state_result=None,
            read_request_id="r1",
            pre_pending_id="r1",
            read_choices=["Attack"],
            read_actionable_snapshot={"s": 1},
            pre_actionable_snapshot={"s": 1},
            expected_decision=dec,
            expected_snapshot={"s": 1},
            expected_interaction=None,
            expected_epoch=("i1", 0),
            current_epoch=("i1", 0),
            seen_follow_result=None,
            seen_number=None,
        )
        base.update(kw)
        return _resolve_numeric(**base)

    # Digit conflict & seen_follow dict refusal return fb=False.
    conf_tbl = PresentedTable.from_dict(
        {"decision": dec, "controls": [{"number": 2, "id": "b1", "label": "1", "source": "button"}]}
    )
    assert _num(table=conf_tbl)[2] is False
    assert _num(seen_follow_result={"ok": False, "reason": "seen_err"}) == (
        None,
        {"ok": False, "reason": "seen_err"},
        False,
    )

    # Stale decision, stale request_id (with None/empty read_choices & missing _pending_raw), stale snapshot, stale epoch.
    pd_stale = dict(pd)
    set_presentation(pd_stale, snapshot={"s": 1}, decision=dict(dec, request_id="r2"))
    _, r_sd, fb_sd = _num(pre_data=pd_stale)
    assert r_sd is not None and r_sd["_stale_numeric_act"] is True and fb_sd is False

    _, r_rq, fb_rq = _num(
        pre_data={"_controls": c_row},
        read_request_id="r1",
        pre_pending_id="r2",
        read_actionable_snapshot=None,
        read_choices=None,
    )
    assert r_rq is not None and r_rq["_stale_numeric_act"] is True and fb_rq is False
    assert r_rq["stale_details"]["rendered_choices"] == [] and r_rq["stale_details"]["current_choices"] == []
    assert _num(
        pre_data={"_controls": c_row, "_pending_raw": {"choices": ["Attack"]}},
        read_request_id="r1",
        pre_pending_id="r2",
        read_actionable_snapshot=None,
        read_choices=["Attack"],
    )[1] is None

    _, r_sn, fb_sn = _num(pre_data={"_controls": c_row}, pre_actionable_snapshot={"s": 9}, read_choices=None)
    assert r_sn is not None and r_sn["_stale_numeric_act"] is True and r_sn["stale_details"]["rendered_choices"] == [] and fb_sn is False
    _, r_ep, fb_ep = _num(current_epoch=("i2", 0))
    assert r_ep is not None and r_ep["_stale_numeric_act"] is True and fb_ep is False

    # Shown None, closed section, out of range.
    tbl_none = PresentedTable(request_id="r1", choices=None, snapshot=None, decision=dec, controls=None, interactions=None)
    _, r_none, fb_none = _num(table=tbl_none)
    assert r_none is not None and r_none["ok"] is False and fb_none is False
    tbl_cl = PresentedTable.from_dict(
        {
            "decision": dec,
            "controls": c_row,
            "closed_sections": [{"cat": "navigation", "header": "Nav", "members": [{"number": 9, "id": "n9", "label": "Map"}]}],
        }
    )
    _, r_cl, fb_cl = _num(table=tbl_cl, idx=9)
    assert r_cl is not None and fb_cl is False
    _, r_oor, fb_oor = _num(idx=5)
    assert r_oor is not None and r_oor["ok"] is False and fb_oor is False


def test_ar17_numeric_choice_button_mismatch_and_binding_tuples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import format as fmt_mod

    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}

    # Choice index disambiguation, label mismatch, unlabelled choice direct index, binding change & missing revision.
    c_rows = [
        {"number": 1, "label": "Same", "source": "choice", "index": 1},
        {"number": 2, "label": "Same", "source": "choice", "index": 2},
    ]
    c_itrs = [
        {"type": "choice", "display_label": "Same", "index": 1},
        {"type": "choice", "display_label": "Same", "index": 2},
    ]
    tbl_dup_idx = PresentedTable.from_dict(
        {"request_id": "r1", "decision": dec, "controls": c_rows, "delivered": c_rows, "interactions": c_itrs}
    )
    pd_dup_idx = {"_controls": c_rows, "_interactions": c_itrs}
    set_presentation(pd_dup_idx, snapshot={"s": 1}, decision=dec)
    p_idx, e_idx, _ = _resolve_numeric(
        target_str="2",
        by="number",
        idx=2,
        operation="act",
        do_wait=True,
        starts_timeline=False,
        table=tbl_dup_idx,
        pre_data=pd_dup_idx,
        pre_state_result=None,
        read_request_id="r1",
        pre_pending_id="r1",
        read_choices=["Same", "Same"],
        read_actionable_snapshot={"s": 1},
        pre_actionable_snapshot={"s": 1},
        expected_decision=dec,
        expected_snapshot={"s": 1},
        expected_interaction=None,
        expected_epoch=("i1", 0),
        current_epoch=("i1", 0),
        seen_follow_result=None,
        seen_number=None,
    )
    assert e_idx is None and p_idx is not None and p_idx.idx == 2 and p_idx.target_is_interaction_id is False

    # Unlabelled choice without direct_choice keeps numeric index!
    unlbl_row = [{"number": 1, "label": "[unlabelled choice]", "source": "choice"}]
    tbl_unlbl = PresentedTable.from_dict({"decision": dec, "controls": unlbl_row, "interactions": []})
    pd_unlbl = {"_controls": unlbl_row, "_interactions": []}
    set_presentation(pd_unlbl, snapshot={"s": 1}, decision=dec)
    p_un, e_un, _ = _resolve_numeric(
        target_str="1",
        by="number",
        idx=1,
        operation="act",
        do_wait=True,
        starts_timeline=False,
        table=tbl_unlbl,
        pre_data=pd_unlbl,
        pre_state_result=None,
        read_request_id="r1",
        pre_pending_id="r1",
        read_choices=[],
        read_actionable_snapshot={"s": 1},
        pre_actionable_snapshot={"s": 1},
        expected_decision=dec,
        expected_snapshot={"s": 1},
        expected_interaction=None,
        expected_epoch=("i1", 0),
        current_epoch=("i1", 0),
        seen_follow_result=None,
        seen_number=None,
    )
    assert e_un is None and p_un is not None and p_un.is_numeric is True and p_un.target_is_interaction_id is False


def test_ar17_numeric_button_id_and_binding_revision_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import format as fmt_mod

    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}

    # Button id change at same number -> stale_numbered_surface; binding fingerprint change & missing binding evidence -> fb=False.
    b1 = {"id": "b1", "source": "button", "type": "shop", "display_label": "Buy", "binding_revision": 1}
    b1_v2 = dict(b1, binding_revision=2)
    b_ctrl = [{"number": 1, "id": "b1", "label": "Buy", "source": "button"}]
    tbl_b = PresentedTable.from_dict({"decision": dec, "controls": b_ctrl, "interactions": [b1]})
    pd_b_idchg = {"_controls": [{"number": 1, "id": "b2", "label": "Buy", "source": "button"}], "_interactions": [b1]}
    set_presentation(pd_b_idchg, snapshot={"s": 1}, decision=dec)
    assert _resolve_numeric(
        target_str="1", by="number", idx=1, operation="act", do_wait=True, starts_timeline=False, table=tbl_b,
        pre_data=pd_b_idchg, pre_state_result=None, read_request_id=None, pre_pending_id=None, read_choices=None,
        read_actionable_snapshot={"s": 1}, pre_actionable_snapshot={"s": 1}, expected_decision=dec,
        expected_snapshot={"s": 1}, expected_interaction=None, expected_epoch=("i1", 0), current_epoch=("i1", 0),
        seen_follow_result=None, seen_number=None,
    )[1]["reason"] == "stale_numbered_surface"

    pd_b_v2 = {"_controls": b_ctrl, "_interactions": [b1_v2]}
    set_presentation(pd_b_v2, snapshot={"s": 1}, decision=dec)
    _, r_bfp, fb_bfp = _resolve_numeric(
        target_str="1", by="number", idx=1, operation="act", do_wait=True, starts_timeline=False, table=tbl_b,
        pre_data=pd_b_v2, pre_state_result=None, read_request_id=None, pre_pending_id=None, read_choices=None,
        read_actionable_snapshot={"s": 1}, pre_actionable_snapshot={"s": 1}, expected_decision=dec,
        expected_snapshot={"s": 1}, expected_interaction=None, expected_epoch=("i1", 0), current_epoch=("i1", 0),
        seen_follow_result=None, seen_number=None,
    )
    assert r_bfp is not None and r_bfp["_stale_numeric_act"] is True and fb_bfp is False

    tbl_b_unrec = PresentedTable.from_dict({"decision": dec, "controls": b_ctrl, "interactions": []})
    _, r_unrec, fb_unrec = _resolve_numeric(
        target_str="1", by="number", idx=1, operation="act", do_wait=True, starts_timeline=False, table=tbl_b_unrec,
        pre_data=pd_b_v2, pre_state_result=None, read_request_id=None, pre_pending_id=None, read_choices=None,
        read_actionable_snapshot={"s": 1}, pre_actionable_snapshot={"s": 1}, expected_decision=dec,
        expected_snapshot={"s": 1}, expected_interaction=None, expected_epoch=("i1", 0), current_epoch=("i1", 0),
        seen_follow_result=None, seen_number=None,
    )
    assert r_unrec is not None and fb_unrec is False


def test_ar17_binding_and_label_edge_invariants() -> None:
    # decide_numeric_act_binding: verify try_recovery is False and flags/details are exact across all refusal branches!
    def _b(**kw: Any) -> tuple[dict[str, Any] | None, bool]:
        st_d = {"_data": {"pending": {"type": "choice", "choices": [{"label": "A", "index": 1}]}}}
        base = dict(
            is_numeric=True, idx=1, operation="act", do_wait=True, read_request_id="r1", pre_pending_id="r1",
            read_choices=None, read_actionable_snapshot={"s": 1}, pre_actionable_snapshot={"s": 1},
            pre_data=st_d["_data"], pre_state_result=st_d,
        )
        base.update(kw)
        return _decide_binding(**base)

    # http_status=0 falls through instead of returning HTTP error!
    r_h0, tr_h0 = _b(pre_state_result={"_state_unavailable": True, "http_status": 0, "error": "x", "_data": {}}, pre_data={})
    assert r_h0 is not None and r_h0["reason"] == "nothing_numbered" and tr_h0 is True
    r_h503, tr_h503 = _b(pre_state_result={"_state_unavailable": True, "http_status": 503, "error": "x", "_data": {}}, pre_data={})
    assert r_h503 is not None and tr_h503 is False
    assert _b(pre_state_result={"_data": {"unread_story": True}}, pre_data={"unread_story": True})[1] is False
    assert _b(pre_state_result={"_data": {"_state_unavailable": True}}, pre_data={"_state_unavailable": True})[1] is False
    r_hm, tr_hm = _b(pre_state_result={"_data": {"_hidden_menu": {}}}, pre_data={"_hidden_menu": {}})
    assert r_hm is not None and r_hm["_modal_overlay_hides_target"] is True and "the panel" in r_hm["error"] and tr_hm is False
    assert _b(idx=9)[1] is False
    st_btn = {"_data": {"pending": {"type": "choice", "choices": [{"label": "A", "index": 1}]}, "buttons": [{"label": "B", "screen": "s", "_category": "shop"}]}}
    r_ub, tr_ub = _b(idx=2, pre_state_result=st_btn, pre_data=st_btn["_data"])
    assert r_ub is not None and r_ub["_unmapped_numbered_button"] is True and tr_ub is False
    r_st, tr_st = _b(pre_pending_id="r2", pre_actionable_snapshot={"s": 2}, read_choices=None)
    assert r_st is not None and r_st["_stale_numeric_act"] is True and r_st["stale_details"]["rendered_choices"] == [] and tr_st is False

    # resolve_label_act_target: exact match on closed section succeeds; _request_only keeps expected_interaction=None; by="label" when target_str == id!
    nav = {"id": "World Map", "source": "button", "type": "nav", "category": "navigation", "display_label": "World Map", "enabled": True}
    dec = {"request_id": None, "timeline_serial": 1, "interaction_owner": "hub", "epoch": 1, "instance_id": "i1", "reset_generation": 0, "surface": "s1", "target_occurrences": {}}
    tbl_cl = PresentedTable.from_dict(
        {
            "decision": dec,
            "interactions": [nav],
            "closed_sections": [{"cat": "navigation", "header": "Nav", "members": [{"number": 9, "id": "World Map", "label": "World Map"}]}],
        }
    )
    p_ex, e_ex, _ = _resolve_label(
        raw_target="World Map", target_str="World Map", by="label", operation="act", do_wait=True, starts_timeline=False,
        table=tbl_cl, pre_data={"_interactions": [nav]}, pre_state_result={}, expected_snapshot=None,
        expected_interaction=None, expected_epoch=("i1", 0), current_epoch=("i1", 0),
        live_state={"decision": dec, "game_state": {"interactions": [nav]}}, shown_fence_record=None,
        last_shown_decision=dec, decision_prefix_delivered=True,
    )
    assert e_ex is None and p_ex is not None and p_ex.target_is_interaction_id is True

    _, r_ep_lbl, mu_ep = _resolve_label(
        raw_target="World Map", target_str="World Map", by="auto", operation="act", do_wait=True, starts_timeline=False,
        table=PresentedTable(), pre_data={}, pre_state_result={}, expected_snapshot=None, expected_interaction=None,
        expected_epoch=("i1", 0), current_epoch=("i2", 0), live_state={}, shown_fence_record=None,
        last_shown_decision=None, decision_prefix_delivered=True,
    )
    assert r_ep_lbl is not None and r_ep_lbl["_stale_numeric_act"] is True and mu_ep is None

    req_with_id = {"id": "c-req", "display_label": "Pick Me", "type": "choice", "_request_only": True, "enabled": True}
    p_ro, e_ro, _ = _resolve_label(
        raw_target="Pick Me", target_str="Pick Me", by="label", operation="act", do_wait=True, starts_timeline=False,
        table=PresentedTable(), pre_data={}, pre_state_result={}, expected_snapshot=None, expected_interaction=None,
        expected_epoch=("i1", 0), current_epoch=("i1", 0),
        live_state={"decision": dec, "game_state": {"interactions": [req_with_id]}}, shown_fence_record=None,
        last_shown_decision=dec, decision_prefix_delivered=True,
    )
    assert e_ro is None and p_ro is not None and p_ro.expected_interaction is None

    # Unresolved target with modal screen in live_state -> panel_refusal, and missing target -> _target_not_visible_at_act=True.
    _, r_pan, _ = _resolve_label(
        raw_target="Ghost", target_str="Ghost", by="auto", operation="act", do_wait=True, starts_timeline=False,
        table=PresentedTable(), pre_data={}, pre_state_result={}, expected_snapshot=None, expected_interaction=None,
        expected_epoch=("i1", 0), current_epoch=("i1", 0),
        live_state={"decision": dec, "screen": {"overlay_active": True, "modal_screens": ["preferences"]}, "game_state": {"interactions": [nav]}},
        shown_fence_record=None, last_shown_decision=dec, decision_prefix_delivered=True,
    )
    assert r_pan is not None and r_pan["_target_not_visible_at_act"] is True


# ---------------------------------------------------------------------------
# AR18: Boundary & boolean-short-circuit precision tests
# ---------------------------------------------------------------------------


def test_ar18_candidate_add_choice_existing_aliased_item_suppr() -> None:
    # 1. _add_choice_candidate: existing aliased item must not suppress a distinct plain label!
    items: list[Any] = []
    seen: dict[tuple[str, str, str], int] = {}
    ar._add_choice_candidate(items, seen, {"label": "Alpha", "id": "c-a"})
    ar._add_choice_candidate(items, seen, "Beta")
    assert len(items) == 2


def test_ar18_pending_choice_items_fallback_and_modal_overlay_hidden_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight import format as fmt_mod

    # 2. _pending_choice_items rendered_pending fallback with non-dict, caption, and live choice.
    monkeypatch.setattr(
        ar,
        "build_state_data",
        lambda _s: {"pending": {"choices": ["", {"label": "Cap", "is_caption": True}, {"label": "FromBuild"}]}},
    )
    got_p = ar._pending_choice_items({})
    assert [x["label"] for x in got_p] == ["FromBuild"]
    monkeypatch.undo()

    # 3. _modal_overlay_hidden_label_refusal: empty target with non-empty buttons -> None; empty panel string -> "the panel"; suspended game menu -> hides flag.
    ov_btn = {"_data": {"buttons": [{"label": "Close"}], "_modal_overlay_screens": ["prefs"]}}
    assert ar._modal_overlay_hidden_label_refusal("", ov_btn, unresolved=True) is None
    ov_gm = {
        "_data": {
            "_hidden_menu": {"panel": "", "labels": ["Stay"]},
            "_lifecycle": {"suspended_game_menu_pending": True},
        }
    }
    r_gm = ar._modal_overlay_hidden_label_refusal("Stay", ov_gm)
    assert r_gm is not None and r_gm["_modal_overlay_hides_target"] is True and "the panel" in r_gm["error"]

    # 4. _ambiguous_act_candidate_desc, _disabled_options_state non-dict row, _choice_label_for_rendered_index disabled-only, _nothing_numbered_refusal game_menu, _control_operation_refusal None labels, _digit_target_refusal 2 conflicts.
    assert ar._ambiguous_act_candidate_desc(
        {"display_label": "Map", "type": "nav"},
        [{"number": 1, "label": "Map", "source": "choice"}],
    ) == '"Map"'
    dis_r = {
        "pending": "m",
        "_data": {
            "pending": {"type": "choice", "choices": [{"label": "L", "disabled": True}]},
            "buttons": [{"label": "NoId", "screen": "s", "_category": "shop"}, {"id": "b1", "label": "Shop", "screen": "s", "_category": "shop"}],
        },
    }
    assert ar._disabled_options_state(dis_r) is not None
    assert ar._choice_label_for_rendered_index(
        {"_data": {"pending": {"type": "choice", "choices": [{"label": "D", "disabled": True, "index": 1}]}}}, 1
    ) is None
    assert ar._nothing_numbered_refusal(1, {"_lifecycle": {"context": "game_menu"}, "buttons": [{"label": "Back"}]})["_nothing_numbered_at_act"] is True
    assert ar._control_operation_refusal({"display_label": None, "label": None, "disabled": True}, "act") is not None
    c_two_at_1 = [
        {"number": 1, "id": "b1", "label": "1", "source": "button"},
        {"number": 2, "id": "b2", "label": "1", "source": "button"},
    ]
    assert ar._digit_target_refusal("1", c_two_at_1, "act")["reason"] == "ambiguous_digit_target"

    # 5. _seen_numbered_follow: choice moved number across surface-only update, non-dict & idless button in interactions, pre_state_result=None.
    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    c_go = {"source": "choice", "type": "choice", "display_label": "Go", "index": 1}
    c_stay = {"source": "choice", "type": "choice", "display_label": "Stay", "index": 2}
    dec1 = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}
    tbl_s = PresentedTable.from_dict(
        {
            "request_id": "r1",
            "decision": dec1,
            "controls": [{"number": 1, "label": "Go", "source": "choice"}],
            "interactions": ["bad", {"source": "button", "display_label": "Go"}, c_go, c_stay],
        }
    )
    pd_s = {
        "_controls": [{"number": 1, "label": "Stay", "source": "choice"}, {"number": 2, "label": "Go", "source": "choice"}],
        "_interactions": ["bad", c_stay, c_go],
    }
    set_presentation(pd_s, snapshot={"s": 2}, decision=dict(dec1, surface="s2"))
    call_s = SimpleNamespace(idx=1, table=tbl_s, expected_decision=dec1, pre_data=pd_s, pre_state_result=None, seen_number=None)
    assert ar._seen_numbered_follow(call_s) is True and call_s.seen_number == 2


def test_ar18_partial_drag_numeric_and_label_short_circuit_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import format as fmt_mod

    # 1. _shown_partial_target & _available_navigation_hint & MCP validate_pre_act_state_read.
    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}
    sb = {"id": "_focus_list:sb1", "source": "button", "type": "choice", "category": "choices", "display_label": "Accept", "screen": "story_hub"}
    tbl_extra = PresentedTable.from_dict(
        {
            "decision": dec,
            "controls": [
                {"number": 1, "label": "Accept", "source": "choice"},
                {"number": 2, "id": "other", "label": "Reject", "source": "choice"},
                {"number": 3, "id": "other2", "label": "Accept", "source": "choice"},
            ],
            "delivered": [decision_target_key(sb)],
            "interactions": [sb],
        }
    )
    assert ar._shown_partial_target(tbl_extra, sb) is True
    assert ar._shown_partial_target(
        PresentedTable.from_dict({"controls": [{"number": 1, "label": "Other", "source": "button"}]}),
        {"type": "nav", "display_label": "Map"},
    ) is False
    assert ar._available_navigation_hint(
        [{"id": "s1", "display_label": "Buy"}, {}],
        [{}, {"id": "s1", "display_label": "Buy", "type": "shop", "category": "shop", "enabled": True}],
    ) == ""

    prev_if = fmt_mod._TEXT_INTERFACE[0]
    fmt_mod.set_text_interface("mcp")
    try:
        r_mcp_in = _validate_pre_act(
            is_numeric=True, operation="act", presented=PresentedTable(),
            pre_state_result={"_data": {"pending": {"type": "input"}}},
            last_rendered_epoch=None, current_epoch=("i1", 0),
        )
        assert r_mcp_in is not None and "your text" in r_mcp_in["error"]
    finally:
        fmt_mod.set_text_interface(prev_if)

    # 2. Drag rendered-label match & numeric choice label mismatch / idless button match.
    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    src_raw = {"id": "ds", "source": "input", "display_label": "A\nB", "operations": ["drag_source"]}
    dst_raw = {"id": "dd", "source": "input", "display_label": "Slot", "operations": ["drop_target"]}
    ctrls_dr = [
        {"number": 1, "id": "ds", "label": "A\nB", "source": "input"},
        {"number": 2, "id": "dd", "label": "Slot", "source": "input"},
    ]
    tbl_dr = PresentedTable.from_dict({"decision": dec, "controls": ctrls_dr, "interactions": [src_raw, dst_raw]})
    pd_dr = {"_controls": ctrls_dr, "_interactions": [src_raw, dst_raw]}
    set_presentation(pd_dr, snapshot={"sd": 1}, decision=dec)
    for by_mode in ("label", "auto"):
        p_dr, e_dr = _resolve_drag(
            params={"source": "A B", "drop_target": "Slot", "by": by_mode},
            table=tbl_dr, pre_data=pd_dr, pre_state_result=None,
            read_actionable_snapshot={"sd": 1}, pre_actionable_snapshot={"sd": 1},
            expected_decision=dec, expected_epoch=("i1", 0), current_epoch=("i1", 0),
            expected_snapshot={"sd": 1}, do_wait=True,
        )
        assert e_dr is None and p_dr is not None

    # Choice matched by id with mismatched pending_interaction_label -> numbered_identity_mismatch (_stale_numeric_act=True, fb=False).
    c_id_row = [{"number": 1, "id": "c1", "label": "OldLbl", "source": "choice"}]
    c_id_itr = {"id": "c1", "source": "choice", "type": "choice", "display_label": "NewLbl"}
    tbl_cm = PresentedTable.from_dict({"decision": dec, "controls": c_id_row, "interactions": [c_id_itr]})
    pd_cm = {"_controls": c_id_row, "_interactions": [c_id_itr, {"source": "button", "type": "button", "display_label": "Btn"}]}
    set_presentation(pd_cm, snapshot={"s": 1}, decision=dec)
    _, r_cmm, fb_cmm = _resolve_numeric(
        target_str="1", by="number", idx=1, operation="act", do_wait=True, starts_timeline=False,
        table=tbl_cm, pre_data=pd_cm, pre_state_result=None, read_request_id="r1", pre_pending_id="r1",
        read_choices=None, read_actionable_snapshot={"s": 1}, pre_actionable_snapshot={"s": 1},
        expected_decision=dec, expected_snapshot={"s": 1}, expected_interaction=None,
        expected_epoch=("i1", 0), current_epoch=("i1", 0), seen_follow_result=None, seen_number=None,
    )
    assert r_cmm is not None and r_cmm["reason"] == "numbered_identity_mismatch" and r_cmm["_stale_numeric_act"] is True and fb_cmm is False


def test_ar18_label_short_circuit_precision() -> None:
    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}

    # 3. Label resolution: stem match on selectable button, delivers=False refusal, picker suppressing panel note, idless label success.
    sel_btn = {"id": "b-talk", "source": "button", "type": "topic", "display_label": "Talk to Guard", "enabled": True}
    tbl_undeliv = PresentedTable.from_dict({"decision": dec, "controls": [], "delivered": [], "interactions": [sel_btn]})
    _, r_undeliv, _ = _resolve_label(
        raw_target="Guard", target_str="Guard", by="auto", operation="act", do_wait=True, starts_timeline=False,
        table=tbl_undeliv, pre_data={"_interactions": [sel_btn]}, pre_state_result={},
        expected_snapshot=None, expected_interaction=None, expected_epoch=("i1", 0), current_epoch=("i1", 0),
        live_state={"decision": dec, "game_state": {"interactions": [sel_btn]}}, shown_fence_record=None,
        last_shown_decision=dec, decision_prefix_delivered=True,
    )
    assert r_undeliv is not None and r_undeliv["reason"] == "stale_presented_surface"

    _, r_picker, _ = _resolve_label(
        raw_target="Missing", target_str="Missing", by="auto", operation="act", do_wait=True, starts_timeline=False,
        table=PresentedTable(), pre_data={"_live_prompt_screens": ["menu"]},
        pre_state_result={"_data": {"_overlay_active": True, "_overlay_panel": "Prefs"}},
        expected_snapshot=None, expected_interaction=None, expected_epoch=("i1", 0), current_epoch=("i1", 0),
        live_state={"decision": dec, "game_state": {"interactions": [sel_btn]}}, shown_fence_record=None,
        last_shown_decision=dec, decision_prefix_delivered=True,
    )
    assert r_picker is not None and "The Prefs panel is open." not in r_picker["error"]

    idless_ok = {"source": "choice", "type": "choice", "display_label": "Campfire", "enabled": True}
    p_idl, e_idl, _ = _resolve_label(
        raw_target="Campfire", target_str="Campfire", by="label", operation="act", do_wait=True, starts_timeline=False,
        table=PresentedTable(), pre_data={}, pre_state_result={}, expected_snapshot=None, expected_interaction=None,
        expected_epoch=("i1", 0), current_epoch=("i1", 0),
        live_state={"decision": dec, "game_state": {"interactions": [idless_ok, sel_btn]}}, shown_fence_record=None,
        last_shown_decision=dec, decision_prefix_delivered=True,
    )
    assert e_idl is None and p_idl is not None and p_idl.target_str == "Campfire" and p_idl.target_is_interaction_id is False
    assert p_idl.retry_match_updates.get("display_label") == "Campfire"


def test_ar19_panel_names_choice_counts_and_partial_fingerprint_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import format as fmt_mod

    # 1. Non-empty hidden.panel preserved in both _modal_overlay_hidden_label_refusal and decide_numeric_act_binding.
    ov_named = {"_data": {"_hidden_menu": {"panel": "Journal", "labels": ["Stay"]}}}
    assert "Journal" in ar._modal_overlay_hidden_label_refusal("Stay", ov_named)["error"]
    r_bind_pan, _ = _decide_binding(
        is_numeric=True, idx=1, operation="act", do_wait=True, read_request_id="r1", pre_pending_id="r1",
        read_choices=None, read_actionable_snapshot=None, pre_actionable_snapshot=None,
        pre_data=ov_named["_data"], pre_state_result=ov_named,
    )
    assert r_bind_pan is not None and "Journal" in r_bind_pan["error"]

    # 2. Both display_label and label present on disabled control; 3-choice _seen_numbered_follow; _shown_partial_target button-typed choice.
    assert "ShownName" in ar._control_operation_refusal(
        {"display_label": "ShownName", "label": "RawName", "disabled": True}, "act"
    )["error"]

    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    c1 = {"source": "choice", "type": "choice", "display_label": "Go", "index": 1}
    c2 = {"source": "choice", "type": "choice", "display_label": "Stay", "index": 2}
    c3 = {"source": "choice", "type": "choice", "display_label": "Run", "index": 3}
    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}
    tbl3 = PresentedTable.from_dict(
        {"request_id": "r1", "decision": dec, "controls": [{"number": 1, "label": "Go", "source": "choice"}], "interactions": [c1, c2, c3]}
    )
    pd3 = {"_controls": [{"number": 2, "label": "Go", "source": "choice"}, {"number": 1, "label": "Stay", "source": "choice"}], "_interactions": [c1, c2, c3]}
    set_presentation(pd3, snapshot={"s": 2}, decision=dict(dec, surface="s2"))
    assert ar._seen_numbered_follow(
        SimpleNamespace(idx=1, table=tbl3, expected_decision=dec, pre_data=pd3, pre_state_result=None, seen_number=None)
    ) is True

    btn_choice = {"source": "button", "type": "choice", "display_label": "Pick"}
    assert ar._shown_partial_target(
        PresentedTable.from_dict({"controls": [{"number": 1, "label": "Pick", "source": "button"}]}),
        btn_choice,
    ) is True


def test_ar19_numeric_annotation_and_partial_fingerprint_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import format as fmt_mod

    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}

    # 3. Numeric idless button with annotation, unmapped button ok=False, and unmatched row operation refusal.
    b_row = [{"number": 1, "label": "Camp", "source": "button"}]
    b_itr = {"source": "button", "display_label": "Camp", "annotation": "safe"}
    tbl_bi = PresentedTable.from_dict({"decision": dec, "controls": b_row, "interactions": [b_itr]})
    pd_bi = {"_controls": b_row, "_interactions": [b_itr]}
    set_presentation(pd_bi, snapshot={"s": 1}, decision=dec)
    p_bi, e_bi, _ = _resolve_numeric(
        target_str="1", by="number", idx=1, operation="act", do_wait=True, starts_timeline=False,
        table=tbl_bi, pre_data=pd_bi, pre_state_result=None, read_request_id="r1", pre_pending_id="r1",
        read_choices=None, read_actionable_snapshot={"s": 1}, pre_actionable_snapshot={"s": 1},
        expected_decision=dec, expected_snapshot={"s": 1}, expected_interaction=None,
        expected_epoch=("i1", 0), current_epoch=("i1", 0), seen_follow_result=None, seen_number=None,
    )
    assert e_bi is None and p_bi is not None and p_bi.target_str == "Camp"

    pd_unmap = {"_controls": b_row, "_interactions": [{"id": "x", "source": "button", "display_label": "Other"}]}
    set_presentation(pd_unmap, snapshot={"s": 1}, decision=dec)
    _, r_unm, _ = _resolve_numeric(
        target_str="1", by="number", idx=1, operation="act", do_wait=True, starts_timeline=False,
        table=tbl_bi, pre_data=pd_unmap, pre_state_result=None, read_request_id="r1", pre_pending_id="r1",
        read_choices=None, read_actionable_snapshot={"s": 1}, pre_actionable_snapshot={"s": 1},
        expected_decision=dec, expected_snapshot={"s": 1}, expected_interaction=None,
        expected_epoch=("i1", 0), current_epoch=("i1", 0), seen_follow_result=None, seen_number=None,
    )
    assert r_unm is not None and r_unm["ok"] is False
    _, r_op_row, _ = _resolve_numeric(
        target_str="1", by="number", idx=1, operation="adjust", do_wait=True, starts_timeline=False,
        table=tbl_bi, pre_data=pd_unmap, pre_state_result=None, read_request_id="r1", pre_pending_id="r1",
        read_choices=None, read_actionable_snapshot={"s": 1}, pre_actionable_snapshot={"s": 1},
        expected_decision=dec, expected_snapshot={"s": 1}, expected_interaction=None,
        expected_epoch=("i1", 0), current_epoch=("i1", 0), seen_follow_result=None, seen_number=None,
    )
    assert r_op_row is not None and r_op_row["reason"] == "unsupported_operation"

    # 4. Missing label with available navigation hint replaces default state guidance; partial match checks previous fingerprint.
    nav_itr = {"id": "n1", "source": "button", "type": "nav", "category": "navigation", "display_label": "World Map", "enabled": True, "binding_revision": 1}
    tk_n = decision_target_key(nav_itr)
    dec_n1 = {"request_id": "r1", "timeline_serial": 1, "interaction_owner": "hub", "epoch": 1, "instance_id": "i1", "reset_generation": 0, "surface": "s1", "target_occurrences": {tk_n: 1}}
    tbl_nav = PresentedTable.from_dict(
        {"decision": dec_n1, "controls": [{"number": 1, "id": "n1", "label": "World Map", "source": "button"}], "interactions": [nav_itr]}
    )
    _, r_miss_nav, _ = _resolve_label(
        raw_target="Missing", target_str="Missing", by="auto", operation="act", do_wait=True, starts_timeline=False,
        table=tbl_nav, pre_data={"_interactions": [nav_itr]}, pre_state_result={},
        expected_snapshot=None, expected_interaction=None, expected_epoch=("i1", 0), current_epoch=("i1", 0),
        live_state={"decision": dec_n1, "game_state": {"interactions": [nav_itr]}}, shown_fence_record=None,
        last_shown_decision=dec_n1, decision_prefix_delivered=True,
    )
    assert r_miss_nav is not None and "Available navigation includes World Map." in r_miss_nav["error"]

    nav_v2 = dict(nav_itr, binding_revision=2)
    dec_n2 = dict(dec_n1, request_id="r2")
    _, r_fp_chg, _ = _resolve_label(
        raw_target="World", target_str="World", by="auto", operation="act", do_wait=True, starts_timeline=False,
        table=tbl_nav, pre_data={"_interactions": [nav_v2]}, pre_state_result={},
        expected_snapshot=None, expected_interaction=None, expected_epoch=("i1", 0), current_epoch=("i1", 0),
        live_state={"decision": dec_n2, "game_state": {"interactions": [nav_v2]}}, shown_fence_record=None,
        last_shown_decision=dec_n1, decision_prefix_delivered=True,
    )
    assert r_fp_chg is not None and r_fp_chg["reason"] == "stale_presented_surface"


def test_ar18_numeric_resolution_functions_have_no_raw_display_index_fallback() -> None:
    import inspect
    from vnflight import handlers as hm

    source = "".join(
        inspect.getsource(fn)
        for fn in (
            hm._resolve_act_target,
            hm._bind_numeric_act_target,
            ar.resolve_numeric_act_target,
            ar.decide_numeric_act_binding,
        )
    )
    assert "_match_interaction(" not in source
    assert "button_for_display_index(" not in source
    assert "_button_label_for_rendered_index(" not in source

def test_ar_duplicate_choices_withheld_cli_binding_refused_state_reads_and_ambiguous_labels(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from argparse import Namespace
    import copy
    from host_spec_helpers import MockClient, _kit_surface_state
    from host_spec_helpers import numbered_menu_state as menu_state, read_numbered_menu as read_menu
    from vnflight import cli, handlers

    for w_ids in (False, True):
        for num in (1, 2):
            raw_d = menu_state()
            raw_d["pending_request"]["choices"] = raw_d["game_state"]["choices"] = ["Wait.", "Wait."]
            for row in raw_d["game_state"]["interactions"][:2]:
                row["display_label"] = "Wait."
                if not w_ids:
                    row.pop("id", None)
            ctx_d, shown_d = read_menu(raw_d, False, "state")
            assert "1: Wait." in shown_d["pending"] and "2: Wait." in shown_d["pending"]
            res_d = handlers.handle_act(ctx_d, {"target": str(num), "wait": False})
            assert res_d.get("ok") and [c for c in ctx_d.client.action_calls if c[0] == "act"] == [("act", num)]

    for as_json in (False, True):
        ctx_w, shown_w = read_menu(menu_state(), False, "state")
        sess_w = ctx_w.client
        sess_w._prefetched_events = [{"type": "narration", "text": "Earlier story"}]
        res_w = dict(shown_w, ok=True, text="You step through.")
        saved_w: list[Any] = []
        with monkeypatch.context() as mp:
            mp.setattr(cli, "_make_session", lambda *_a, _s=sess_w: _s)
            mp.setattr(cli, "handle_tool", lambda *_a, _r=res_w: _r)
            mp.setattr(cli, "_save_session", lambda *_a, _s=sess_w, _sv=saved_w: _sv.append(copy.deepcopy(_s.presented_decision)))
            assert cli.cmd_act(Namespace(target="Enter", wait=True, timeout=1, json=as_json, quiet=False), None) == 0
        out_w = capsys.readouterr().out
        assert "You step through." in out_w and "Earlier story is queued" in out_w and "Go left" not in out_w and not saved_w[0]
        sess_w._prefetched_events = []
        den_w = handlers.handle_act(ctx_w, {"target": "1", "wait": False})
        assert not den_w.get("ok") and not [c for c in sess_w.action_calls if c[0] == "act"]

    for st_code, err_txt, rsn in (
        (403, None, "access_denied"),
        (409, None, "reservation_pending"),
        (503, "Game state could not be read.", "state_read_failed"),
    ):
        cl_r = MockClient()
        cl_r._state = {}
        orig_st = cl_r.state

        def _st_fn(*a: Any, _cl: Any = cl_r, _o: Any = orig_st, _sc: int = st_code, _et: Any = err_txt, _rs: str = rsn, **kw: Any) -> Any:
            rw = _o(*a, **kw)
            _cl.last_http_status = _sc
            _cl.last_http_error = "reservation_not_claimed" if _sc == 409 else None
            _cl.state_error = None if _et is None else {"ok": False, "http_status": _sc, "error": _et, "reason": _rs}
            return rw

        cl_r.state = _st_fn
        res_r = handlers.handle_act(handlers.HandlerContext(client=cl_r), {"target": "1", "wait": False})
        assert res_r["reason"] == rsn and res_r["execution_applied"] is False
        assert "narration" not in res_r["error"] and "Launch a game" not in res_r["error"] and not any(c[0] == "act" for c in cl_r.calls)

    st_kit = _kit_surface_state()
    st_kit["game_state"]["interactions"].append({"id": "menu:KIT", "source": "button", "type": "nav", "index": 5, "display_label": "KIT", "disabled": False, "screen": "menu"})
    st_kit["game_state"]["screen_buttons"].append({"label": "KIT", "screen": "menu", "index": 5, "category": "navigation"})
    st_kit["screen"]["buttons"].append({"label": "KIT", "screen": "menu", "category": "navigation"})
    cl_k = MockClient()
    cl_k._state = st_kit
    ctx_k = handlers.HandlerContext(client=cl_k)
    handlers.handle_state(ctx_k, {"brief": False})
    ref_k = handlers.handle_act(ctx_k, {"target": "KIT", "wait": False})
    assert '4: "KIT"' in ref_k["error"] and '"KIT" (id menu:KIT)' in ref_k["error"] and not any(n == "act" for n, _ in cl_k.action_calls)
    cl_k._act_result = {"ok": True, "success": True, "resolved_as": "button"}
    handlers.handle_act(ctx_k, {"target": "menu:KIT", "wait": False})
    assert ("act", "menu:KIT") in cl_k.action_calls

    dig_r = handlers._digit_target_refusal("1984", [{"number": 2, "id": "book", "label": "1984"}])
    assert dig_r["reason"] == "ambiguous_digit_target" and "both a control number" not in dig_r["error"] and "book" in dig_r["error"]


def test_ar_covered_overlay_numeric_binding_digit_conflict_order_and_lower_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import handlers
    from vnflight.format import format_state_text, presented_controls
    from vnflight.presentation import set_presentation
    from vnflight.presented_table import PresentedTable

    raw_cov = {
        "_overlay_active": True,
        "_hidden_menu": {"panel": "Confirm overlay"},
        "pending": {"id": "req-1", "type": "choice", "choices": [{"label": "Ask", "index": 1}, {"label": "Leave", "index": 2}]},
        "buttons": [],
    }
    ren_cov = format_state_text(raw_cov, verbose=False, fmt="text")
    ren_cov["_data"] = raw_cov
    assert presented_controls(raw_cov, ren_cov) == []
    for bad_idx in (1, 3):
        ref_cov, tr_cov = _decide_binding(
            is_numeric=True, idx=bad_idx, operation="act", do_wait=True,
            read_request_id=None, pre_pending_id=None, read_choices=None,
            read_actionable_snapshot=None, pre_actionable_snapshot=None,
            pre_data=raw_cov, pre_state_result=ren_cov,
        )
        assert ref_cov is not None and ref_cov["reason"] == "target_hidden_by_panel" and tr_cov is False

    open_data = {"pending": {"id": "req-2", "type": "choice", "choices": [{"label": "Ask", "index": 1}, {"label": "Leave", "index": 2}]}, "buttons": []}
    for low_idx in (0, -1):
        ref_low, _ = _decide_binding(
            is_numeric=True, idx=low_idx, operation="act", do_wait=True,
            read_request_id="req-2", pre_pending_id="req-2", read_choices=["Ask", "Leave"],
            read_actionable_snapshot=None, pre_actionable_snapshot=None,
            pre_data=open_data, pre_state_result={"_data": open_data},
        )
        assert ref_low is not None and ref_low["reason"] == "index_out_of_range"

    ren_open = format_state_text(open_data, verbose=False, fmt="text")
    ren_open["_data"] = open_data
    tbl_open = PresentedTable.from_dict({"request_id": "req-2", "controls": [{"number": 1, "label": "Ask", "source": "choice"}]})
    _, ref_oor, _ = _resolve_numeric(
        target_str="9", by="index", idx=9, operation="act", do_wait=True, starts_timeline=False,
        table=tbl_open, pre_data=open_data, pre_state_result=ren_open, read_request_id="req-2",
        pre_pending_id="req-2", read_choices=["Ask"], read_actionable_snapshot=None,
        pre_actionable_snapshot=None, expected_decision=None, expected_snapshot=None,
        expected_interaction=None, expected_epoch=None, current_epoch=(None, None),
        seen_follow_result=None, seen_number=None,
    )
    assert ref_oor is not None and ref_oor["reason"] == "index_out_of_range"

    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}
    pre_d: dict[str, Any] = {}
    set_presentation(pre_d, snapshot={"s": 1}, decision=dec)
    tbl_conf = PresentedTable.from_dict(
        {
            "request_id": "r1",
            "decision": dec,
            "controls": [{"number": 1, "label": "Ask", "source": "choice"}],
            "interactions": [{"id": "btn:1", "source": "button", "type": "nav", "display_label": "1", "screen": "hud"}],
        }
    )
    call_conf = SimpleNamespace(
        params={}, is_numeric=True, by="auto", target_str="1", idx=1, operation="act",
        do_wait=False, starts_timeline=False, table=tbl_conf, pre_data=pre_d,
        pre_state_result={"controls": [{"number": 1, "section": "buttons"}, {"number": 1, "section": "buttons"}], "buttons": True},
        read_request_id="r1", pre_pending_id="r1", read_choices=None,
        read_actionable_snapshot=None, pre_actionable_snapshot=None,
        expected_decision=dec, expected_snapshot=None, expected_interaction=None,
        expected_epoch=None, seen_number=None,
    )
    monkeypatch.setattr(_act_handlers, "_act_sameness", lambda: "seen")
    ref_dig = handlers._resolve_act_target(SimpleNamespace(client=SimpleNamespace(instance_id="i1", _instance_reset_generation=0)), call_conf)
    assert ref_dig is not None and ref_dig["reason"] == "ambiguous_digit_target"


def test_ar_label_refusal_decision_binding_identity_only_guidance_and_inplace_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import handlers
    from vnflight.bridge import GameState

    ctx_miss = SimpleNamespace(
        client=SimpleNamespace(
            state=lambda **_kw: {"decision": {"timeline_serial": 4}, "game_state": {"interactions": []}},
        )
    )
    call_miss = handlers._ActCall(params={"_result_deadline": 1e9}, target="Leave", act_deadline=1e9)
    call_miss.target_str = "Leave"
    call_miss.pre_data = {}
    ref_miss = handlers._resolve_act_target(ctx_miss, call_miss)
    assert ref_miss is not None and ref_miss["reason"] == "target_not_visible"
    assert call_miss.expected_decision == {"timeline_serial": 4}
    assert call_miss.expected_interaction is None

    idless_identity_only = {
        "source": "button",
        "type": "nav",
        "display_label": "collision-id",
        "enabled": True,
        "binding_support": "identity_only",
    }
    colliding_other = {"id": "collision-id", "source": "button", "type": "nav", "display_label": "Other", "enabled": True}
    ctx_li = SimpleNamespace(
        client=SimpleNamespace(
            state=lambda **_kw: {
                "decision": {"timeline_serial": 7},
                "game_state": {"interactions": [idless_identity_only, colliding_other]},
            }
        )
    )
    call_li = handlers._ActCall(params={"_result_deadline": 1e9}, target="collision-id", act_deadline=1e9, by="label")
    call_li.target_str = "collision-id"
    call_li.pre_data = {}
    ref_li = handlers._resolve_act_target(ctx_li, call_li)
    assert ref_li is not None and ref_li["reason"] == "label_identity_unavailable"
    annotated_li = handlers._annotate_binding_support_refusal(dict(ref_li), call_li)
    assert annotated_li.get("binding_support") == "identity_only" and "binding_guidance" in annotated_li

    gs = GameState()
    try:
        ok_a, _, ack_a = gs.submit_command_with_ack(
            {"name": "act", "nonce": "ev-inplace", "reset_generation": 0, "args": {"index": 1}}
        )
        assert ok_a and ack_a["action_nonce"] == "ev-inplace"
        assert gs.consume_command() is not None
        assert gs.finalize_act_dispatch("ev-inplace", gs._act_transactions["ev-inplace"]["reserved_at"])
        list_ref = gs._act_transactions["ev-inplace"]["events"]
        gs.push_event({"type": "narration", "text": "One"})
        gs.push_event({"type": "narration", "text": "Two"})
        assert gs._act_transactions["ev-inplace"]["events"] is list_ref and len(list_ref) == 2
    finally:
        gs._durability.close()
        gs._close_log()


def test_ar_control_refusal_visibility_disabled_covered_panel_and_startup_empty(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from in_memory_bridge_transport import InMemoryBridgeTransport
    from vnflight import format as vf, handlers

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ar_refusal").install(monkeypatch)
    try:
        cl_adj, shim_adj, _ = transport.provision_slot("owned-adj-missing")
        slider_row = {
            "id": "bar:power", "display_label": "Power", "source": "button", "screen": "panel", "type": "bar",
            "category": "adjustments", "operations": ["adjust"], "control_id": "input:power", "units": "adjustment_position",
            "value": 10, "range": 100, "step": 5, "integer_range": True, "annotation": "position 10 / 100; step 5", "binding_revision": 1,
        }
        cont_row = {"id": "continue", "display_label": "Continue", "screen": "panel", "source": "button", "type": "other", "category": "other"}
        rows_adj = [slider_row, cont_row]
        btns_adj = [dict(r, label=r["display_label"], _category=r["category"]) for r in rows_adj]
        in_ctrl = {
            "id": "input:power", "label": "Power", "screen": "panel", "layer": "screens", "kind": "bar",
            "availability": "operable", "screen_sensitive": True, "operations": ["adjust"], "units": "adjustment_position",
            "value": 10, "range": 100, "step": 5, "integer_range": True,
        }
        assert shim_adj.push_event({"type": "context", "context": "in_game"})[0] == 200
        assert shim_adj.push_event({"type": "game_state", "interactions": rows_adj, "screen_buttons": btns_adj, "input_controls": [in_ctrl]})[0] == 200
        ctx_adj = handlers.HandlerContext(cl_adj)
        handlers.handle_tool(ctx_adj, "state", {"format": "json"})
        for missing_tgt in ("missing", "missing:slider"):
            r_miss = handlers.handle_tool(ctx_adj, "adjust", {"target": missing_tgt, "value": 60, "wait": False})
            assert r_miss["reason"] == "target_not_visible" and r_miss["execution_applied"] is False
            assert shim_adj.poll_command() is None

        cl_st, shim_st, gs_st = transport.provision_slot("owned-startup-empty")
        assert gs_st is not None
        gs_st.status = "starting"
        assert shim_st.push_event({"type": "screen_content", "screens": ["menu"], "overlay_active": True, "overlay_screens": ["menu"], "buttons": [], "interactions": []})[0] == 200
        r_st = handlers.handle_tool(handlers.HandlerContext(client=cl_st), "act", {"target": "Route B", "wait": False})
        assert r_st["reason"] == "target_not_visible"
        assert "No controls" in r_st["error"] and "wait" in r_st["error"]
        assert "back" not in r_st["error"] and "visible option" not in r_st["error"]
    finally:
        transport.close()

    for op in ("act", "adjust", "drag_source", "drop_target"):
        dis_res = handlers._control_operation_refusal({"id": "closed", "display_label": "Closed", "disabled": True, "operations": []}, op)
        assert dis_res is not None and dis_res["reason"] == "interaction_disabled" and dis_res["execution_applied"] is False
        assert "disabled" in dis_res["error"] and "Closed" in dis_res["error"]

    patch_text_interface(monkeypatch, ["mcp"])
    cov_rendered = {
        "_data": {
            "_hidden_menu": {"panel": "preferences", "labels": ["Leave town forever", "Stay here"]},
            "_modal_overlay_screens": ["preferences"],
            "_lifecycle": {"suspended_game_menu_pending": True},
        }
    }
    for fz_tgt in ("Leave town", "town forever"):
        assert handlers._modal_overlay_hidden_label_refusal(fz_tgt, cov_rendered) is None
        cov_res = handlers._modal_overlay_hidden_label_refusal(fz_tgt, cov_rendered, unresolved=True)
        assert cov_res is not None and "hidden behind preferences" in cov_res["error"]
        assert "back()" in cov_res["error"] and "advance" not in cov_res["error"]
    unk_res = handlers._modal_overlay_hidden_label_refusal("nonexistent", cov_rendered, unresolved=True)
    assert unk_res is not None and "visible controls" in unk_res["error"] and "hidden behind" not in unk_res["error"]


def _ar_wire_decision(raw: dict[str, Any]) -> dict[str, Any]:
    import hashlib
    from vnflight.action_surface import request_decision_id
    from vnflight.bridge import GameState
    from vnflight.decision import decision_interactions, decision_target_key

    sig = f"{GameState._actionable_screen_signature(raw.get('game_state'))}\x1f{GameState._actionable_request_signature(raw.get('pending_request'))}"
    return {
        "instance_id": raw.get("instance_id", "scripted-bridge"),
        "reset_generation": raw.get("reset_generation", 0),
        "epoch": 0,
        "timeline_serial": 1,
        "request_id": request_decision_id(raw.get("pending_request")),
        "target_occurrences": {decision_target_key(r): 1 for r in decision_interactions(raw)},
        "surface": hashlib.sha256(sig.encode()).hexdigest(),
    }


def test_ar_idless_partial_section_read_preserves_category_and_unshown_isolation(
    simulated_host_time: Any,
) -> None:
    _ = simulated_host_time
    import copy
    from vnflight import handlers
    from vnflight.client import BridgeClient, WaitResult

    def _idless_ctx(paths_annotation: str | None = None) -> tuple[handlers.HandlerContext, list[dict[str, Any]]]:
        p_btn: dict[str, Any] = {"label": "Crossroads", "screen": "panel", "_category": "paths", "actions": ["Return"]}
        if paths_annotation:
            p_btn["annotation"] = paths_annotation
        btns = [p_btn, {"label": "Crossroads", "screen": "hud", "_category": "navigation", "actions": ["Return"], "annotation": "Service passage"}]
        interactions = [dict(r, source="button", type="other", display_label=r["label"], index=i) for i, r in enumerate(btns, 1)]
        raw: dict[str, Any] = {
            "instance_id": "g-idless", "reset_generation": 0, "status": "running", "transcript": [], "pending_request": None,
            "game_state": {"button_categories": {"paths": {"header": "PATHS"}}, "screen_buttons": btns, "interactions": interactions},
        }
        raw["decision"] = _ar_wire_decision(raw)
        cl = BridgeClient("http://127.0.0.1:1")
        posts: list[dict[str, Any]] = []
        cl._get = lambda p, **_kw: (200, copy.deepcopy({"/state": raw, "/screen": {"screen": {}}, "/pending": {"pending": None}, "/game_state": {"game_state": raw["game_state"]}}[p]))
        cl._post = lambda _p, cmd, **_kw: (posts.append(cmd), (200, {"ok": True, "success": True, "action_id": 1, "transaction_state": "accepted", "pending": True}))[1]
        cl.wait = lambda **_kw: (cl.state(), WaitResult())[1]  # type: ignore[method-assign]
        cl.state()
        return handlers.HandlerContext(client=cl), posts

    for with_partial in (False, True):
        ctx_p, posts_p = _idless_ctx()
        shown = handlers.handle_tool(ctx_p, "wait", {"timeout": 1, "format": "quiet"})
        assert "Crossroads" in shown["buttons"] and "Service" not in shown["buttons"]
        if with_partial:
            part = handlers.handle_tool(ctx_p, "sections", {"show": "PATHS"})
            assert "Crossroads" in part["buttons"] and "Service" not in part["buttons"]
        ev_rows = [(r.get("screen"), r.get("annotation")) for r in ctx_p.client.presented_decision["interactions"]]
        r_act = handlers.handle_tool(ctx_p, "act", {"target": "Service", "wait": False})
        assert not posts_p and ("hud", "Service passage") not in ev_rows and r_act.get("ok") is not True

    ctx_u, posts_u = _idless_ctx()
    handlers.handle_tool(ctx_u, "wait", {"timeout": 1, "format": "quiet"})
    handlers.handle_tool(ctx_u, "sections", {"show": "PATHS"})
    r_unshown = handlers.handle_tool(ctx_u, "act", {"target": "Service", "wait": False})
    assert not posts_u and r_unshown.get("section") != "PATHS" and r_unshown.get("reason") != "section_changed"

    outcomes = []
    for do_read in (False, True):
        ctx_s, posts_s = _idless_ctx("Main road")
        handlers.handle_tool(ctx_s, "wait", {"timeout": 1, "format": "quiet"})
        if do_read:
            handlers.handle_tool(ctx_s, "sections", {"show": "PATHS"})
        r_s = handlers.handle_tool(ctx_s, "act", {"target": "Main", "wait": False})
        outcomes.append((bool(posts_s), r_s.get("reason")))
    assert outcomes[0] == outcomes[1] and outcomes[1][1] not in ("section_changed", "section_closed")


def test_ar_menu_scenario_a(simulated_host_time: Any) -> None:
    _ = simulated_host_time


def test_ar_menu_bridgeclient_handlercontext_handle_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    import copy
    import os
    from vnflight import handlers
    from vnflight.client import BridgeClient
    from vnflight.presentation import copy_presentation

    labels = ["Ask about the door", "Ask about the key", "Ask about the lamp", "Open the door", "Leave"]
    auto_btn = {"id": "_focus_list:Auto forward", "source": "button", "type": "other", "display_label": "Auto forward", "index": 1, "binding_revision": 7, "disabled": False}

    def _ch(n: int, lbl: str) -> dict[str, Any]:
        return {"id": str(n), "source": "choice", "type": "choice", "display_label": lbl, "index": n, "choice_index": n, "screen": "", "disabled": False, "caption": False}

    def _req(lbls: list[str] = labels) -> dict[str, Any]:
        return {"type": "choice_request", "id": "menu-race", "interaction_owner": "1:3", "timeline_serial": 1, "choices": [{"id": str(n), "label": l} for n, l in enumerate(lbls, 1)], "interactions": [_ch(n, l) for n, l in enumerate(lbls, 1)]}

    def _scrape(lbls: list[str] = labels) -> dict[str, Any]:
        return {"type": "game_state", "choice_request_id": "menu-race", "interaction_owner": "1:3", "timeline_serial": 1, "choices": list(lbls), "interactions": [_ch(n, l) for n, l in enumerate(lbls, 1)] + [auto_btn]}

    def _shown_before_scrape() -> tuple[dict[str, Any], list[dict[str, Any]], handlers.HandlerContext]:
        stale_gs = {"type": "game_state", "choice_request_id": None, "interaction_owner": "1:3", "timeline_serial": 1, "interactions": [auto_btn]}
        transcript = [{"type": "dialogue", "who": "Guide", "text": "Choose.", "_seq": 11}, dict(_req(), _seq=12)]
        script_st: dict[str, Any] = {"instance_id": "g-race", "reset_generation": 0, "status": "playing", "game_state": stale_gs, "pending_request": _req(), "event_counter": 12}
        cmds: list[dict[str, Any]] = []
        cl = BridgeClient("http://127.0.0.1:1")
        cl.cursor = 10

        def _get(p: str, params: Any = None, **_kw: Any) -> tuple[int, Any]:
            if p == "/state":
                since = int((params or {}).get("since", 0) or 0)
                st = copy.deepcopy(script_st)
                st["transcript"] = [copy.deepcopy(e) for e in transcript if e["_seq"] > since]
                st["decision"] = _ar_wire_decision(st)
                return 200, st
            if p == "/pending":
                return 200, {"pending": copy.deepcopy(script_st["pending_request"])}
            if p == "/game_state":
                st_g = copy.deepcopy(script_st)
                st_g["decision"] = _ar_wire_decision(st_g)
                return 200, st_g
            return 200, {"screen": None}

        def _post(p: str, body: dict[str, Any], **_kw: Any) -> tuple[int, Any]:
            if p.endswith("/command"):
                cmds.append(copy.deepcopy(body))
            return 200, {"ok": True, "success": True, "action_nonce": body.get("nonce"), "action_id": 1, "transaction_state": "accepted", "pending": True}

        cl._get, cl._post = _get, _post
        ctx = handlers.HandlerContext(cl)
        shown = handlers.handle_wait(ctx, {"timeout": 1})
        assert "3: Ask about the lamp" in handlers.render_tool_result_text(handlers.strip_internal_result_fields(shown))
        return script_st, cmds, ctx

    st1, cmds1, ctx1 = _shown_before_scrape()
    st1["game_state"] = _scrape()
    r1 = handlers.handle_act(ctx1, {"target": "3", "wait": False})
    assert r1.get("reason") is None and len(cmds1) == 1 and cmds1[0]["args"]["index"] == 3 and cmds1[0]["args"]["label"] == "Ask about the lamp"

    st2, cmds2, ctx2 = _shown_before_scrape()
    changed = labels[:2] + ["Blow out the lamp"] + labels[3:]
    st2["game_state"], st2["pending_request"] = _scrape(changed), _req(changed)
    assert handlers.handle_act(ctx2, {"target": "3", "wait": False}).get("reason") == "stale_numbered_surface" and cmds2 == []

    with monkeypatch.context() as mp:
        mp.setitem(os.environ, "VNFLIGHT_ACT_SAMENESS", "raw")
        st3, cmds3, ctx3 = _shown_before_scrape()
        st3["game_state"] = _scrape()
        assert handlers.handle_act(ctx3, {"target": "3", "wait": False}).get("reason") == "stale_numbered_surface" and cmds3 == []

    src_p: dict[str, Any] = {"_decision_interactions": [_ch(1, "A")]}
    set_presentation(src_p, snapshot={"s": 1}, decision={"surface": "x"})
    tgt_p: dict[str, Any] = {"_interactions": [auto_btn]}
    copy_presentation(tgt_p, src_p)
    assert tgt_p["_decision_interactions"] == [_ch(1, "A")] and tgt_p["_presentation"]["decision"] == {"surface": "x"}


def test_ar_label_act_fence_allows_ambient_toast_and_blocks_cleared_presentation(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argparse import Namespace
    from in_memory_bridge_transport import InMemoryBridgeTransport
    from vnflight import cli, handlers

    def _row(rid: str, lbl: str, scr: str = "hub") -> dict[str, Any]:
        return {"id": rid, "source": "button", "type": "shop", "display_label": lbl, "label": lbl, "screen": scr, "enabled": True}

    transport = InMemoryBridgeTransport(tmp_path / "bridge_ar_fence").install(monkeypatch)
    try:
        for toast_first in (False, True):
            cl_a, shim_a, _ = transport.provision_slot(f"fence-ambient-{toast_first}")
            assert shim_a.push_event({"type": "context", "context": "in_game"})[0] == 200
            rows = [_row("enter", "Enter"), _row("leave", "Leave")]
            assert shim_a.push_event({"type": "game_state", "interactions": rows, "screen_buttons": rows})[0] == 200
            ctx_a = handlers.HandlerContext(cl_a)
            handlers.handle_tool(ctx_a, "state", {})
            hud_ev = {"type": "game_state", "interactions": rows + [_row("journal", "Journal", "hud")], "screen_buttons": rows + [_row("journal", "Journal", "hud")]}
            toast_ev = {"type": "screen_content", "texts": ["Journal updated"], "screens": ["toast"]}
            for ev in ([toast_ev, hud_ev] if toast_first else [hud_ev, toast_ev]):
                assert shim_a.push_event(ev)[0] == 200
            r_a = handlers.handle_tool(ctx_a, "act", {"target": "Enter", "wait": False})
            assert r_a.get("reason") != "unread_story"
            cmd_a = shim_a.poll_command()
            assert cmd_a is not None and cmd_a.get("name") == "act"

        cl_c, shim_c, _ = transport.provision_slot("fence-cleared")
        assert shim_c.push_event({"type": "context", "context": "in_game"})[0] == 200
        assert shim_c.push_event({"type": "game_state", "interactions": [_row("enter", "Enter")], "screen_buttons": [_row("enter", "Enter")]})[0] == 200
        ctx_c = handlers.HandlerContext(cl_c)
        handlers.handle_tool(ctx_c, "state", {})
        cl_c.presented_decision = None
        assert shim_c.push_event({"type": "narration", "text": "A stranger blocks the next door."})[0] == 200
        assert shim_c.push_event({"type": "game_state", "interactions": [_row("enter2", "Enter")], "screen_buttons": [_row("enter2", "Enter")]})[0] == 200
        r_c = handlers.handle_tool(ctx_c, "act", {"target": "Enter", "wait": False})
        assert r_c.get("reason") == "unread_story" and shim_c.poll_command() is None

        cl_rb, _, _ = transport.provision_slot("fence-rebind")
        cl_rb.last_shown_decision = {"instance_id": "old"}
        cl_rb.reset_binding()
        assert cl_rb.last_shown_decision is None

        cl_cli, shim_cli, _ = transport.provision_slot("fence-cli-withhold")
        assert shim_cli.push_request({"type": "choice_request", "id": "m-cli", "choices": [{"id": "1", "label": "Enter"}], "interactions": [{"id": "1", "source": "choice", "type": "choice", "display_label": "Enter", "index": 1}]})[0] == 200
        cl_cli.poll(timeout=0)
        shown_cli = handlers.handle_state(handlers.HandlerContext(cl_cli), {"brief": False})
        before = {"instance_id": "seen"}
        cl_cli.last_shown_decision = cl_cli._cli_entry_last_shown = before
        cl_cli._prefetched_events = [{"type": "narration", "text": "Earlier story"}]
        saved: list[Any] = []
        with monkeypatch.context() as mp:
            mp.setattr(cli, "_make_session", lambda *_a: cl_cli)
            mp.setattr(cli, "handle_tool", lambda *_a: (setattr(cl_cli, "last_shown_decision", {"instance_id": "withheld"}), dict(shown_cli, ok=True, text="You step through."))[1])
            mp.setattr(cli, "_save_session", lambda *_a: saved.append(cl_cli.last_shown_decision))
            assert cli.cmd_act(Namespace(target="Enter", wait=True, timeout=1, json=False, quiet=False), None) == 0
        assert saved == [before]
    finally:
        transport.close()


def test_ar_resync_receipt_is_correlated_through_inmem_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from in_memory_bridge_transport import InMemoryBridgeTransport
    from vnflight import handlers

    transport = InMemoryBridgeTransport(tmp_path / "ar_resync_http").install(monkeypatch)
    try:
        client, shim_peer, gs = transport.provision_slot("resync")
        assert gs is not None
        seen: list[dict[str, Any]] = []
        orig_submit = gs.submit_command_with_ack

        def _submit_and_answer(command: dict[str, Any], *a: Any, **kw: Any):
            res = orig_submit(command, *a, **kw)
            if res[0]:
                polled = gs.consume_command()
                if polled is not None:
                    seen.append(polled)
                    gs.push_event(
                        dict(type="command_result", command=polled["name"], nonce=polled["nonce"], success=True)
                    )
            return res

        monkeypatch.setattr(gs, "submit_command_with_ack", _submit_and_answer)
        result = handlers._run_resync_for_act_retry(
            handlers.HandlerContext(client), deadline=transport.clock.monotonic() + 4.0
        )
        assert result["success"] is True
        assert result["nonce"] == seen[0]["nonce"]
        assert "nonce" not in (seen[0].get("args") or {})
    finally:
        transport.close()


def test_ar_annotated_text_is_resolved_once_then_sent_by_internal_id() -> None:
    from types import SimpleNamespace as NS
    from host_spec_helpers import numbered_menu_state, read_numbered_menu
    from shim_loader import load_shim_functions
    from vnflight import handlers

    raw = numbered_menu_state()
    rows = raw["game_state"]["interactions"][:2]
    for row, identity in zip(rows, ("friendly", "vanity")):
        row.update(id=identity, annotation=identity, display_label="Tell him the truth.")
    raw["pending_request"]["choices"] = raw["game_state"]["choices"] = ["Tell him the truth."] * 2
    ctx, _ = read_numbered_menu(raw, False, "state")
    result = handlers.handle_act(ctx, {"target": "vanity: Tell him the truth.", "wait": False})
    assert result.get("ok"), result
    assert [c for c in ctx.client.action_calls if c[0] == "act"] == [("act", "vanity")]
    ns = load_shim_functions(
        "_vnf_resolve_act_interaction",
        namespace={
            "_vnf_normalize_quotes": lambda text: text,
            "_vnf_runtime": NS(_vnf_current_interactions=rows, _vnf_interaction_aliases={}),
        },
    )
    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({"label": "vanity"})
    assert matched["id"] == "vanity" and not ambiguous
# ---------------------------------------------------------------------------
# Unidentified duplicate button isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("number", [1, 2])
def test_ar_unidentified_duplicate_buttons_do_not_borrow_last_matching_identity(
    number: int,
) -> None:
    from host_spec_helpers import MockClient
    from vnflight import handlers

    client = MockClient()
    client._state = {
        "context": {"context": "in_game"},
        "game_state": {
            "screen_buttons": [
                dict(label="Use", screen="panel", category="actions", actions=["Function"])
                for _ in range(2)
            ],
            "interactions": [
                dict(
                    id=identity,
                    index=index,
                    source="button",
                    type="other",
                    display_label="Use",
                    screen="panel",
                )
                for index, identity in [(1, "panel:Use"), (2, "panel:Use#2")]
            ],
        },
    }
    data = fmt_mod.build_state_data(client._state)
    assert all(not button.get("id") and "index" not in button for button in data["buttons"])
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, {})
    result = handlers.handle_act(ctx, {"target": str(number), "wait": False})
    if result["ok"]:
        identity = "panel:Use" if number == 1 else "panel:Use#2"
        assert [(name, value) for name, value in client.action_calls if name == "act"] == [
            ("act", identity)
        ]
    else:
        assert "unambiguous interaction identity" in result["error"]
        assert not [call for call in client.action_calls if call[0] == "act"]
