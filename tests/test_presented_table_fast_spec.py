"""Sub-second unit contract suite for ``sections.py`` & ``presented_table.py``.

Runs in <1.5s with zero threads, sockets, or sleeps so coverage-routed AST
mutation kills >95% of ``sections.py`` and ``presented_table.py`` mutants
immediately before falling back to stateful integration scenarios.
"""
from __future__ import annotations

import copy
import hashlib
import threading
from types import SimpleNamespace as NS

import pytest

from host_spec_helpers import _scraped_button_state, _state_with_decision
from host_spec_helpers import chooser, moved_on, tree_session
from vnflight import client as client_mod, format as fmt_mod, handlers, presented_table as pt, sections as sec
from vnflight.action_outcome import refusal
from vnflight.decision import decision_target_key, interaction_fingerprint
from vnflight.presented_table import HeldRead, PresentedTable, private_read


def _ctx(**client):
    defaults = dict(
        presented_decision=None,
        last_shown_decision=None,
        last_request_id=None,
        last_choices=None,
        last_actionable_snapshot=None,
        instance_id="i1",
        _instance_reset_generation=0,
        _action_serial=5,
    )
    defaults.update(client)
    return NS(client=NS(**defaults), _presentation_lane_epoch=0, _presentation_owner_lock=threading.Lock())


def _table(**extra):
    value = dict(
        request_id="r1",
        choices=["Yes"],
        snapshot={"s": 1},
        decision={
            "instance_id": "i1", "reset_generation": 0, "epoch": 0,
            "timeline_serial": 1, "shim_instance": "s1", "interaction_owner": "o1",
            "request_id": "r1", "target_occurrences": {"a": 1, "b": 2},
        },
        interactions=[{"id": "a", "display_label": "Alpha", "source": "button", "type": "other", "binding_revision": 1}],
        controls=[{"number": 1, "id": "a", "label": "Alpha", "source": "button", "section": "buttons"}],
    )
    value.update(extra)
    return value


def test_fast_sections_short_name_edge_cases_end_contain():
    # short_name edge cases: must end with ")" AND contain " (" with non-empty head.
    assert sec.short_name("MAP (hint) trailing") == "MAP (hint) trailing"
    assert sec.short_name("MAP_NO_PAREN)") == "MAP_NO_PAREN)"
    assert sec.short_name("(only)") == "(only)"
    assert sec.short_name("MAP (hint)") == "MAP"

    # _section_game empty, non-str truthy int, vs valid string
    for bad_game in ("", 123, None):
        assert sec._section_game(NS(
            credential=NS(binding=NS(game_launch_id="l1")),
            session_runtime=NS(document={"reservations": {"l1": {"game_id": bad_game}}}),
        )) == ""

    # restore_section_view continue -> break checks (bad item BEFORE valid item!)
    client = NS()
    sec.restore_section_view(client, {
        "open": "not-a-dict",
        "seen": {123: {"a": "b"}, "bad_val": "str", "ok_game": {"c": "d"}},
        "reveal": {"ok_game": {"r": True}},
    })
    assert client.section_view == {
        "open": {},
        "seen": {"ok_game": {"c": "d"}},
        "reveal": {"ok_game": {"r": True}},
    }

    # _section_digest forces is_selected=False (exact sha256 match against unselected render)
    expected_text = fmt_mod.format_categorized_buttons(
        {"other": [{"label": "Go", "actions": ["Jump"], "is_selected": False}]}, {},
    )
    assert sec._section_digest(
        "other", [{"label": "Go", "actions": ["Jump"], "is_selected": True, "display_index": 7}], {},
    ) == hashlib.sha256(expected_text.encode("utf-8")).hexdigest()[:24]

    # _shown_categories: missing data/buttons, quiet text WITH hidden navigation + visible other, JSON match/mismatch!
    ctx = tree_session(chooser(list_collapse="open"))
    text_rep = handlers.handle_state(ctx, {"brief": False, "format": "text"})
    json_rep = handlers.handle_state(ctx, {"brief": False, "format": "json"})
    nav_and_other = _scraped_button_state({
        "status": "running",
        "game_state": {"screen_buttons": [
            {"id": "nav-1", "label": "Save", "screen": "quick_menu", "_category": "navigation", "actions": ["ShowMenu"]},
            {"id": "act-1", "label": "Inspect", "screen": "room", "_category": "other", "actions": ["Jump"]},
        ]},
    })
    q_ctx = tree_session(nav_and_other)
    quiet_nav_rep = handlers.handle_state(q_ctx, {"brief": False, "format": "quiet"})
    shown_quiet = sec._shown_categories(quiet_nav_rep)
    assert shown_quiet is not None and set(shown_quiet[2].keys()) == {"other"}
    assert sec._shown_categories({"_data": None, "buttons": "x"}) is None
    assert sec._shown_categories({"_data": text_rep["_data"], "buttons": ""}) is None
    assert sec._shown_categories(text_rep) is not None
    assert sec._shown_categories(json_rep) is not None
    assert sec._shown_categories(dict(json_rep, buttons={"wrong": []})) is None

    # _known_sections 3-way duplicate header (catches NotIn -> In!) & _find_section (" (closed)", short_name fallback)
    known = sec._known_sections(
        ["c1", "c2", "c3", "c4"],
        {"c1": {"header": "DUP"}, "c2": {"header": "DUP"}, "c3": {"header": "DUP"}, "c4": {"header": "LONG (hint to act)"}},
    )
    assert len(sec._find_section(known, "DUP")) == 3
    assert [r[0] for r in sec._find_section(known, "LONG (hint to act) (closed)")] == ["c4"]
    assert [r[0] for r in sec._find_section(known, "NOT_CLOSED (closed)")] == []
    assert [r[0] for r in sec._find_section(known, "LONG")] == ["c4"]

    # present_sections nested-only wait when NO section is closed (no _closed_sections key in nested or outer!)
    nested_open = {"ok": True, "wait": copy.deepcopy(text_rep)}
    sec.present_sections(ctx, "load", nested_open)
    assert "_closed_sections" not in nested_open and "_data" in nested_open

    # _present_sections: non-dict AND "sections" skip
    sec._present_sections(ctx, "state", "not-a-dict")
    sec._present_sections(ctx, "sections", text_rep)


def test_fast_sections_first_revealed_renders_groups_closed():
    # _present_sections with TWO closed sections:
    # 1) first section revealed ("rows": True -> renders "--- GROUPS (closed) ---" WITH rows) while second stays folded!
    two_closed_ctx = tree_session(chooser(group_collapse="closed", list_collapse="closed", items=["One"]))
    sec.section_view(two_closed_ctx.client)["reveal"][""] = {"demo_groups": True}
    rev_rep = handlers.handle_state(two_closed_ctx, {"brief": False, "format": "text"})
    sec.present_sections(two_closed_ctx, "state", rev_rep)
    assert "--- GROUPS (closed) ---" in rev_rep["buttons"] and "Weapons" in rev_rep["buttons"]
    assert "--- LIST (closed) ---\n1 item" in rev_rep["buttons"] and "Alpha" not in rev_rep["buttons"]
    assert "demo_groups" in rev_rep["_buttons_categorized"] and "demo_list" not in rev_rep["_buttons_categorized"]

    # 2) first section changed while second stays folded, plus controls filtering keeps choice & open button controls!
    moved_groups = chooser("Lore", group_collapse="closed", list_collapse="closed", items=["One"])
    # Mutate groups rows so digest changes while LIST ("One") is unchanged!
    moved_groups["game_state"]["screen_buttons"].insert(
        0, {"label": "Magic", "screen": "chooser", "_category": "demo_groups", "actions": ["SetVariable"]},
    )
    moved_on(two_closed_ctx, moved_groups)
    chg_rep = handlers.handle_state(two_closed_ctx, {"brief": False, "format": "text"})
    chg_rep["controls"] = [
        {"section": "pending", "number": 99, "label": "ChoiceKeep"},
        {"section": "buttons", "number": 2, "label": "Done"},
        {"section": "buttons", "number": 1, "label": "One"},
    ]
    sec.present_sections(two_closed_ctx, "state", chg_rep)
    assert "(closed; changed) ---" in chg_rep["buttons"] and "Magic" in chg_rep["buttons"]
    assert "--- LIST (closed) ---" in chg_rep["buttons"]
    assert [c["number"] for c in chg_rep["controls"]] == [99, 2]

    # JSON closed_sections & selected item summary
    c_fold = tree_session(chooser(list_collapse="closed", items=["One"]))
    j1 = handlers.handle_tool(c_fold, "state", {"format": "json"})
    assert j1["closed_sections"] == [{"section": "LIST", "items": 1, "selected": []}]
    moved = chooser(list_collapse="closed", items=["One", "Two"])
    for b in moved["game_state"]["screen_buttons"]:
        if b.get("label") == "Two":
            b["is_selected"] = True
    moved_on(c_fold, moved)
    j2 = handlers.handle_tool(c_fold, "state", {"format": "json"})
    assert {"section": "LIST", "changed": True} in j2["closed_sections"]
    t3 = handlers.handle_tool(c_fold, "state", {"format": "text"})
    assert "2 items, selected: Two" in t3["buttons"]


def test_fast_sections_ambiguous_same_full_header_shared():
    # show_sections:
    # - ambiguous same full header vs ambiguous shared short name with distinct full headers!
    ambig_state = _scraped_button_state({
        "status": "running",
        "game_state": {
            "button_categories": {
                "dup_a": {"header": "SAME"},
                "dup_b": {"header": "SAME"},
                "map_n": {"header": "MAP (north)"},
                "map_s": {"header": "MAP (south)"},
            },
            "screen_buttons": [
                {"id": "1", "label": "A", "screen": "s", "_category": "dup_a", "actions": ["Jump"]},
                {"id": "2", "label": "B", "screen": "s", "_category": "dup_b", "actions": ["Jump"]},
                {"id": "3", "label": "N", "screen": "s", "_category": "map_n", "actions": ["Jump"]},
                {"id": "4", "label": "S", "screen": "s", "_category": "map_s", "actions": ["Jump"]},
            ],
        },
    })
    ambig_fresh = handlers.handle_state(tree_session(ambig_state), {"brief": False})
    same_hdr_err = sec.show_sections(NS(), ambig_fresh, {"show": ["SAME"]}, "text")
    diff_hdr_err = sec.show_sections(NS(), ambig_fresh, {"show": ["MAP"]}, "text")
    assert same_hdr_err["reason"] == "ambiguous_section" and "same header" in same_hdr_err["error"]
    assert diff_hdr_err["reason"] == "ambiguous_section" and "Use the full name." in diff_hdr_err["error"]

    # - show on closed section renders "(closed)" header over rows; open renders plain header without "(closed)"!
    fresh = handlers.handle_state(tree_session(chooser(list_collapse="closed")), {"brief": False})
    peek_closed = sec.show_sections(NS(), fresh, {"show": ["LIST"]}, "text")
    assert "--- LIST (closed) ---" in peek_closed["buttons"] and "Alpha" in peek_closed["buttons"]
    open_now = sec.show_sections(NS(), fresh, {"open": ["MISSING_FIRST", "LIST"]}, "text")
    assert "--- LIST ---" in open_now["buttons"] and "(closed)" not in open_now["buttons"]
    r_open = sec.show_sections(NS(), fresh, {"open": ["MISSING_FIRST", "LIST"]}, "json")
    assert "demo_list" in r_open["buttons"] and "MISSING_FIRST" in r_open["note"]
    assert any(u["cat"] != "demo_list" for u in r_open["_sections_unshown"])
    assert all(u["cat"] != "demo_list" for u in r_open["_sections_unshown"])


def test_fast_screen_build_genuine_unnamed_screen_choice(monkeypatch):
    # Build a genuine unnamed screen-choice surface (no request id, choice-typed button/screen interactions).
    raw_sc = _state_with_decision({
        "status": "running",
        "pending_request": None,
        "game_state": {
            "screen_buttons": [
                {"id": "_focus_list:1", "label": "North", "screen": "map_choice", "_category": "choices", "actions": ["ChoiceReturn"]},
                {"id": "sc2", "label": "South", "screen": "map_choice", "_category": "choices", "actions": ["ChoiceReturn"]},
            ],
            "interactions": [
                {"id": "_focus_list:1", "source": "button", "type": "choice", "category": "choices",
                 "display_label": "North", "label": "North",
                 "screen": "map_choice", "action_names": ["ChoiceReturn"], "action_strs": ["Return('N')"], "binding_revision": 1},
                {"id": "sc2", "source": "screen", "type": "choice", "category": "choices",
                 "display_label": "South", "label": "South",
                 "screen": "map_choice", "action_names": ["ChoiceReturn"], "action_strs": ["Return('S')"], "binding_revision": 1},
                {"id": "hud1", "source": "other_src", "type": "nav", "display_label": "Save", "label": "Save",
                 "screen": "quick_menu", "action_names": ["ShowMenu"], "action_strs": ["ShowMenu('save')"], "binding_revision": 1},
            ],
        },
    })
    sc_ctx = tree_session(raw_sc)
    sc_ctx.client.state = lambda: copy.deepcopy(raw_sc)
    text_sc = handlers.handle_state(sc_ctx, {"brief": False, "format": "text"})
    json_sc = handlers.handle_state(sc_ctx, {"brief": False, "format": "json"})

    # 1. Valid text & JSON screen_choice_binding
    b_txt = pt.screen_choice_binding(text_sc)
    assert b_txt is not None and b_txt[0] is None and len(b_txt[1]) == 2 and isinstance(b_txt[2], dict)
    b_js = pt.screen_choice_binding(json_sc)
    assert b_js is not None and b_js[0] is None and len(b_js[1]) == 2

    # Fallback locations: _pending_raw and presentation snapshot at top level of rendered when absent from _data
    top_only = dict(text_sc, _data=dict(text_sc["_data"]))
    top_only["_pending_raw"] = top_only["_data"].pop("_pending_raw")
    snap_key = "_presentation"
    if snap_key in top_only["_data"]:
        top_only[snap_key] = top_only["_data"].pop(snap_key)
    assert pt.screen_choice_binding(top_only) is not None

    # 2. Every guard in screen_choice_binding rejects surgical single-field corruptions:
    assert pt.screen_choice_binding(None) is None
    assert pt.screen_choice_binding({}) is None
    assert pt.screen_choice_binding(dict(text_sc, pending="")) is None
    assert pt.screen_choice_binding(dict(text_sc, _data=dict(text_sc["_data"], _pending_raw="bad"))) is None
    assert pt.screen_choice_binding(dict(text_sc, _data=dict(text_sc["_data"], _pending_raw=dict(text_sc["_data"]["_pending_raw"], id="named")))) is None

    # Snapshot missing or carrying request_type
    no_snap = copy.deepcopy(text_sc)
    from vnflight.presentation import clear_presentation, presentation_snapshot
    clear_presentation(no_snap)
    clear_presentation(no_snap["_data"])
    assert pt.screen_choice_binding(no_snap) is None

    with_rtype = copy.deepcopy(text_sc)
    presentation_snapshot(with_rtype["_data"])["request_type"] = "choice_request"
    assert pt.screen_choice_binding(with_rtype) is None

    # Choice interaction with source="choice" (not button/screen) rejected; non-dict in interactions tolerated
    with_non_dict = copy.deepcopy(text_sc)
    presentation_snapshot(with_non_dict["_data"])["screen"]["interactions"].append("non-dict")
    assert pt.screen_choice_binding(with_non_dict) is not None

    bad_src = copy.deepcopy(text_sc)
    presentation_snapshot(bad_src["_data"])["screen"]["interactions"][0]["source"] = "choice"
    assert pt.screen_choice_binding(bad_src) is None

    # Snapshot equivalence failure
    monkeypatch.setattr(client_mod, "actionable_snapshots_equivalent", lambda a, b: False)
    assert pt.screen_choice_binding(text_sc) is None
    monkeypatch.undo()

    # Projected choices empty or mismatching _pending_raw labels
    no_choices_snap = copy.deepcopy(text_sc)
    presentation_snapshot(no_choices_snap["_data"])["screen"]["interactions"] = []
    assert pt.screen_choice_binding(no_choices_snap) is None

    mismatch_raw = copy.deepcopy(text_sc)
    mismatch_raw["_data"]["_pending_raw"] = {"id": "", "choices": [{"label": "East"}]}
    assert pt.screen_choice_binding(mismatch_raw) is None

    # JSON pending mismatching PresentedSurface(data).pending
    bad_json = copy.deepcopy(json_sc)
    bad_json["pending"] = dict(bad_json["pending"], choices=[])
    assert pt.screen_choice_binding(bad_json) is None

    # Formatted text pending empty numbers or wrong label
    assert pt.screen_choice_binding(dict(text_sc, pending="no numbers here")) is None
    assert pt.screen_choice_binding(dict(text_sc, pending="  1: Wrong\n  2: South")) is None
    assert pt._formatted_pending_labels({"pending": "  1:\n  2: Valid"}) == ["valid"]


def test_fast_screen_rendered_binding_folded_quiet_omitted_screen():
    # rendered_binding: all-folded / quiet-omitted screen with _buttons_categorized + _data.buttons & malformed _pending_raw
    assert pt.rendered_binding("bad") is None
    folded_empty = {
        "buttons": "",
        "_buttons_categorized": {},
        "_data": {"buttons": [{"label": "Save"}], "_pending_raw": "not-dict"},
    }
    assert pt.rendered_binding(folded_empty) == (None, None, None)
    assert pt.rendered_binding({"buttons": "", "_buttons_categorized": {}, "_data": {"buttons": []}}) is None
    assert pt.rendered_binding({"buttons": "", "_buttons_categorized": None, "_data": {"buttons": [{"label": "Save"}]}}) is None
    assert pt.rendered_binding({"buttons": "1: Go", "_data": None, "_pending_raw": {"id": "r", "choices": ["Go"]}}) == ("r", ["Go"], None)


def test_fast_presented_build_table_missing_snapshot_nested_wait():
    # build_table: missing snapshot -> None; nested wait holder -> stands=True!
    assert pt.build_table(("r", None, None), {"_data": {"_presentation": {"decision": {"d": 1}}}}) is None
    ctx_bt = tree_session(chooser(list_collapse="open"))
    st_rep = handlers.handle_state(ctx_bt, {"brief": False})
    nested_bt = pt.build_table((None, None, {"s": 1}), {"ok": True, "_data": dict(st_rep["_data"]), "wait": st_rep})
    assert nested_bt is not None and bool(nested_bt) is True

    # private_read on client WITHOUT preexisting _private_state_read attribute restores False
    fresh_client = NS()
    with private_read(fresh_client):
        assert fresh_client._private_state_read is True
    assert fresh_client._private_state_read is False

    # set_binding partial updates, clear_binding, retract_published, shown_fence fallback
    client = NS(last_request_id="r1", last_choices=["A"], last_actionable_snapshot={"s": 1},
                presented_decision=_table(), last_shown_decision={"whole": 1})
    pt.set_binding(client, request_id="r2")
    assert (client.last_request_id, client.last_choices, client.last_actionable_snapshot) == ("r2", ["A"], {"s": 1})
    pt.set_binding(client, choices=["B"])
    assert (client.last_request_id, client.last_choices, client.last_actionable_snapshot) == ("r2", ["B"], {"s": 1})
    pt.set_binding(client, snapshot={"s": 2})
    assert client.last_actionable_snapshot == {"s": 2}
    assert pt.shown_fence(NS(presented_decision=None, last_shown_decision={"whole": 1})) == {"whole": 1}
    assert pt.shown_fence(NS(presented_decision=_table(decision=None), last_shown_decision={"whole": 1})) == {"whole": 1}

    # publish(kind="act") & publish(kind="screen", fold_as=...)
    ctx = _ctx(last_request_id="old")
    token = pt._COMPOSING_ACT_RESPONSE.set(1)
    try:
        pt.publish(ctx, {"pending": "1: Go", "_pending_raw": {"id": "r-new", "choices": ["Go"]}}, kind="act")
        assert ctx.client.last_request_id == "old"
    finally:
        pt._COMPOSING_ACT_RESPONSE.reset(token)
    pt.publish(ctx, {"pending": "1: Go", "_pending_raw": {"id": "r-new", "choices": ["Go"]}}, kind="act")
    assert ctx.client.last_request_id == "r-new"

    # fold_as="state" folds even when tool="raw_cmd", while tool="state" with fold_as=None folds by tool!
    f_ctx = tree_session(chooser(list_collapse="closed"))
    raw_rep = handlers.handle_state(f_ctx, {"brief": False})
    folded_via_fold_as = pt.publish(f_ctx, copy.deepcopy(raw_rep), kind="screen", tool="custom", fold_as="state", epoch=f_ctx._presentation_lane_epoch)
    assert "LIST (closed)" in folded_via_fold_as["buttons"]


def test_fast_presented_tool_queued_story_tools_refused_skips_queue(monkeypatch):
    # _publish_screen:
    # 1) tool in _QUEUED_STORY_TOOLS: refused skips queue check; applied with queued story withholds & clears table!
    q_calls = []
    monkeypatch.setattr(handlers, "_show_queued_story_before_decision", lambda c, a, r: (q_calls.append(1) or (r, True)))
    q_ctx = _ctx(presented_decision=_table())
    pt.publish(q_ctx, "not-dict", kind="screen", tool="act", epoch=0)
    assert q_calls == []
    refused_act = refusal("unknown_target", "bad")
    pt.publish(q_ctx, refused_act, kind="screen", tool="act", epoch=0)
    assert q_calls == [] and q_ctx.client.presented_decision is not None
    pt.publish(q_ctx, {"ok": True, "success": True, "execution_applied": True, "buttons": "1: Go"}, kind="screen", tool="state", epoch=0)
    assert q_calls == []
    applied_act = {"ok": True, "success": True, "execution_applied": True, "pending": "1: Go", "buttons": "2: Map"}
    out_withheld = pt.publish(q_ctx, applied_act, kind="screen", tool="act", epoch=0)
    assert len(q_calls) == 1 and out_withheld.get("story_continues") is True and q_ctx.client.presented_decision is None
    monkeypatch.undo()

    # 2) _publish_screen unbound menu handling: epoch match + bind fail -> notes & clears; bind success or epoch mismatch -> skips!
    unb_reply = {"pending": "  1: Pick", "_pending_raw": {"id": "", "choices": ["Pick"]}}
    u_ctx = _ctx(presented_decision=_table())
    monkeypatch.setattr(handlers, "_bind_unnamed_rendered_menu", lambda *a, **k: False)
    # Epoch mismatch -> does NOT note unbound numbers or clear table
    r_stale = copy.deepcopy(unb_reply)
    pt.publish(u_ctx, r_stale, kind="screen", tool="state", epoch=99)
    assert "binding_guidance" not in r_stale and u_ctx.client.presented_decision is not None
    # Epoch match + bind fail -> notes unbound numbers and clears table
    r_live = copy.deepcopy(unb_reply)
    pt.publish(u_ctx, r_live, kind="screen", tool="state", epoch=0)
    assert "binding_guidance" in r_live and u_ctx.client.presented_decision is None
    # Bind success -> does NOT note unbound numbers
    u_ctx2 = _ctx(presented_decision=_table())
    monkeypatch.setattr(handlers, "_bind_unnamed_rendered_menu", lambda *a, **k: True)
    r_bound = copy.deepcopy(unb_reply)
    pt.publish(u_ctx2, r_bound, kind="screen", tool="state", epoch=0)
    assert "binding_guidance" not in r_bound
    monkeypatch.undo()


def test_fast_presented_publish_binding_pacing_guidance():
    timed = {"mode": "real_time", "start": "observed", "held": True, "observed": False}
    t_ctx = _ctx(observe_timed_choice=lambda t: True)
    rep_old_timer = {"timed_choice": dict(timed), "pacing_guidance": "Old timer sentence."}
    pt.publish_binding(t_ctx, ("r1", ["Go"], None), rep_old_timer)
    assert "Old timer sentence." not in rep_old_timer["pacing_guidance"]
    assert "binding_guidance" not in rep_old_timer  # no formatted pending labels!

    rep_unbuilt_numbered = {"pending": "  1: Go"}
    pt.publish_binding(t_ctx, ("r1", ["Go"], None), rep_unbuilt_numbered)
    assert "binding_guidance" in rep_unbuilt_numbered

    rep_built = handlers.handle_state(tree_session(chooser(list_collapse="open")), {"brief": False})
    pt.publish_binding(t_ctx, pt.rendered_binding(rep_built), rep_built)
    assert "binding_guidance" not in rep_built

    # unbound_menu_labels (_data.pending fallback & already-bound return []), note_unbound_numbers (auto scene with vs without buttons),
    # without_screen (boolean pending=True followed by buttons removal!), withhold_decision_behind_queued_rows (wait without timed_choice)
    assert pt.unbound_menu_labels({"_data": {"pending": {"type": "choice"}, "_pending_raw": {"id": "", "choices": ["Pick"]}}}) == ["pick"]
    assert pt.unbound_menu_labels(rep_built) == []
    auto_no_btn = {"pending": "Scene\n" + fmt_mod.automatic_scene_hint()}
    pt.note_unbound_numbers(auto_no_btn)
    assert "binding_guidance" not in auto_no_btn
    auto_with_btn = {"pending": "Scene\n" + fmt_mod.automatic_scene_hint(), "buttons": "1: Map"}
    pt.note_unbound_numbers(auto_with_btn)
    assert "binding_guidance" in auto_with_btn

    ws = pt.without_screen({"pending": True, "buttons": "1: Map", "controls": [{"number": 1}]})
    assert ws["pending"] is True and "buttons" not in ws and "controls" not in ws
    wh_no_wait_timer = pt.withhold_decision_behind_queued_rows({"timed_choice": dict(timed, outcomes=["x"]), "wait": {"ok": True}})
    assert "outcomes" not in wh_no_wait_timer["timed_choice"] and wh_no_wait_timer["wait"] == {"ok": True}

    # _publish_sections_table & _publish_read & present_sections exception safety
    s_ctx = _ctx(presented_decision=_table(), last_request_id="r1", last_choices=["Y"],
                 last_actionable_snapshot={"s": 1}, last_shown_decision={"keep": 1})
    pt.publish(s_ctx, "not-dict", kind="sections", epoch=0)
    pt.publish(s_ctx, {"buttons": "x"}, kind="sections", epoch=0)
    pt.publish(s_ctx, {"_sections_table": None}, kind="sections", epoch=99)
    assert s_ctx.client.presented_decision == _table()
    pt.publish(s_ctx, {"_sections_table": None}, kind="sections", epoch=0)
    assert s_ctx.client.presented_decision is None and s_ctx.client.last_request_id is None

    r_ctx = _ctx(_acted_request_id="spent-id", _private_state_read=False)
    pt.publish(r_ctx, {"pending": "1: X", "_pending_raw": {"id": "spent-id", "choices": ["X"]}}, kind="read")
    assert r_ctx.client.last_request_id is None
    held = HeldRead()
    with private_read(r_ctx.client, hold=held):
        with private_read(r_ctx.client):
            assert pt._PRIVATE_READS.get() == 2
        pt.publish(r_ctx, {"pending": "1: Ok", "_pending_raw": {"id": "ok-id", "choices": ["Ok"]}}, kind="read")
    assert r_ctx.client._private_state_read is False and held.binding[0] == "ok-id"

    broken_ctx = _ctx()
    orig_ps = sec.present_sections
    try:
        sec.present_sections = lambda c, f, r: (r.update(corrupted=True), (_ for _ in ()).throw(RuntimeError("boom")))
        restored = pt.publish(broken_ctx, {"buttons": "1: Safe", "keep": 42}, kind="screen", tool="state", epoch=0)
        assert "corrupted" not in restored and restored["keep"] == 42
    finally:
        sec.present_sections = orig_ps


def test_fast_marks_presentedtable_decision_target_key():
    sc_inter = {"id": "_focus_list:1", "source": "button", "type": "choice", "category": "choices",
                "display_label": "North", "action_names": ["ChoiceReturn"], "binding_revision": 4}
    dis_inter = {"id": "dis1", "source": "button", "display_label": "Off", "disabled": True, "binding_revision": 1}
    idless_inter = {"id": None, "source": "choice", "display_label": "Anon"}
    btn_inter = {"id": "b1", "source": "button", "display_label": "Save", "binding_revision": 2}
    tbl_sc_marks = PresentedTable(
        request_id=None,
        decision=None,
        interactions=[idless_inter, dis_inter, sc_inter, btn_inter],
        controls=[
            {"number": None, "id": "b1", "label": "Save", "source": "button"},
            {"number": 9, "id": None, "label": "Anon", "source": "choice"},
            {"number": 1, "label": "North", "source": "choice"},
        ],
        delivered=[decision_target_key(sc_inter), decision_target_key(btn_inter)],
        stands=True,
    )
    m_sc = tbl_sc_marks.screenshot_marks()
    assert m_sc["rows"] == {"_focus_list:1": [4, "1"], "b1": [2, "Save"]}
    assert m_sc["shim_instance"] is None

    # When request_id is set ("req-1"), choice control is NOT treated as _screen_choice!
    tbl_named_req = copy.deepcopy(tbl_sc_marks)
    tbl_named_req.request_id = "req-1"
    assert tbl_named_req.screenshot_marks()["rows"]["_focus_list:1"] == [4, "North"]

    # PresentedTable.digit_candidates:
    # - skips non-dict, source="choice", disabled button BEFORE digit buttons,
    # - includes "[8]" (isdigit ONLY when exact=True strips brackets!), skips non-digit "9a",
    # - skips already-numbered button "1" AND already-numbered screen choice "2",
    # - appends unnumbered digit buttons "[8]" and "7"!
    sc_digit = {"id": None, "source": "screen", "type": "choice", "category": "choices",
                "display_label": "2", "action_names": ["Return"]}
    tbl_digits = PresentedTable(
        interactions=[
            "not-dict",
            {"id": "ch", "source": "choice", "display_label": "3"},
            {"id": "dis", "source": "button", "display_label": "4", "disabled": True},
            {"id": "nondig", "source": "button", "display_label": "9a"},
            {"id": "brack", "source": "button", "display_label": "[8]"},
            {"id": "b1", "source": "button", "display_label": "1"},
            sc_digit,
            {"id": "b7", "source": "button", "display_label": "7"},
        ],
        controls=[
            {"number": 1, "id": "b1", "label": "1", "source": "button"},
            {"number": 2, "label": "2", "source": "choice"},
        ],
        stands=True,
    )
    d_cands = tbl_digits.digit_candidates()
    assert [c.get("label") for c in d_cands] == ["1", "2", "[8]", "7"]
    assert d_cands[-1] == {"label": "7", "id": "b7", "number": None}


def test_fast_marks_uncategorized_enabled_action_kept_whitespace():
    # printed_rows:
    # - surface.pending is None -> returns button rows cleanly,
    # - malformed pending (PresentedSurface exception) -> returns button rows collected so far,
    # - non-dict items in choices skipped,
    # - categorized disabled action KEPT, uncategorized disabled action DROPPED,
    #   uncategorized enabled action KEPT, whitespace action DROPPED, suppressed action DROPPED!
    assert pt.printed_rows({"pending": "x", "_data": {"pending": None}}) == []
    assert pt.printed_rows({"pending": "x", "_data": {"pending": {"choices": [], "actions": ["bad-not-dict"]}}}) == []
    pr = pt.printed_rows({
        "pending": "1: Go",
        "_data": {
            "pending": {
                "type": "choice",
                "id": "r1",
                "choices": [{"label": "Go", "index": 1}],
                "actions": [
                    {"label": "   ", "category": "other"},
                    {"label": "Auto", "_suppress_pending_action": True},
                    {"label": "Locked", "disabled": True},
                    {"label": "Promote"},
                    {"label": "MapOff", "category": "navigation", "disabled": True},
                ],
            },
        },
    })
    assert [(r.get("label"), r.get("_scope")) for r in pr] == [
        ("Go", ("pending", "choice")),
        ("Promote", ("pending", None)),
        ("MapOff", ("pending", "navigation")),
    ]


def test_fast_marks_unseen_entries_cat_members():
    u_data = {
        "_button_categories": {"map": {"header": "MAP"}, "bag": {"header": "BAG"}},
        "buttons": [
            {"id": "other-id", "label": "Camp", "_category": "map", "index": 1},
            {"id": "m1", "label": "Camp", "_category": "map", "index": 2},
            {"id": None, "label": "Potion", "_category": "map", "index": 3},
            {"id": "has-id", "label": "Potion", "_category": "bag", "index": 4},
            {"id": None, "label": "Potion", "_category": "bag", "index": 5},
        ],
    }
    u_entries = pt.unseen_entries(
        u_data,
        [
            {"id": "m1", "display_label": "Camp", "source": "button", "category": "map"},
            {"id": None, "label": "Potion", "source": "button", "category": "bag"},
            {"id": "missing-btn", "display_label": "Potion", "source": "button", "category": "bag"},
            {"id": "act-1", "display_label": "Talk", "source": "button"},
            {"id": "dup-id", "display_label": "Dup", "source": "button"},
            {"id": "unmatched-ch", "display_label": "Stay", "source": "choice"},
            {"id": None, "display_label": "Stay", "source": "choice"},
        ],
        changed=True,
        controls=[
            "not-dict",
            {"number": 10, "id": "act-1", "label": "Different", "source": "button"},
            {"number": 11, "id": "dup-id", "label": "Dup", "source": "button"},
            {"number": 12, "id": "dup-id", "label": "Dup", "source": "button"},
            {"number": 20, "id": None, "label": "Stay", "source": "button"},
            {"number": 21, "id": None, "label": "Wrong", "source": "choice"},
            {"number": 22, "id": None, "label": "Stay", "source": "choice"},
        ],
    )
    by_cat = {e["cat"]: e for e in u_entries}
    assert by_cat["map"]["section"] == "MAP" and by_cat["map"]["members"] == [{"number": 2, "id": "m1", "label": "Camp"}]
    assert by_cat["bag"]["section"] == "BAG" and by_cat["bag"]["members"] == [{"number": 5, "id": None, "label": "Potion"}]
    assert "section" not in by_cat[None]
    assert by_cat[None]["members"] == [
        {"number": None, "id": "missing-btn", "label": "Potion"},
        {"number": 10, "id": "act-1", "label": "Talk"},
        {"number": None, "id": "dup-id", "label": "Dup"},
        {"number": None, "id": "unmatched-ch", "label": "Stay"},
        {"number": 22, "id": None, "label": "Stay"},
    ]

    # unseen_entries with surface.screen_choices=True maps screen-choice interaction to choice control number!
    sc_u_entries = pt.unseen_entries(
        {"_pending_raw": {"_screen_choices": True}},
        [{"id": None, "source": "button", "type": "choice", "category": "choices", "display_label": "OptA", "label": "OptA", "action_names": ["Return"]}],
        changed=False,
        controls=[
            {"number": 1, "source": "choice", "label": "OptA"},
            {"number": 2, "source": "button", "label": "OtherBtn"},
        ],
    )
    assert sc_u_entries == [{"cat": None, "changed": False, "members": [{"number": 1, "id": None, "label": "OptA"}]}]


def test_fast_row_same_screen_holder():
    assert pt.row_section("bad") is None
    assert pt.row_section({"source": "choice", "category": "other"}) is None
    assert pt.row_section({"_request_only": True, "category": "other"}) is None
    assert pt.row_section({"source": "button", "category": "map"}) == "map"

    assert pt.same_row({"id": "a", "label": "X"}, {"id": "a", "label": "Y"}) is True
    assert pt.same_row({"id": "a", "label": "X"}, {"id": "b", "label": "X"}) is False
    assert pt.same_row({"id": "a", "label": "X"}, {"id": None, "label": "X"}) is False
    assert pt.same_row({"id": None, "label": "X"}, {"id": "a", "label": "X"}) is False
    assert pt.same_row({"label": "Go", "_cat": "map"}, {"display_label": "Go", "_cat": "map"}) is True
    assert pt.same_row({"display_label": "Go", "_cat": "map"}, {"label": "Stay", "_cat": "map"}) is False
    assert pt.same_row({"label": "Go", "_cat": "map"}, {"label": "Go", "_cat": "bag"}) is False

    assert pt.screen_holder("not-dict") == "not-dict"
    nested = {"buttons": "1: Go", "_data": {"buttons": []}}
    assert pt.screen_holder({"wait": nested}) is nested
    assert pt.screen_holder({"buttons": "top", "wait": nested}) is not nested
    assert pt.screen_holder({"pending": "1: Pick", "wait": nested}) is not nested


def test_fast_row_printed_as_choice_button_request_only_screen_cho():
    # printed_as: choice vs button, _request_only, _screen_choice (id-less vs id-bearing), one-sided id, pending vs buttons _scope!
    ch = {"source": "choice", "display_label": "Yes", "id": "c1"}
    req_ch = {"source": "choice", "display_label": "Yes", "id": "1", "_request_only": True}
    btn_map = {"source": "button", "display_label": "Camp", "category": "map"}
    assert pt.printed_as(ch, {"source": "choice", "label": "Yes", "_scope": ("pending", "choice")}) is True
    assert pt.printed_as(ch, {"source": "choice", "label": "No", "_scope": ("pending", "choice")}) is False
    assert pt.printed_as(req_ch, {"source": "choice", "id": "other", "label": "Yes"}) is True
    assert pt.printed_as(ch, {"source": "button", "label": "Yes", "_scope": ("buttons", "map")}) is False
    assert pt.printed_as(btn_map, {"source": "choice", "label": "Camp"}) is False
    assert pt.printed_as({"id": "b1", "source": "button", "display_label": "Camp"}, {"id": "b1", "label": "Other"}) is True
    assert pt.printed_as({"id": "b1", "source": "button", "display_label": "Camp"}, {"id": "b2", "label": "Camp"}) is False
    assert pt.printed_as({"id": "b1", "source": "button", "display_label": "Camp"}, {"id": None, "label": "Camp"}) is False
    assert pt.printed_as({"id": None, "source": "button", "display_label": "Camp"}, {"id": "b1", "label": "Camp"}) is False
    assert pt.printed_as(btn_map, {"label": "Camp", "_scope": ("buttons", "map")}) is True
    assert pt.printed_as(btn_map, {"label": "Camp", "_scope": ("buttons", "bag")}) is False
    assert pt.printed_as(btn_map, {"label": "Camp", "_scope": ("pending", "bag")}) is True
    assert pt.printed_as(btn_map, {"label": "Other", "_scope": ("buttons", "map")}) is False
    scr_ch = {"source": "button", "type": "choice", "category": "choices", "display_label": "Opt", "action_names": ["Return"]}
    scr_ch_id = dict(scr_ch, id="sc-id")
    assert pt.printed_as(scr_ch, {"_screen_choice": True, "label": "Opt"}) is True
    assert pt.printed_as(scr_ch_id, {"_screen_choice": True, "id": "sc-id", "label": "Diff"}) is True
    assert pt.printed_as(scr_ch_id, {"_screen_choice": True, "id": "other-id", "label": "Opt"}) is False
    assert pt.printed_as(scr_ch_id, {"_screen_choice": True, "id": None, "label": "Opt"}) is False
    assert pt.printed_as(btn_map, {"_screen_choice": True, "label": "Camp"}) is False

    # is_shown_row & interaction_of & canonical_interaction & shown_target_current & retry_number
    assert pt.is_shown_row({"id": "a", "label": "A"}, ["bad", {"id": "b", "label": "A"}, {"id": "a", "label": "X"}]) is True
    assert pt.is_shown_row({"id": "a", "label": "A"}, [{"id": None, "label": "A"}]) is False
    assert pt.is_shown_row({"id": None, "label": "A"}, [{"id": "a", "label": "A"}]) is False
    assert pt.is_shown_row({"id": None, "display_label": "A"}, [{"id": None, "label": "B"}]) is False
    assert pt.is_shown_row({"id": None, "display_label": "A"}, [{"id": None, "label": "B"}, {"id": None, "label": "A"}]) is True
    assert pt.is_shown_row(btn_map, [{"label": "Camp", "_scope": ("buttons", "bag")}, {"label": "Camp", "_scope": ("buttons", "map")}]) is True

    i1 = {"id": "b1", "source": "button", "display_label": "Camp", "category": "map"}
    i2 = {"id": None, "source": "button", "display_label": "Rest", "category": "map"}
    i3 = {"id": None, "source": "choice", "display_label": "Yes"}
    assert pt.interaction_of({"id": "b1"}, ["bad", i1]) is i1
    assert pt.interaction_of({"id": "b1"}, [i1, dict(i1)]) is None
    assert pt.interaction_of({"label": "Rest", "category": "map"}, [i2]) is i2
    assert pt.interaction_of({"label": "Rest", "category": "bag"}, [i2]) is None
    assert pt.interaction_of({"source": "choice", "label": "Yes"}, [i3]) is i3
    assert pt.interaction_of({"_screen_choice": True, "label": "Opt"}, ["bad", scr_ch]) is scr_ch

    # canonical_interaction sorts nested dict keys deterministically
    ci = dict(pt.canonical_interaction({"id": "v", "action_strs": [{"z": 1, "a": 2}]}))
    assert ci["action_strs"] == '[{"a": 2, "z": 1}]'

    d_base = _table()["decision"]
    req_only_row = {"id": "1", "display_label": "Pick", "_request_only": True}
    d_req = dict(d_base, target_occurrences={decision_target_key(req_only_row): 1})
    assert pt.shown_target_current("not-dict", d_req, req_only_row) is False
    assert pt.shown_target_current(d_req, dict(d_req, request_id="r2"), req_only_row) is False
    assert pt.shown_target_current(d_req, dict(d_req), req_only_row) is True

    # retry_number: rejects bool number=True, handles resolved=None cleanly when no label matches
    t_bool = {"controls": [{"number": True, "label": "Alpha"}, {"number": 2, "id": "a", "label": "Alpha", "source": "button"}]}
    assert pt.retry_number("Alpha", "label", t_bool) == 2
    assert pt.retry_number("Missing", "label", t_bool, resolved=None) is None
    assert pt.retry_number("Al", "label", {"controls": [{"number": True, "id": "a", "label": "Alpha"}]}, resolved={"id": "a", "display_label": "Alpha", "source": "button"}) is None


def test_fast_row_closed_member():
    closed = [
        "bad-entry",
        {"cat": "bag", "section": "BAG", "members": [
            "bad-member",
            {"number": 4, "id": None, "label": "Potion"},
            {"number": 5, "id": "key-1", "label": "Key"},
        ]},
    ]
    assert pt.closed_member(closed, number=4)["section"] == "BAG"
    assert pt.closed_member(closed, identity="key-1")["section"] == "BAG"
    assert pt.closed_member(closed, identity=None) is None
    assert pt.closed_member(closed, label="Key") is None
    assert pt.closed_member(closed, label="Potion", section="bag")["section"] == "BAG"
    assert pt.closed_member(closed, label="Potion", section="map") is None


def test_fast_sections_folded_delivered_none_tests_independently():
    r1 = {"id": "a", "display_label": "Alpha", "source": "button", "type": "other", "binding_revision": 1}
    r2 = {"id": "b", "display_label": "Beta", "source": "button", "type": "other", "binding_revision": 1}
    req_r = {"id": "1", "display_label": "Yes", "source": "choice", "_request_only": True}
    c1 = {"number": 1, "id": "a", "label": "Alpha", "source": "button", "section": "buttons"}
    c2 = {"number": 2, "id": "b", "label": "Beta", "source": "button", "section": "buttons"}

    # Folded ONLY (delivered=None): tests L1103-1104 & L1115 independently of narrowed!
    shown_only_folded = _table(
        interactions=["bad", req_r, r1, r2],
        controls=["bad", c1],
        closed_sections=[
            "bad",
            {"cat": "empty", "members": None},
            {"cat": "list", "members": ["bad", {"number": None}, {"number": True}, {"number": 2, "id": "b", "label": "Beta"}]},
        ],
        delivered=None,
    )
    frozen_full = _table(interactions=[r1, r2], controls=[c1, c2])
    assert pt.tables_equivalent(shown_only_folded, frozen_full, 1) is True
    # Control-only mismatch vs interaction-only mismatch (kills L1123 Or -> And)
    assert pt.tables_equivalent(_table(interactions=[r1], controls=[c1]), _table(interactions=[r1], controls=[dict(c1, label="Diff")]), 1) is False
    assert pt.tables_equivalent(_table(interactions=[r1], controls=[c1]), _table(interactions=[dict(r1, binding_revision=9)], controls=[c1]), 1) is False

    # Narrowed ONLY (closed_sections=None): tests L1116 & L1121 independently of folded!
    shown_only_narrowed = _table(
        interactions=[r1],
        controls=[c1],
        closed_sections=None,
        delivered=[decision_target_key(r1)],
    )
    assert pt.tables_equivalent(shown_only_narrowed, frozen_full, 1) is True

    # Selected row with id=None does NOT accidentally match an id=None interaction, and swapped control->interaction ids fail!
    c_idless = {"number": 1, "id": None, "label": "Yes", "source": "choice", "section": "pending"}
    t_idless_a = _table(controls=["bad", c_idless], interactions=["bad", {"id": None, "display_label": "Same", "source": "button", "binding_revision": 1}])
    t_idless_b = _table(controls=[c_idless], interactions=[{"id": None, "display_label": "Same", "source": "button", "binding_revision": 1}])
    assert pt.tables_equivalent(t_idless_a, t_idless_b, 1) is True
    assert pt.tables_equivalent(
        _table(controls=[c_idless], interactions=[{"id": None, "display_label": "Same", "source": "button"}]),
        _table(controls=[c_idless], interactions=[{"id": None, "display_label": "Same", "source": "button", "binding_revision": 2}]),
        1,
    ) is False
    # Swapped control ids with identical ordered controls() and interactions() caught ONLY by selected(1)'s target lookup!
    assert pt.tables_equivalent(
        _table(interactions=[r1, r2], controls=[c1, c2]),
        _table(interactions=[r1, r2], controls=[dict(c1, id="b"), dict(c2, id="a")]),
        1,
    ) is False


def test_fast_sections_ghost_empty_category_shown_cat():
    # 2. sections_table:
    # - same=True with TWO id-less same-label buttons across categories + compact nav (display_index=None)
    #   + ghost empty category in `shown` + `cat=None` entries in `closed_sections` + new unseen row + `_footer` stripping!
    idless_state = _state_with_decision({
        "status": "running",
        "pending_request": None,
        "game_state": {
            "button_categories": {
                "cat_a": {"header": "ALPHA"},
                "cat_b": {"header": "BETA", "collapse": "closed"},
            },
            "screen_buttons": [
                {"label": "Save", "screen": "quick_menu", "_category": "navigation", "actions": ["ShowMenu"]},
                {"label": "Inspect", "screen": "s_a", "_category": "cat_a", "actions": ["Jump('a1')"]},
                {"label": "Inspect", "screen": "s_b", "_category": "cat_b", "actions": ["Jump('b1')"]},
            ],
            "interactions": [
                {"id": None, "source": "button", "type": "nav", "category": "navigation", "display_label": "Save", "label": "Save", "screen": "quick_menu", "action_names": ["ShowMenu"], "action_strs": ["ShowMenu()"]},
                {"id": None, "source": "button", "type": "other", "category": "cat_a", "display_label": "Inspect", "label": "Inspect", "screen": "s_a", "action_names": ["Jump"], "action_strs": ["Jump('a1')"]},
                {"id": None, "source": "button", "type": "other", "category": "cat_b", "display_label": "Inspect", "label": "Inspect", "screen": "s_b", "action_names": ["Jump"], "action_strs": ["Jump('b1')"]},
            ],
        },
    })
    ictx = tree_session(idless_state)
    ictx.client.state = lambda: copy.deepcopy(idless_state)
    handlers.handle_tool(ictx, "state", {})
    # Inject cat=None changed & non-changed entries + non-dict sentinels into presented.closed_sections
    ictx.client.presented_decision["closed_sections"].extend([
        "not-dict",
        {"cat": None, "changed": False, "members": None},
        {"cat": None, "changed": True, "members": ["not-dict", {"number": 99, "id": None, "label": "GhostChoice"}]},
    ])
    with private_read(ictx.client):
        fresh_i = handlers.handle_state(ictx, {"brief": False})
    fresh_i["_footer"] = "strip-me"
    fresh_i["public_drop"] = "strip-me"
    # Add a brand-new live interaction row on the same decision surface so `new` is populated with changed=False!
    new_row = {"id": "brand-new", "source": "button", "type": "other", "category": "cat_a",
               "display_label": "Bonus", "label": "Bonus", "screen": "s_a", "action_names": ["Jump"]}
    fresh_i["_data"]["_decision_interactions"] = list(fresh_i["_data"].get("_decision_interactions") or fresh_i["_data"]["_interactions"]) + [new_row]
    st_idless = pt.sections_table(
        ictx,
        fresh_i,
        {"cat_a": [1], "ghost_empty": []},
        [{"cat": "cat_b", "section": "BETA", "header": "BETA", "members": None}],
    )
    assert st_idless is not None
    assert "_footer" not in st_idless and "public_drop" not in st_idless
    assert [c["number"] for c in st_idless["controls"]] == [1]  # cat_a 1 stands; folded cat_b 2 excluded!
    assert any(e.get("changed") is False and any(m.get("id") == "brand-new" for m in e.get("members") or ())
               for e in st_idless["_closed_sections"])

    # - same=True with request-pinned choice (`_request_only` -> no interaction evidence in live_rows or earlier, stands via L912)!
    req_pin_state = _state_with_decision({
        "status": "running",
        "pending_request": {"type": "choice_request", "id": "menu-pin", "choices": ["Enter", "Leave"]},
        "game_state": {
            "choices": ["Enter", "Leave"],
            "interactions": [],
            "screen_buttons": [{"label": "Map", "id": "map-row", "screen": "map", "_category": "other", "actions": ["Show"]}],
        },
    })
    p_ctx = tree_session(req_pin_state)
    p_ctx.client.state = lambda: copy.deepcopy(req_pin_state)
    handlers.handle_tool(p_ctx, "state", {})
    with private_read(p_ctx.client):
        fresh_pin = handlers.handle_state(p_ctx, {"brief": False})
    st_pin = pt.sections_table(p_ctx, fresh_pin, {"other": [3]}, [])
    assert [c["number"] for c in st_pin["controls"]] == [1, 2, 3]
    assert len(st_pin["_delivered_request_keys"]) == 2


def test_fast_sections_screen_choice_ensures_stands_drops_choice():
    # - same=True on an unnamed screen-choice surface where Choice 2 was NOT delivered (rebound/new):
    #   `_screen_choice=True` ensures `stands` drops Choice 2 instead of mistaking it for a request-pinned choice!
    raw_sc2 = _state_with_decision({
        "status": "running",
        "pending_request": None,
        "game_state": {
            "screen_buttons": [
                {"label": "North", "screen": "sc", "_category": "choices", "actions": ["ChoiceReturn"]},
                {"label": "South", "screen": "sc", "_category": "choices", "actions": ["ChoiceReturn"]},
                {"id": "map1", "label": "Map", "screen": "hud", "_category": "other", "actions": ["Show"]},
            ],
            "interactions": [
                {"id": None, "source": "button", "type": "choice", "category": "choices", "display_label": "North", "label": "North", "screen": "sc", "action_names": ["ChoiceReturn"], "action_strs": ["Return('N')"], "binding_revision": 1},
                {"id": None, "source": "button", "type": "choice", "category": "choices", "display_label": "South", "label": "South", "screen": "sc", "action_names": ["ChoiceReturn"], "action_strs": ["Return('S')"], "binding_revision": 1},
                {"id": "map1", "source": "button", "type": "other", "category": "other", "display_label": "Map", "label": "Map", "screen": "hud", "action_names": ["Show"], "action_strs": ["Show('map')"], "binding_revision": 1},
            ],
        },
    })
    sc2_ctx = tree_session(raw_sc2)
    sc2_ctx.client.state = lambda: copy.deepcopy(raw_sc2)
    handlers.handle_tool(sc2_ctx, "state", {})
    # Remove "South" from earlier delivered interactions so only "North" was delivered!
    sc2_ctx.client.presented_decision["interactions"] = [
        r for r in sc2_ctx.client.presented_decision["interactions"] if r.get("display_label") != "South"
    ]
    with private_read(sc2_ctx.client):
        fresh_sc2 = handlers.handle_state(sc2_ctx, {"brief": False})
    st_sc2 = pt.sections_table(sc2_ctx, fresh_sc2, {"other": [3]}, [])
    assert [c["number"] for c in st_sc2["controls"]] == [1, 3]  # South (#2) dropped!

    # - Rebind already-shown row + earlier_changed idempotence
    from host_spec_helpers import rebound_section_state as rebound
    from host_spec_helpers import tree_act, revised, tree_sections

    ctx_reb = tree_session(chooser())
    first_rev = revised(1, "numbered")
    ctx_reb.client.state = lambda: first_rev
    handlers.handle_tool(ctx_reb, "state", {})
    second_rev = rebound(first_rev, revised(2, "numbered"), "same")
    ctx_reb.client.state = lambda: second_rev
    tree_sections(ctx_reb, show="OTHER")
    tree_sections(ctx_reb, show="OTHER")
    assert any(entry.get("changed") for entry in ctx_reb.client.presented_decision["closed_sections"])
    assert tree_act(ctx_reb, "1")["reason"] == "section_changed"

    # - same=False moved-on screen:
    #   (a) pending choice menu -> None
    #   (b) no pending text, but non-button control row -> None (kills L935 Or -> And!)
    #   (c) button-only moved-on screen with cat=None unshown entry, _request_only row, and extra unlisted live row!
    moved_with_menu = chooser("Lore", list_collapse="closed")
    moved_with_menu["pending_request"] = {"type": "choice", "id": "m9", "choices": ["A", "B"]}
    ctx_menu = tree_session(moved_with_menu)
    ctx_menu.client.presented_decision = None
    with private_read(ctx_menu.client):
        fresh_menu = handlers.handle_state(ctx_menu, {"brief": False})
    shown_m = sec.show_sections(ctx_menu.client, fresh_menu, {"show": ["LIST"]}, "text")
    assert pt.sections_table(ctx_menu, fresh_menu, shown_m["_sections_shown"], shown_m["_sections_unshown"]) is None


def test_fast_sections_non_button_controls_pending_absent():
    ctx_btn_only = tree_session(chooser("Lore", list_collapse="closed"))
    ctx_btn_only.client.presented_decision = None
    with private_read(ctx_btn_only.client):
        fresh_btn = handlers.handle_state(ctx_btn_only, {"brief": False})
    shown_b = sec.show_sections(ctx_btn_only, fresh_btn, {"show": ["LIST"]}, "text")
    # Non-button row in controls when pending is absent -> None!
    fresh_non_btn = dict(fresh_btn, pending="1: Ghost", controls=[{"number": 1, "section": "pending", "label": "Ghost"}])
    fresh_non_btn.pop("pending")
    fresh_non_btn["pending_section_flag"] = True
    # Use `controls` with a valid non-"buttons" section whose key is truthy on `fresh`!
    fresh_bad_ctrl = dict(fresh_btn, extra_sec="yes", controls=[{"number": 1, "section": "extra_sec", "label": "Ghost"}])
    assert pt.sections_table(ctx_btn_only, fresh_bad_ctrl, shown_b["_sections_shown"], shown_b["_sections_unshown"]) is None

    # Moved-on button-only screen with _request_only row (ignored), extra unlisted live row (changed=False), and cat=None unshown entry!
    fresh_moved_extra = copy.deepcopy(fresh_btn)
    fresh_moved_extra["_data"]["_decision_interactions"] = list(fresh_moved_extra["_data"]["_interactions"]) + [
        {"id": "req-ignore", "display_label": "SkipMe", "source": "choice", "_request_only": True},
        {"id": "unlisted-live", "display_label": "Unlisted", "source": "button"},
    ]
    unshown_plus = list(shown_b["_sections_unshown"]) + [{"cat": None, "members": None}]
    st_moved_btn = pt.sections_table(ctx_btn_only, fresh_moved_extra, shown_b["_sections_shown"], unshown_plus)
    assert st_moved_btn is not None
    assert all(c["section"] == "buttons" and c["number"] in shown_b["_sections_shown"]["demo_list"] for c in st_moved_btn["controls"])
    assert any(e.get("changed") is False and any(m.get("id") == "unlisted-live" for m in e.get("members") or ())
               for e in st_moved_btn["_closed_sections"])
    assert not any(any(m.get("id") == "req-ignore" for m in e.get("members") or ())
                   for e in st_moved_btn["_closed_sections"])


def test_fast_sections_binding_none_decision_mismatch_choice(monkeypatch):
    # 3. retry_rebind: exact handle_state args, non-dict fresh, error, unread_story,
    #    binding=None vs decision mismatch, choice request_id pinning (controls & _request_only interactions, same vs changed)!
    rctx = tree_session(chooser(list_collapse="open"))
    handlers.handle_tool(rctx, "state", {})
    shown_tbl = copy.deepcopy(rctx.client.presented_decision)
    assert pt.retry_rebind(rctx, 999.0, None, 1) is None
    assert pt.retry_rebind(rctx, 999.0, {}, 1) is None

    seen_state_params = []
    real_handle_state = handlers.handle_state
    monkeypatch.setattr(handlers, "handle_state", lambda c, p: (seen_state_params.append(dict(p)) or real_handle_state(c, p)))
    rebound_ok = pt.retry_rebind(rctx, 777.0, shown_tbl, 1)
    assert rebound_ok is not None and rebound_ok["controls"] == shown_tbl["controls"]
    assert seen_state_params[-1] == {"brief": False, "_suppress_details": True, "_result_deadline": 777.0}
    monkeypatch.undo()

    # Choice-bearing table: succeeds when request_id matches, rejected when request_id changes (via controls OR _request_only interaction)!
    choice_state = chooser(list_collapse="open")
    choice_state["pending_request"] = {"type": "choice_request", "id": "req-A", "choices": ["Stay", "Go"]}
    cctx = tree_session(choice_state)
    handlers.handle_tool(cctx, "state", {})
    shown_choice_tbl = copy.deepcopy(cctx.client.presented_decision)
    assert pt.retry_rebind(cctx, 999.0, shown_choice_tbl, 1) is not None

    # Same button occurrences & identity, only request_id changed -> rejected both for choice in controls and _request_only in interactions!
    fresh_req_b = handlers.handle_state(cctx, {"brief": False})
    from vnflight.presentation import presentation_decision
    presentation_decision(fresh_req_b["_data"])["request_id"] = "req-B"
    monkeypatch.setattr(handlers, "handle_state", lambda *a, **k: fresh_req_b)
    assert pt.retry_rebind(cctx, 999.0, shown_choice_tbl, 3) is None
    shown_req_only_inter = dict(
        shown_tbl,
        decision=dict(shown_tbl["decision"], request_id="req-A"),
        interactions=list(shown_tbl["interactions"]) + [{"id": "1", "display_label": "Stay", "_request_only": True}],
    )
    fresh_btn_req_b = real_handle_state(rctx, {"brief": False})
    presentation_decision(fresh_btn_req_b["_data"])["request_id"] = "req-B"
    monkeypatch.setattr(handlers, "handle_state", lambda *a, **k: fresh_btn_req_b)
    assert pt.retry_rebind(rctx, 999.0, shown_req_only_inter, 1) is None

    # binding=None with valid decision -> None; non-dict fresh -> None; error / unread_story / exception -> None
    fresh_no_bind = {"_data": copy.deepcopy(fresh_btn_req_b["_data"])}
    presentation_decision(fresh_no_bind["_data"])["request_id"] = shown_tbl["decision"].get("request_id")
    monkeypatch.setattr(handlers, "handle_state", lambda *a, **k: fresh_no_bind)
    assert pt.retry_rebind(rctx, 999.0, shown_tbl, 1) is None

    for bad_fresh in ("not-dict", {"error": "down"}, {"unread_story": True}):
        monkeypatch.setattr(handlers, "handle_state", lambda *a, _f=bad_fresh, **k: _f)
        assert pt.retry_rebind(rctx, 999.0, shown_tbl, 1) is None
    monkeypatch.setattr(handlers, "handle_state", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("io")))
    assert pt.retry_rebind(rctx, 999.0, shown_tbl, 1) is None
