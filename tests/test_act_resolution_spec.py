"""Contract specification and state-machine tests for ``vnflight.act_resolution``.

Covers pure zero-callback selector preflight, numeric/label/drag resolution,
staleness fences, modal-panel refusals, and numeric binding decisions with
zero ``time.sleep`` calls and zero sockets.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from vnflight import act_resolution as ar
from vnflight import format as fmt_mod
from vnflight.action_surface import interaction_fingerprint
from vnflight.decision import decision_target_key
from vnflight.presentation import set_presentation
from vnflight.presented_table import PresentedTable


from host_spec_helpers import (
    _parse_initial,
    _validate_pre_act,
    _detect_start,
    _resolve_drag,
    _resolve_numeric,
    _resolve_label,
    _decide_binding,
)

# ---------------------------------------------------------------------------
# AR1: Parameter coercion, target mode validation & sameness helpers
# ---------------------------------------------------------------------------


def test_ar1_coerce_bool_and_target_mode_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ar._coerce_bool(None, True) is True
    assert ar._coerce_bool(None, False) is False
    assert ar._coerce_bool(True, False) is True
    assert ar._coerce_bool(False, True) is False
    for falsy in ("false", " FALSE ", "0", "no", "off", "", "   "):
        assert ar._coerce_bool(falsy, True) is False
    for truthy in ("true", "1", "yes", "on", "anything"):
        assert ar._coerce_bool(truthy, False) is True
    assert ar._coerce_bool(1, False) is True
    assert ar._coerce_bool(0, True) is False

    assert ar._act_target_mode({}) == "auto"
    assert ar._act_target_mode({"by": "auto"}) == "auto"
    assert ar._act_target_mode({"by": "number"}) == "number"
    assert ar._act_target_mode({"by": "label"}) == "label"
    assert ar._act_target_mode({"by": "bogus"}) == "auto"

    for bad_nonce in (None, 123, "", "   "):
        err = ar._act_target_mode_error({"action_nonce": bad_nonce, "target": "1"})
        assert err is not None and err["reason"] == "invalid_arguments"
        assert err["accepted"] is False and err["submission_attempted"] is False

    bad_by = ar._act_target_mode_error({"by": "bogus", "target": "1"})
    assert bad_by is not None and bad_by["reason"] == "invalid_argument"
    for ok_by in (None, "", "auto", "label"):
        assert ar._act_target_mode_error({"by": ok_by, "target": "Go", "action_nonce": "n1"}) is None

    assert ar._act_target_mode_error({"by": "number", "target": 2}) is None
    assert ar._act_target_mode_error({"by": "number", "target": " 12 "}) is None
    for bad_num in (True, False, None, "Go", "1a", "\u0661"):
        err_n = ar._act_target_mode_error({"by": "number", "target": bad_num})
        assert err_n is not None and err_n["reason"] == "invalid_target"

    err_drag = ar._act_target_mode_error(
        {"by": "number", "source": "1", "drop_target": "SlotA"},
        target_keys=("source", "drop_target"),
    )
    assert err_drag is not None and err_drag["reason"] == "invalid_target"

    monkeypatch.delenv("VNFLIGHT_ACT_SAMENESS", raising=False)
    assert ar._act_sameness() == "seen"
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", " RAW ")
    assert ar._act_sameness() == "raw"
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", "custom")
    assert ar._act_sameness() == "seen"


def test_ar1_numbered_screen_choice_and_buttons_beside(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ar._numbered_screen_choice({"_pending_raw": {"_screen_choices": True}}, {"source": "choice"}) is True
    assert ar._numbered_screen_choice({"_pending_raw": {"_screen_choices": False}}, {"source": "choice"}) is False
    assert ar._numbered_screen_choice({"_pending_raw": {"_screen_choices": True}}, {"source": "button"}) is False

    assert ar._numbered_buttons_beside({"buttons": []}) is False
    assert ar._numbered_buttons_beside(
        {"buttons": [{"label": "Buy", "screen": "shop", "_category": "shop"}]}
    ) is True

    monkeypatch.setattr(
        ar, "numbered_button_count", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert ar._numbered_buttons_beside({}) is True


# ---------------------------------------------------------------------------
# AR2: Pending choice candidate deduplication & numbered choice comparison
# ---------------------------------------------------------------------------


def test_ar2_choice_candidates_and_numbered_choices_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ar._choice_candidate_key("Plain") == ("Plain", "", "")
    assert ar._choice_candidate_key({"caption": "Cap", "annotation": "ann", "id": "c1"}) == (
        "Cap",
        "ann",
        "c1",
    )
    items: list[Any] = []
    seen: dict[tuple[str, str, str], int] = {}
    ar._add_choice_candidate(items, seen, {"label": ""})
    assert items == []
    ar._add_choice_candidate(items, seen, "Ask")
    ar._add_choice_candidate(items, seen, "Ask")
    assert items == ["Ask"]
    # Richer alias/id entry upgrades plain entry in place; subsequent plain entry is ignored.
    rich = {"label": "Ask", "annotation": "[friendly]", "id": "c-ask"}
    ar._add_choice_candidate(items, seen, rich)
    assert items == [rich]
    ar._add_choice_candidate(items, seen, "Ask")
    assert items == [rich]

    state = {
        "pending_request": {
            "full_items": [
                "skip-str",
                {"label": "Cap", "is_caption": True},
                {"label": "Dis", "disabled": True},
                {"label": "Leave"},
            ],
            "choices": [
                {"label": "Cap2", "caption": True},
                {"label": "Leave", "annotation": "now"},
                "Stay",
            ],
        },
        "game_state": {
            "interactions": [
                "bad",
                {"type": "button", "display_label": "Bag"},
                {"type": "choice", "display_label": "DisabledOpt", "disabled": True},
                {"type": "choice", "display_label": ""},
                {"type": "choice", "display_label": "Stay", "id": "i-stay", "index": 2, "annotation": "quiet"},
            ]
        },
    }
    collected = ar._pending_choice_items(state)
    labels = [c["label"] if isinstance(c, dict) else c for c in collected]
    assert labels == ["Leave", "Stay"]
    assert collected[0]["annotation"] == "now"
    assert collected[1]["id"] == "i-stay" and collected[1]["index"] == 2

    monkeypatch.setattr(
        ar, "build_state_data", lambda _s: (_ for _ in ()).throw(ValueError("bad state"))
    )
    assert len(ar._pending_choice_items(state)) == 2

    raw_choices = [
        {"label": "Prompt", "is_caption": True},
        {"label": "Locked", "is_disabled": True},
        {"label": "  North  "},
        "South",
    ]
    assert ar._numbered_choice_labels(raw_choices) == ["north", "south"]
    assert ar._numbered_choices_unchanged([], {"_data": {"pending": {"choices": ["North"]}}}) is False
    rendered = {"_data": {"pending": {"choices": [{"label": "North"}, {"label": "South"}]}}}
    assert ar._numbered_choices_unchanged(raw_choices, rendered) is True
    assert ar._numbered_choices_unchanged(raw_choices, {"_data": {"pending": {"choices": ["North"]}}}) is False


# ---------------------------------------------------------------------------
# AR3: Modal overlay & hidden-menu refusals
# ---------------------------------------------------------------------------


def test_ar3_modal_overlay_and_hidden_choice_refusals() -> None:
    msg_panel = ar._hidden_behind_panel_refusal_text("North", "Inventory", game_menu=False)
    assert "'North' is hidden behind Inventory" in msg_panel and "CLOSE" in msg_panel
    msg_gm = ar._hidden_behind_panel_refusal_text(None, "Preferences", game_menu=True)
    assert "the underlying menu is hidden behind Preferences" in msg_gm and "Return" in msg_gm

    assert ar._modal_overlay_hidden_label_refusal("North", None) is None
    assert ar._modal_overlay_hidden_label_refusal("   ", {"_data": {}}) is None
    assert ar._hidden_choice_labels(None) == set()
    assert ar._hidden_choice_labels({"_data": {}}) == set()

    rendered_panel = {
        "_data": {
            "buttons": [{"label": "CLOSE"}],
            "_hidden_menu": {"panel": "Bag", "labels": ["Go North", "Camp Here"]},
            "_modal_overlay_screens": ["bag_modal"],
            "_modal_overlay_panel": "Bag",
        }
    }
    assert ar._hidden_choice_labels(rendered_panel) == {"go north", "camp here"}
    # Visible button on the panel itself is never refused as hidden.
    assert ar._modal_overlay_hidden_label_refusal("close", rendered_panel) is None
    # Exact hidden menu label is refused immediately even before unresolved=True.
    ref_exact = ar._modal_overlay_hidden_label_refusal("Go North", rendered_panel)
    assert ref_exact is not None and ref_exact["reason"] == "target_hidden_by_panel"
    assert ref_exact["_modal_overlay_hides_target"] is True

    # Partial match on hidden label fires only when unresolved=True.
    assert ar._modal_overlay_hidden_label_refusal("North", rendered_panel, unresolved=False) is None
    ref_partial = ar._modal_overlay_hidden_label_refusal("North", rendered_panel, unresolved=True)
    assert ref_partial is not None and ref_partial["reason"] == "target_hidden_by_panel"

    # Game-menu suspension switches recovery wording.
    gm_panel = {
        "_data": {
            "_hidden_menu": {"panel": "Save", "labels": ["Continue"]},
            "_lifecycle": {"suspended_game_menu_pending": True},
        }
    }
    ref_gm = ar._modal_overlay_hidden_label_refusal("Continue", gm_panel)
    assert ref_gm is not None and "Return" in ref_gm["error"]

    # Unresolved target against a modal overlay screen without matching hidden menu labels.
    modal_only = {"_data": {"_modal_overlay_screens": ["codex"], "_modal_overlay_panel": "Codex"}}
    assert ar._modal_overlay_hidden_label_refusal("Unknown", modal_only, unresolved=False) is None
    ref_modal = ar._modal_overlay_hidden_label_refusal("Unknown", modal_only, unresolved=True)
    assert ref_modal is not None and ref_modal["reason"] == "target_not_visible"
    assert "Codex" in ref_modal["error"]


# ---------------------------------------------------------------------------
# AR4: Ambiguity descriptions & pre-act visibility predicates
# ---------------------------------------------------------------------------


def test_ar4_ambiguity_formatting_and_visibility_checks() -> None:
    long_lbl = "A" * 70
    desc_long = ar._ambiguous_act_candidate_desc({"display_label": long_lbl, "id": "btn-long"})
    assert "..." in desc_long and "(id btn-long)" in desc_long

    controls = [
        "skip",
        {"number": "bad", "source": "choice", "label": "Inspect"},
        {"number": 1, "source": "choice", "label": "Inspect"},
        {"number": 2, "source": "button", "id": "b-insp", "label": "Inspect"},
    ]
    assert ar._ambiguous_act_candidate_desc(
        {"type": "choice", "display_label": "Inspect"}, controls
    ) == '1: "Inspect"'
    assert ar._ambiguous_act_candidate_desc(
        {"source": "button", "id": "b-insp", "display_label": "Inspect"}, controls
    ) == '2: "Inspect"'
    assert ar._ambiguous_act_candidate_desc({"display_label": "Plain"}, controls) == '"Plain"'

    amb = ar._ambiguous_act_target_refusal(
        "Inspect",
        [{"type": "choice", "display_label": "Inspect"}, {"source": "button", "id": "b-insp", "display_label": "Inspect"}],
        controls,
    )
    assert amb["reason"] == "ambiguous_target" and amb["_ambiguous_act_target"] is True
    assert '1: "Inspect"; 2: "Inspect"' in amb["error"]

    assert ar._nothing_actionable_before_act(None) is False
    assert ar._nothing_actionable_before_act({"_data": "bad"}) is False
    assert ar._nothing_actionable_before_act({"_data": {}}) is True
    assert ar._nothing_actionable_before_act({"_data": {"pending": {"choices": ["A"]}}}) is False
    assert ar._nothing_actionable_before_act({"_data": {"buttons": [{"label": "Map"}]}}) is False

    assert ar._target_looks_like_auto_continue("[continue]") is True
    assert ar._target_looks_like_auto_continue("[]") is False
    assert ar._target_looks_like_auto_continue("Continue") is False

    rendered = {"_data": {"pending": {"choices": ["Open Door"]}, "buttons": [{"label": "Journal"}]}}
    assert ar._target_was_visible_before_act("", rendered) is False
    assert ar._target_was_visible_before_act("2", rendered) is True
    assert ar._target_was_visible_before_act("Journal", rendered) is True
    assert ar._target_was_visible_before_act("Missing", rendered) is False

    snap = {
        "request": {"choices": [{"label": "Open Door"}]},
        "screen": {"buttons": [{"display_label": "Journal"}, {"text": "Codex"}], "bad": "skip"},
    }
    assert ar._target_was_visible_in_snapshot("", snap) is False
    assert ar._target_was_visible_in_snapshot("1", snap) is False
    assert ar._target_was_visible_in_snapshot("Journal", None) is False
    assert ar._target_was_visible_in_snapshot("Codex", snap) is True
    assert ar._target_was_visible_in_snapshot("Absent", snap) is False


# ---------------------------------------------------------------------------
# AR5: Disabled-options state, index label lookup & control operation refusals
# ---------------------------------------------------------------------------


def test_ar5_disabled_options_index_lookup_and_operation_refusals() -> None:
    assert "no other control" in ar._all_options_disabled_hint("none")
    assert "other controls shown" in ar._all_options_disabled_hint("other")

    assert ar._disabled_options_state({"_data": {"pending": {"type": "input"}}}) is None
    assert ar._disabled_options_state(
        {"_data": {"pending": {"type": "choice", "choices": [{"label": "Ok", "disabled": False}]}}}
    ) is None

    none_rendered = {
        "pending": "menu",
        "_data": {
            "pending": {"type": "choice", "choices": [{"label": "Locked", "disabled": True}]},
            "buttons": [],
        },
    }
    assert ar._disabled_options_state(none_rendered) == "none"

    other_rendered = {
        "pending": "menu",
        "buttons": "1. Map",
        "_data": {
            "pending": {"type": "choice", "choices": [{"label": "Locked", "disabled": True}]},
            "buttons": [{"id": "b-map", "label": "Map", "screen": "hud", "_category": "shop"}],
        },
    }
    assert ar._disabled_options_state(other_rendered) == "other"

    idx_rendered = {
        "_data": {
            "pending": {
                "type": "choice",
                "choices": [
                    {"label": "Cap", "caption": True},
                    {"label": "Dis", "disabled": True},
                    {"label": "First", "index": 1},
                ],
            },
            "buttons": [{"label": "ShopBtn", "screen": "shop", "_category": "shop"}],
        }
    }
    assert ar._choice_label_for_rendered_index(idx_rendered, None) is None
    assert ar._choice_label_for_rendered_index({"_data": {"pending": {"type": "input"}}}, 1) is None
    assert ar._choice_label_for_rendered_index(idx_rendered, 1) == "First"
    assert ar._choice_label_for_rendered_index(idx_rendered, 9) is None
    assert ar._button_label_for_rendered_index(idx_rendered, None) is None
    assert ar._button_label_for_rendered_index(idx_rendered, 2) == "ShopBtn"
    overlay_idx = {"_data": dict(idx_rendered["_data"], _overlay_active=True)}
    assert ar._button_label_for_rendered_index(overlay_idx, 1) == "ShopBtn"

    assert ar._nothing_numbered_refusal(3, {"_lifecycle": {"context": "game_menu"}})["reason"] == "nothing_numbered"
    assert "game menu page" in ar._nothing_numbered_refusal(3, {"_lifecycle": {"context": "game_menu"}})["error"]
    assert "narration in progress" in ar._nothing_numbered_refusal(3, {})["error"]

    assert ar._open_panel_note(None) == ""
    assert ar._open_panel_note({"_data": {"_overlay_active": True, "_overlay_panel": "Wait"}}) == " The Wait panel is open."
    assert ar._open_panel_note({"_data": {"_overlay_active": True}}) == " A panel is open."

    assert ar._control_operation_refusal(None, "act") is None
    assert ar._control_operation_refusal({"label": "Prompt", "caption": True}, "act")["reason"] == "menu_caption"
    dis_ref = ar._control_operation_refusal(
        {"display_label": "Rest", "disabled": True},
        "act",
        {"_data": {"_overlay_active": True, "_overlay_panel": "Camp"}},
    )
    assert dis_ref is not None and dis_ref["reason"] == "interaction_disabled"
    assert "The Camp panel is open." in dis_ref["error"]
    assert ar._control_operation_refusal({"type": "bar", "label": "Vol"}, "act")["reason"] == "unsupported_operation"
    assert ar._control_operation_refusal({"type": "button", "label": "Ok"}, "act") is None
    assert ar._control_operation_refusal({"label": "Card", "operations": ["drag_source"]}, "drag_source") is None


# ---------------------------------------------------------------------------
# AR6: Label-only matching, digit conflict refusals & decision change diffs
# ---------------------------------------------------------------------------


def test_ar6_label_only_match_digit_conflicts_and_decision_changes() -> None:
    rows = [
        {"id": "1", "display_label": "Alpha", "type": "choice"},
        {"id": "2", "display_label": "1", "type": "choice"},
    ]
    m = ar._label_only_match("1", rows)
    assert m.matched is rows[1] and m.exact is True

    ties = [
        {"id": "a", "display_label": "Inspect Desk"},
        {"id": "b", "display_label": "Inspect Door"},
    ]
    m_amb = ar._label_only_match("Inspect", ties)
    assert m_amb.ambiguous == ties

    assert ar._digit_target_refusal("1", [{"number": 1, "id": "c1", "label": "Go"}]) is None
    # Unnumbered digit label only (single vs multiple, CLI vs MCP).
    fmt_mod._TEXT_INTERFACE[0] = "cli"
    r_single = ar._digit_target_refusal("5", [{"number": None, "id": "b5", "label": "5"}])
    assert r_single is not None and "--by label" in r_single["error"]
    r_multi = ar._digit_target_refusal(
        "5",
        [{"number": None, "id": "b5a", "label": "5"}, {"number": None, "id": "b5b", "label": "5"}],
    )
    assert r_multi is not None and "unique displayed control ID" in r_multi["error"]

    fmt_mod._TEXT_INTERFACE[0] = "mcp"
    r_both = ar._digit_target_refusal(
        "1",
        [
            {"number": 1, "id": "1", "label": "Alpha"},
            {"number": 2, "id": "btn-one", "label": "1"},
        ],
    )
    assert r_both is not None and 'by="number"' in r_both["error"]
    assert "id 'btn-one'" in r_both["error"]
    assert "both a number and another control's label" in r_both["error"]

    r_other_num = ar._digit_target_refusal(
        "9",
        [
            {"number": 2, "id": "btn-nine", "label": "9"},
        ],
    )
    assert r_other_num is not None and "is a control's label, not a displayed number" in r_other_num["error"]
    fmt_mod._TEXT_INTERFACE[0] = "cli"

    assert ar._describe_decision_change(None, None) is None
    diff_all = ar._describe_decision_change(
        {"request_id": "r1", "timeline_serial": 1, "interaction_owner": "a", "epoch": 1, "instance_id": "i1", "reset_generation": 0},
        {"request_id": "r2", "timeline_serial": 2, "interaction_owner": "b", "epoch": 2, "instance_id": "i2", "reset_generation": 1},
    )
    for token in ("menu re-registered", "timeline", "interaction owner", "rollback epoch", "game instance", "slot reset"):
        assert token in (diff_all or "")
    assert ar._describe_decision_change({"surface": "s1"}, {"surface": "s2"}) == "controls"


# ---------------------------------------------------------------------------
# AR7: Seen-mode numbered follow, partial target proof & stem refusals
# ---------------------------------------------------------------------------


def test_ar7_seen_numbered_follow_and_stem_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    btn_itr = {"id": "b-map", "source": "button", "type": "shop", "display_label": "Map", "binding_revision": 1}
    map_tkey = decision_target_key(btn_itr)
    dec_base = {
        "request_id": "r1",
        "timeline_serial": 1,
        "interaction_owner": "menu",
        "epoch": 1,
        "instance_id": "inst-1",
        "reset_generation": 0,
        "surface": "s1",
        "target_occurrences": {map_tkey: 1},
    }
    dec_moved = dict(dec_base, surface="s2")
    pre_data: dict[str, Any] = {"_interactions": [btn_itr]}
    set_presentation(pre_data, snapshot={"s": 2}, decision=dec_moved)

    shown_controls = [
        {"number": 1, "id": "b-toast", "label": "Toast", "source": "button"},
        {"number": 2, "id": "b-map", "label": "Map", "source": "button"},
    ]
    live_controls = [{"number": 1, "id": "b-map", "label": "Map", "source": "button"}]
    monkeypatch.setattr(fmt_mod, "presented_controls", lambda _pd, _ps: list(live_controls))

    table = PresentedTable.from_dict(
        {
            "request_id": "r1",
            "decision": dec_base,
            "controls": shown_controls,
            "delivered": shown_controls,
            "interactions": [btn_itr],
        }
    )
    call = SimpleNamespace(
        idx=2,
        seen_number=None,
        expected_decision=dec_base,
        pre_data=pre_data,
        pre_state_result={},
        table=table,
    )
    assert ar._seen_numbered_follow(call) is True
    assert call.seen_number == 1

    # Prefix unread blocks renumber follow when table moved.
    call_unread = SimpleNamespace(**dict(call.__dict__, pre_data=dict(pre_data, _prefix_unread=True)))
    assert ar._seen_numbered_follow(call_unread) is None

    # Disappeared choice returns stale_numbered_surface refusal; duplicate returns ambiguity refusal.
    monkeypatch.setattr(fmt_mod, "presented_controls", lambda _pd, _ps: [{"number": 1, "id": "other", "label": "Other", "source": "button"}])
    res_gone = ar._seen_numbered_follow(call)
    assert isinstance(res_gone, dict) and "no longer on screen" in res_gone["error"]

    monkeypatch.setattr(
        fmt_mod,
        "presented_controls",
        lambda _pd, _ps: [
            {"number": 1, "id": "b-map", "label": "Map", "source": "button"},
            {"number": 2, "id": "b-map", "label": "Map", "source": "button"},
        ],
    )
    res_dup = ar._seen_numbered_follow(call)
    assert isinstance(res_dup, dict) and "more than once" in res_dup["error"]

    # Occurrence drift returns None so raw check refuses.
    monkeypatch.setattr(fmt_mod, "presented_controls", lambda _pd, _ps: list(live_controls))
    pd_occ = {"_interactions": [btn_itr]}
    set_presentation(pd_occ, snapshot={"s": 2}, decision=dict(dec_moved, target_occurrences={map_tkey: 2}))
    assert ar._seen_numbered_follow(SimpleNamespace(**dict(call.__dict__, pre_data=pd_occ))) is None

    # Information stem refusal & available navigation hint.
    nav_rows = [
        {"id": f"n{i}", "display_label": f"Room {i}", "type": "nav", "enabled": True}
        for i in range(6)
    ]
    info_row = {
        "id": "status-1",
        "display_label": "Health status normal",
        "type": "info",
        "category": "info",
        "disabled": True,
        "presentation_only": True,
    }
    hint = ar._available_navigation_hint(nav_rows, nav_rows)
    assert "Room 0" in hint and "Room 4" in hint and "Room 5" not in hint
    stem_ref = ar._information_stem_refusal("Heal", nav_rows, info_row, nav_rows + [info_row])
    assert stem_ref is not None and stem_ref["reason"] == "target_not_visible"
    assert "Available navigation includes" in stem_ref["error"]
    assert ar._information_stem_refusal("Health status normal", nav_rows, info_row, [info_row]) is None


# ---------------------------------------------------------------------------
# AR8: ResolvedActPlan, selector preflight, state validation & timeline start
# ---------------------------------------------------------------------------


def test_ar8_initial_parse_validate_pre() -> None:
    tbl = PresentedTable.from_dict(
        {
            "request_id": "r1",
            "decision": {"digest": "d1"},
            "controls": [{"number": 1, "label": "Start", "source": "button", "id": "b-start"}],
        }
    )
    plan_num = _parse_initial(
        target=" 1 ",
        params={"wait": "false"},
        default_wait=True,
        operation="act",
        presented=tbl,
        instance_id="inst-1",
        reset_generation=2,
        last_rendered_epoch=None,
    )
    assert plan_num.is_numeric is True and plan_num.idx == 1 and plan_num.do_wait is False
    assert plan_num.expected_decision == {"digest": "d1"}
    assert plan_num.expected_epoch == ("inst-1", 2)

    plan_lbl = _parse_initial(
        target="1",
        params={"by": "label"},
        default_wait=True,
        operation="act",
        presented=tbl,
        instance_id="inst-1",
        reset_generation=2,
        last_rendered_epoch=("inst-1", 1),
    )
    assert plan_lbl.is_numeric is False and plan_lbl.idx is None
    assert plan_lbl.expected_decision is None and plan_lbl.expected_epoch is None

    # validate_pre_act_state_read branches
    inp_state = {"_data": {"pending": {"type": "input", "prompt": "Your name"}}}
    r_inp = _validate_pre_act(
        is_numeric=True, operation="act", presented=tbl, pre_state_result=inp_state,
        last_rendered_epoch=None, current_epoch=("i", 0),
    )
    assert r_inp is not None and r_inp["reason"] == "input_requested"

    rest_state = {"_data": {"_restoration": {"restore_id": "ld-1", "ready": False}}}
    r_rest = _validate_pre_act(
        is_numeric=False, operation="act", presented=tbl, pre_state_result=rest_state,
        last_rendered_epoch=None, current_epoch=("i", 0),
    )
    assert r_rest is not None and r_rest["reason"] == "load_presentation_pending"


def test_ar8_initial_presentedtable_reason_validate_pre() -> None:
    empty_tbl = PresentedTable()
    assert _validate_pre_act(
        is_numeric=True, operation="act", presented=empty_tbl,
        pre_state_result={"_data": {"unread_story": True}},
        last_rendered_epoch=None, current_epoch=("i", 0),
    )["reason"] == "unread_story"
    assert _validate_pre_act(
        is_numeric=True, operation="act", presented=empty_tbl,
        pre_state_result={"_data": {"_restoration": {"restore_id": "r1", "ready": True}}},
        last_rendered_epoch=("i", 0), current_epoch=("i", 1),
    )["reason"] == "stale_numbered_surface"
    assert _validate_pre_act(
        is_numeric=True, operation="act", presented=empty_tbl,
        pre_state_result={"_data": {}},
        last_rendered_epoch=("i-old", 0), current_epoch=("i-new", 0),
    )["reason"] == "stale_game_instance"
    assert _validate_pre_act(
        is_numeric=True, operation="act", presented=empty_tbl,
        pre_state_result={"_data": {}},
        last_rendered_epoch=None, current_epoch=("i", 0),
    )["reason"] == "numbered_surface_not_presented"

    title_rendered = {
        "_data": {
            "_lifecycle": {"context": "main_menu"},
            "buttons": [{"label": "Begin Journey", "action_names": ["Start"], "_category": "navigation"}],
        }
    }
    assert _detect_start(
        operation="act", is_numeric=False, idx=None, target_str="Begin Journey",
        pre_state_result=title_rendered, pre_data=title_rendered["_data"],
    ) is True
    assert _detect_start(
        operation="hover", is_numeric=False, idx=None, target_str="Start",
        pre_state_result=title_rendered, pre_data=title_rendered["_data"],
    ) is False


# ---------------------------------------------------------------------------
# AR9: Pure two-endpoint drag resolution
# ---------------------------------------------------------------------------


def test_ar9_resolve_drag_endpoints_all_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    src_itr = {"id": "card-1", "source": "button", "type": "drag", "display_label": "Card", "operations": ["drag_source"], "binding_revision": 1}
    dst_itr = {"id": "slot-1", "source": "button", "type": "drag", "display_label": "Slot", "operations": ["drop_target"], "binding_revision": 1}
    controls = [
        {"number": 1, "id": "card-1", "label": "Card", "source": "button"},
        {"number": 2, "id": "slot-1", "label": "Slot", "source": "button"},
    ]
    dec = {
        "request_id": None,
        "surface": "s1",
        "instance_id": "i1",
        "reset_generation": 0,
        "target_occurrences": {},
    }
    pre_data: dict[str, Any] = {"_interactions": [src_itr, dst_itr]}
    set_presentation(pre_data, snapshot={"snap": 1}, decision=dec)
    monkeypatch.setattr(fmt_mod, "presented_controls", lambda _pd, _ps: list(controls))
    tbl = PresentedTable.from_dict(
        {"decision": dec, "controls": controls, "delivered": controls, "interactions": [src_itr, dst_itr]}
    )

    def _run(**overrides: Any) -> tuple[Any | None, dict[str, Any] | None]:
        kw: dict[str, Any] = dict(
            params={"source": "1", "drop_target": "Slot"},
            table=tbl,
            pre_data=pre_data,
            pre_state_result={},
            read_actionable_snapshot={"snap": 1},
            pre_actionable_snapshot={"snap": 1},
            expected_decision=dec,
            expected_epoch=("i1", 0),
            current_epoch=("i1", 0),
            expected_snapshot={"snap": 1},
            do_wait=True,
        )
        kw.update(overrides)
        return _resolve_drag(**kw)

    plan, err = _run()
    assert err is None and plan is not None
    assert plan.target_str == "card-1" and plan.drag_target == "slot-1"
    assert plan.target_is_interaction_id is True and plan.is_numeric is False
    assert plan.expected_interaction == interaction_fingerprint(src_itr)
    assert plan.expected_target_interaction == interaction_fingerprint(dst_itr)

    assert _run(current_epoch=("i2", 0))[1]["reason"] == "stale_game_instance"
    assert _run(pre_actionable_snapshot={"snap": 2})[1]["reason"] == "stale_numbered_surface"
    pd_bad_dec: dict[str, Any] = {"_interactions": [src_itr, dst_itr]}
    set_presentation(pd_bad_dec, snapshot={"snap": 1}, decision=dict(dec, surface="s2"))
    assert _run(pre_data=pd_bad_dec)[1]["reason"] == "stale_numbered_surface"
    assert _run(params={"source": "9", "drop_target": "Slot"})[1]["reason"] == "drag_target_unavailable"
    assert _run(params={"source": "1", "drop_target": "1"})[1]["reason"] == "unsupported_operation"

    both_ops = dict(src_itr, operations=["drag_source", "drop_target"])
    pd_same: dict[str, Any] = {"_interactions": [both_ops, dst_itr]}
    set_presentation(pd_same, snapshot={"snap": 1}, decision=dec)
    tbl_same = PresentedTable.from_dict(
        {"decision": dec, "controls": controls, "delivered": controls, "interactions": [both_ops, dst_itr]}
    )
    assert _run(table=tbl_same, pre_data=pd_same, params={"source": "1", "drop_target": "Card"})[1]["reason"] == "drag_same_endpoint"

    changed_src = dict(src_itr, binding_revision=99)
    pd_drift: dict[str, Any] = {"_interactions": [changed_src, dst_itr]}
    set_presentation(pd_drift, snapshot={"snap": 1}, decision=dec)
    assert _run(pre_data=pd_drift)[1]["reason"] == "stale_numbered_surface"


# ---------------------------------------------------------------------------
# AR10: Pure numeric target resolution
# ---------------------------------------------------------------------------


def test_ar10_resolve_numeric_act_target_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    choice_itr = {"source": "choice", "type": "choice", "display_label": "Accept", "index": 1}
    controls = [{"number": 1, "label": "Accept", "source": "choice", "index": 1}]
    dec = {"request_id": "r1", "surface": "s1", "target_occurrences": {}}
    pre_data: dict[str, Any] = {"_interactions": [choice_itr], "_pending_raw": {"choices": ["Accept"]}}
    set_presentation(pre_data, snapshot={"snap": 1}, decision=dec)
    monkeypatch.setattr(fmt_mod, "presented_controls", lambda pd, _ps: list(pd.get("_controls", controls)))
    tbl = PresentedTable.from_dict(
        {
            "request_id": "r1",
            "decision": dec,
            "controls": controls,
            "delivered": controls,
            "interactions": [choice_itr],
        }
    )

    def _call(**overrides: Any) -> tuple[Any | None, dict[str, Any] | None, bool]:
        kw: dict[str, Any] = dict(
            target_str="1",
            by="auto",
            idx=1,
            operation="act",
            do_wait=True,
            starts_timeline=False,
            table=tbl,
            pre_data=pre_data,
            pre_state_result={},
            read_request_id="r1",
            pre_pending_id="r1",
            read_choices=["Accept"],
            read_actionable_snapshot={"snap": 1},
            pre_actionable_snapshot={"snap": 1},
            expected_decision=dec,
            expected_snapshot={"snap": 1},
            expected_interaction=None,
            expected_epoch=("i1", 0),
            current_epoch=("i1", 0),
            seen_follow_result=None,
            seen_number=None,
        )
        kw.update(overrides)
        return _resolve_numeric(**kw)

    plan, err, empty = _call()
    assert err is None and empty is False and plan is not None
    assert plan.is_numeric is True and plan.idx == 1 and plan.target_str == "1"

    # Seen-follow refusal passthrough and empty current controls fallback.
    _, err_seen, _ = _call(seen_follow_result={"ok": False, "reason": "stale_numbered_surface", "error": "gone"})
    assert err_seen is not None and err_seen["reason"] == "stale_numbered_surface"
    _, err_emp, is_emp = _call(pre_data=dict(pre_data, _controls=[]))
    assert err_emp is None and is_emp is True

    # Stale decision, stale request_id, stale snapshot, stale epoch.
    pd_stale_dec = dict(pre_data)
    set_presentation(pd_stale_dec, snapshot={"snap": 1}, decision={"request_id": "r2", "surface": "s2", "target_occurrences": {}})
    assert _call(pre_data=pd_stale_dec)[1]["reason"] == "stale_numbered_surface"

    pd_no_dec = {"_interactions": [choice_itr], "_pending_raw": {"choices": ["Other"]}}
    assert _call(
        pre_data=pd_no_dec, read_request_id="r1", pre_pending_id="r2", read_actionable_snapshot=None
    )[1]["reason"] == "stale_numbered_surface"
    assert _call(pre_data=pd_no_dec, pre_actionable_snapshot={"snap": 9})[1]["reason"] == "stale_numbered_surface"
    assert _call(current_epoch=("i2", 0))[1]["reason"] == "stale_game_instance"

    # Out of range, unpresented controls, button rewrite, missing binding evidence.
    assert "out of range" in _call(idx=5)[1]["error"]
    tbl_none = PresentedTable(request_id="r1", choices=None, snapshot=None, decision=dec, controls=None, interactions=None)
    assert _call(table=tbl_none)[1]["reason"] == "numbered_surface_not_presented"

    btn_itr = {"id": "b-bag", "source": "button", "type": "shop", "display_label": "Bag", "binding_revision": 3}
    btn_ctrl = [{"number": 1, "id": "b-bag", "label": "Bag", "source": "button"}]
    pd_btn = {"_controls": btn_ctrl, "_interactions": [btn_itr]}
    set_presentation(pd_btn, snapshot={"snap": 1}, decision=dec)
    tbl_btn_unrecorded = PresentedTable.from_dict(
        {"request_id": "r1", "decision": dec, "controls": btn_ctrl, "delivered": btn_ctrl, "interactions": []}
    )
    assert _call(table=tbl_btn_unrecorded, pre_data=pd_btn)[1]["reason"] == "numbered_binding_not_presented"

    tbl_btn_ok = PresentedTable.from_dict(
        {"request_id": "r1", "decision": dec, "controls": btn_ctrl, "delivered": btn_ctrl, "interactions": [btn_itr]}
    )
    p_btn, e_btn, _ = _call(table=tbl_btn_ok, pre_data=pd_btn)
    assert e_btn is None and p_btn is not None
    assert p_btn.is_numeric is False and p_btn.target_str == "b-bag" and p_btn.target_is_interaction_id is True


# ---------------------------------------------------------------------------
# AR11: Pure label/id target resolution
# ---------------------------------------------------------------------------


def test_ar11_resolve_label_act_target_exact_and_fences() -> None:
    btn_itr = {
        "id": "btn-talk",
        "source": "button",
        "type": "topic",
        "display_label": "Talk to Guard",
        "label": "Talk to Guard",
        "enabled": True,
        "binding_revision": 1,
    }
    talk_tkey = decision_target_key(btn_itr)
    dec = {
        "request_id": None,
        "timeline_serial": 1,
        "interaction_owner": "hub",
        "epoch": 1,
        "instance_id": "i1",
        "reset_generation": 0,
        "surface": "s1",
        "target_occurrences": {talk_tkey: 1},
    }
    live_state = {
        "decision": dec,
        "game_state": {"interactions": [btn_itr], "screen_buttons": [btn_itr]},
    }
    controls = [{"number": 1, "id": "btn-talk", "label": "Talk to Guard", "source": "button"}]
    tbl = PresentedTable.from_dict(
        {"decision": dec, "controls": controls, "delivered": controls, "interactions": [btn_itr]}
    )

    def _resolve(**overrides: Any) -> tuple[Any | None, dict[str, Any] | None, dict[str, Any] | None]:
        kw: dict[str, Any] = dict(
            raw_target="Talk to Guard",
            target_str="Talk to Guard",
            by="auto",
            operation="act",
            do_wait=True,
            starts_timeline=False,
            table=tbl,
            pre_data={"_interactions": [btn_itr]},
            pre_state_result={},
            expected_snapshot={"snap": 1},
            expected_interaction=None,
            expected_epoch=("i1", 0),
            current_epoch=("i1", 0),
            live_state=live_state,
            shown_fence_record=None,
            last_shown_decision=dec,
            decision_prefix_delivered=True,
        )
        kw.update(overrides)
        return _resolve_label(**kw)

    plan, err, matched = _resolve()
    assert err is None and plan is not None and matched is not None
    assert plan.target_str == "btn-talk" and plan.target_is_interaction_id is True
    assert plan.expected_interaction == interaction_fingerprint(btn_itr)

    p_id, e_id, _ = _resolve(raw_target="btn-talk", target_str="btn-talk")
    assert e_id is None and p_id is not None and p_id.target_is_interaction_id is True

    assert _resolve(current_epoch=("i2", 0))[1]["reason"] == "stale_game_instance"
    assert _resolve(live_state={})[1]["reason"] == "act_state_unavailable"

    stale_fence = {"decision": dict(dec, target_occurrences={talk_tkey: 0})}
    _, err_fence, m_fence = _resolve(shown_fence_record=stale_fence, decision_prefix_delivered=False)
    assert err_fence is not None and err_fence["reason"] == "unread_story"
    assert m_fence is not None and m_fence["id"] == "btn-talk"


def test_ar11_resolve_label_act_target_partial_and_missing() -> None:
    btn_itr = {
        "id": "btn-talk",
        "source": "button",
        "type": "topic",
        "display_label": "Talk to Guard",
        "label": "Talk to Guard",
        "enabled": True,
        "binding_revision": 1,
    }
    talk_tkey = decision_target_key(btn_itr)
    dec = {
        "request_id": None,
        "timeline_serial": 1,
        "interaction_owner": "hub",
        "epoch": 1,
        "instance_id": "i1",
        "reset_generation": 0,
        "surface": "s1",
        "target_occurrences": {talk_tkey: 1},
    }
    live_state = {
        "decision": dec,
        "game_state": {"interactions": [btn_itr], "screen_buttons": [btn_itr]},
    }
    controls = [{"number": 1, "id": "btn-talk", "label": "Talk to Guard", "source": "button"}]
    tbl = PresentedTable.from_dict(
        {"decision": dec, "controls": controls, "delivered": controls, "interactions": [btn_itr]}
    )

    def _resolve(**overrides: Any) -> tuple[Any | None, dict[str, Any] | None, dict[str, Any] | None]:
        kw: dict[str, Any] = dict(
            raw_target="Guard",
            target_str="Guard",
            by="auto",
            operation="act",
            do_wait=True,
            starts_timeline=False,
            table=tbl,
            pre_data={"_interactions": [btn_itr]},
            pre_state_result={},
            expected_snapshot={"snap": 1},
            expected_interaction=None,
            expected_epoch=("i1", 0),
            current_epoch=("i1", 0),
            live_state=live_state,
            shown_fence_record=None,
            last_shown_decision=dec,
            decision_prefix_delivered=True,
        )
        kw.update(overrides)
        return _resolve_label(**kw)

    _, err_partial_unread, _ = _resolve(table=PresentedTable(), last_shown_decision=None)
    assert err_partial_unread is not None and err_partial_unread["reason"] == "unread_partial_label"

    _, err_partial_stale, m_stale = _resolve(
        live_state=dict(live_state, decision=dict(dec, timeline_serial=9)),
    )
    assert err_partial_stale is not None and err_partial_stale["reason"] == "stale_presented_surface"
    assert m_stale is not None and m_stale["id"] == "btn-talk"

    _, err_miss, _ = _resolve(
        raw_target="Nowhere",
        target_str="Nowhere",
        pre_state_result={"_data": {"_overlay_active": True, "_overlay_panel": "Journal"}},
    )
    assert err_miss is not None and err_miss["reason"] == "target_not_visible"
    assert "The Journal panel is open." in err_miss["error"]

    _, err_empty_itrs, _ = _resolve(
        raw_target="Nowhere",
        target_str="Nowhere",
        live_state={"decision": dec, "game_state": {"interactions": []}},
    )
    assert err_empty_itrs is not None and "No controls are visible yet" in err_empty_itrs["error"]

    req_only = {"display_label": "1", "type": "choice", "_request_only": True, "enabled": True}
    _, err_id_unavail, _ = _resolve(
        raw_target="1",
        target_str="1",
        by="label",
        live_state={"decision": dec, "game_state": {"interactions": [req_only]}},
    )
    assert err_id_unavail is not None and err_id_unavail["reason"] == "label_identity_unavailable"


# ---------------------------------------------------------------------------
# AR12: Numeric binding range, zero-option & staleness decisions
# ---------------------------------------------------------------------------


def test_ar12_decide_total_button_slot_beyond_choices() -> None:
    def _bind(**overrides: Any) -> tuple[dict[str, Any] | None, bool]:
        base_state = {
            "_data": {
                "pending": {
                    "type": "choice",
                    "choices": [{"label": "One", "index": 1}, {"label": "Two", "index": 2}],
                },
                "buttons": [],
            }
        }
        kw: dict[str, Any] = dict(
            is_numeric=True,
            idx=1,
            operation="act",
            do_wait=True,
            read_request_id="r1",
            pre_pending_id="r1",
            read_choices=["One", "Two"],
            read_actionable_snapshot={"snap": 1},
            pre_actionable_snapshot={"snap": 1},
            pre_data=base_state["_data"],
            pre_state_result=base_state,
        )
        kw.update(overrides)
        return _decide_binding(**kw)

    assert _bind(is_numeric=False) == (None, False)
    assert _bind(pre_state_result={}) == (None, False)
    assert _bind() == (None, False)

    # Out of total range vs button slot beyond choices.
    r_oor, _ = _bind(idx=5)
    assert r_oor is not None and r_oor["reason"] == "index_out_of_range"

    state_with_btn = {
        "_data": {
            "pending": {"type": "choice", "choices": [{"label": "One", "index": 1}]},
            "buttons": [{"label": "Shop", "screen": "shop", "_category": "shop"}],
        }
    }
    r_btn, _ = _bind(idx=2, pre_state_result=state_with_btn, pre_data=state_with_btn["_data"])
    assert r_btn is not None and r_btn["reason"] == "numbered_control_unavailable"

    # Request ID rotation: allowed when actionable snapshot matches or visible choices match (without snapshot).
    assert _bind(pre_pending_id="r2") == (None, False)
    assert _bind(pre_pending_id="r2", read_actionable_snapshot=None, pre_actionable_snapshot=None) == (None, False)
    r_rot_stale, _ = _bind(pre_pending_id="r2", pre_actionable_snapshot={"snap": 9})
    assert r_rot_stale is not None and r_rot_stale["reason"] == "stale_numbered_surface"

    # Zero-visible branches.
    http_err_state = {"_state_unavailable": True, "http_status": 503, "error": "Slot busy", "reason": "slot_busy", "_data": {}}
    r_http, _ = _bind(pre_state_result=http_err_state, pre_data={})
    assert r_http is not None and r_http["reason"] == "slot_busy" and r_http["http_status"] == 503

    r_unread, _ = _bind(pre_state_result={"_data": {"unread_story": True}}, pre_data={"unread_story": True})
    assert r_unread is not None and r_unread["reason"] == "unread_story"

    r_unavail, _ = _bind(pre_state_result={"_data": {"_state_unavailable": True}}, pre_data={"_state_unavailable": True})
    assert r_unavail is not None and r_unavail["reason"] == "state_unavailable"


def test_ar12_decide_bind_data_reason() -> None:
    def _bind(**overrides: Any) -> tuple[dict[str, Any] | None, bool]:
        base_state = {
            "_data": {
                "pending": {
                    "type": "choice",
                    "choices": [{"label": "One", "index": 1}, {"label": "Two", "index": 2}],
                },
                "buttons": [],
            }
        }
        kw: dict[str, Any] = dict(
            is_numeric=True,
            idx=1,
            operation="act",
            do_wait=True,
            read_request_id="r1",
            pre_pending_id="r1",
            read_choices=["One", "Two"],
            read_actionable_snapshot={"snap": 1},
            pre_actionable_snapshot={"snap": 1},
            pre_data=base_state["_data"],
            pre_state_result=base_state,
        )
        kw.update(overrides)
        return _decide_binding(**kw)

    hidden_state = {"_data": {"_hidden_menu": {"panel": "Map"}}}
    r_hid, _ = _bind(pre_state_result=hidden_state, pre_data=hidden_state["_data"])
    assert r_hid is not None and r_hid["reason"] == "target_hidden_by_panel"

    dis_state = {
        "pending": "menu",
        "_data": {"pending": {"type": "choice", "choices": [{"label": "Locked", "disabled": True}]}},
    }
    r_dis, _ = _bind(pre_state_result=dis_state, pre_data=dis_state["_data"])
    assert r_dis is not None and r_dis["reason"] == "all_options_disabled"

    r_none, try_rec = _bind(pre_state_result={"_data": {}}, pre_data={})
    assert r_none is not None and r_none["reason"] == "nothing_numbered" and try_rec is True
    _, try_rec_nowait = _bind(pre_state_result={"_data": {}}, pre_data={}, do_wait=False)
    assert try_rec_nowait is False


# ---------------------------------------------------------------------------
# AR13: Hypothesis property & stateful target-resolution oracle
# ---------------------------------------------------------------------------


@given(
    target=st.one_of(st.integers(-5, 25), st.sampled_from(["1", "2", "Start", "  3  ", "01", "1a"])),
    by=st.sampled_from([None, "", "auto", "number", "label", "invalid"]),
    wait_raw=st.sampled_from([None, True, False, "true", "false", "0", "1", "off", "yes"]),
)
@settings(max_examples=60, deadline=None)
def test_ar13_selector_preflight_invariants(target: Any, by: Any, wait_raw: Any) -> None:
    params: dict[str, Any] = {"target": target}
    if by is not None:
        params["by"] = by
    if wait_raw is not None:
        params["wait"] = wait_raw

    err = ar._act_target_mode_error(params)
    if by == "invalid":
        assert err is not None and err["reason"] == "invalid_argument"
        return
    text = str(target).strip()
    valid_digit = (isinstance(target, int) and not isinstance(target, bool)) or (
        text.isascii() and text.isdigit()
    )
    if by == "number" and not valid_digit:
        assert err is not None and err["reason"] == "invalid_target"
        return
    assert err is None
    plan = _parse_initial(
        target=target,
        params=params,
        default_wait=True,
        operation="act",
        presented=PresentedTable(),
        instance_id="inst",
        reset_generation=0,
        last_rendered_epoch=None,
    )
    if plan.by == "label":
        assert plan.is_numeric is False and plan.idx is None
    elif (isinstance(target, int) and not isinstance(target, bool)) or (
        text.isascii() and text.isdigit()
    ):
        assert plan.is_numeric is True and plan.idx == int(text)


class ActResolutionOracleMachine(RuleBasedStateMachine):
    """Stateful oracle verifying presented surface rotation vs numeric resolution."""

    def __init__(self) -> None:
        super().__init__()
        self.epoch_gen = 0
        self.req_seq = 1
        self.presented_epoch: tuple[str, int] = ("inst", 0)
        self.presented_labels: list[str] = ["Alpha", "Beta"]
        self.live_labels: list[str] = ["Alpha", "Beta"]
        self.presented_req = "req-1"
        self.live_req = "req-1"

    def _build_table_and_live(self) -> tuple[PresentedTable, dict[str, Any]]:
        p_controls = [
            {"number": i + 1, "label": lbl, "source": "choice", "index": i + 1}
            for i, lbl in enumerate(self.presented_labels)
        ]
        p_itrs = [
            {"source": "choice", "type": "choice", "display_label": lbl, "index": i + 1}
            for i, lbl in enumerate(self.presented_labels)
        ]
        p_dec = {
            "request_id": self.presented_req,
            "surface": "|".join(self.presented_labels),
            "instance_id": "inst",
            "reset_generation": self.presented_epoch[1],
            "target_occurrences": {},
        }
        tbl = PresentedTable.from_dict(
            {
                "request_id": self.presented_req,
                "decision": p_dec,
                "controls": p_controls,
                "delivered": p_controls,
                "interactions": p_itrs,
            }
        )
        l_itrs = [
            {"source": "choice", "type": "choice", "display_label": lbl, "index": i + 1}
            for i, lbl in enumerate(self.live_labels)
        ]
        l_dec = {
            "request_id": self.live_req,
            "surface": "|".join(self.live_labels),
            "instance_id": "inst",
            "reset_generation": self.epoch_gen,
            "target_occurrences": {},
        }
        pre_data: dict[str, Any] = {
            "_interactions": l_itrs,
            "_pending_raw": {"id": self.live_req, "choices": list(self.live_labels)},
            "pending": {
                "id": self.live_req,
                "type": "choice",
                "choices": [{"label": lbl, "index": i + 1} for i, lbl in enumerate(self.live_labels)],
            },
        }
        set_presentation(pre_data, snapshot={"labels": list(self.live_labels)}, decision=l_dec)
        return tbl, pre_data

    @rule(labels=st.lists(st.sampled_from(["Alpha", "Beta", "Gamma", "Delta"]), min_size=1, max_size=3, unique=True))
    def publish_state_read(self, labels: list[str]) -> None:
        self.req_seq += 1
        req = f"req-{self.req_seq}"
        self.live_labels = list(labels)
        self.presented_labels = list(labels)
        self.live_req = self.presented_req = req
        self.presented_epoch = ("inst", self.epoch_gen)

    @rule(labels=st.lists(st.sampled_from(["Alpha", "Beta", "Gamma", "Delta"]), min_size=1, max_size=3, unique=True))
    def advance_live_menu_without_read(self, labels: list[str]) -> None:
        self.req_seq += 1
        self.live_req = f"req-{self.req_seq}"
        self.live_labels = list(labels)

    @rule()
    def reset_timeline_generation(self) -> None:
        self.epoch_gen += 1

    @invariant()
    def numeric_act_never_executes_stale_choice(self) -> None:
        tbl, pre_data = self._build_table_and_live()
        plan, err, empty = _resolve_numeric(
            target_str="1",
            by="number",
            idx=1,
            operation="act",
            do_wait=True,
            starts_timeline=False,
            table=tbl,
            pre_data=pre_data,
            pre_state_result={"pending": "choices", "_data": pre_data},
            read_request_id=self.presented_req,
            pre_pending_id=self.live_req,
            read_choices=list(self.presented_labels),
            read_actionable_snapshot={"labels": list(self.presented_labels)},
            pre_actionable_snapshot={"labels": list(self.live_labels)},
            expected_decision=tbl.decision,
            expected_snapshot={"labels": list(self.presented_labels)},
            expected_interaction=None,
            expected_epoch=self.presented_epoch,
            current_epoch=("inst", self.epoch_gen),
            seen_follow_result=None,
            seen_number=None,
        )
        assert empty is False
        if self.presented_epoch != ("inst", self.epoch_gen) or self.presented_req != self.live_req:
            assert plan is None and err is not None
        else:
            assert err is None and plan is not None and plan.idx == 1


TestActResolutionOracleMachine = ActResolutionOracleMachine.TestCase
TestActResolutionOracleMachine.settings = settings(max_examples=40, stateful_step_count=12, deadline=None)


# ---------------------------------------------------------------------------
# AR14: Candidate deduplication, panel refusals, disabled-menu & digit edges
# ---------------------------------------------------------------------------


def test_ar14_candidate_dedup_and_pending_choice_filtering() -> None:
    items: list[Any] = []
    seen: dict[tuple[str, str, str], int] = {}
    ar._add_choice_candidate(items, seen, {"label": "Ask", "annotation": "friendly"})
    ar._add_choice_candidate(items, seen, "Ask")
    assert len(items) == 1 and items[0]["annotation"] == "friendly"

    items2: list[Any] = []
    seen2: dict[tuple[str, str, str], int] = {}
    ar._add_choice_candidate(items2, seen2, {"label": "Leave", "id": "c-leave"})
    ar._add_choice_candidate(items2, seen2, "Leave")
    assert len(items2) == 1 and items2[0]["id"] == "c-leave"

    state = {
        "pending_request": {
            "full_items": [
                "bad-non-dict",
                {"label": "Header", "is_caption": True},
                {"label": "First"},
            ],
            "choices": [
                {"label": "Cap2", "caption": True},
                {"label": "Second"},
            ],
        },
        "game_state": {
            "interactions": [
                {"type": "choice", "display_label": "Third", "id": "c-3", "index": 3},
            ]
        },
    }
    collected = ar._pending_choice_items(state)
    labels = [c["label"] if isinstance(c, dict) else c for c in collected]
    assert labels == ["First", "Second", "Third"]


def test_ar14_modal_panel_ambiguous_and_disabled_surface_edges() -> None:
    rendered_with_btn = {
        "_data": {
            "buttons": [{"label": "Close"}],
            "_hidden_menu": {"labels": ["Stay"]},
        }
    }
    assert ar._modal_overlay_hidden_label_refusal("Close", rendered_with_btn) is None
    r_cov = ar._modal_overlay_hidden_label_refusal("Stay", rendered_with_btn)
    assert r_cov is not None and r_cov["_modal_overlay_hides_target"] is True
    assert "the panel" in r_cov["error"]

    modal_screen = {
        "_data": {
            "_modal_overlay_screens": ["preferences"],
        }
    }
    r_unres = ar._modal_overlay_hidden_label_refusal("Missing", modal_screen, unresolved=True)
    assert r_unres is not None and r_unres["_target_not_visible_at_act"] is True
    assert "preferences" in r_unres["error"]

    exact_60 = "A" * 60
    over_60 = "B" * 61
    assert "..." not in ar._ambiguous_act_candidate_desc({"display_label": exact_60, "type": "choice"})
    assert "..." in ar._ambiguous_act_candidate_desc({"display_label": over_60, "type": "choice"})
    desc_num = ar._ambiguous_act_candidate_desc(
        {"display_label": "Talk", "type": "choice"},
        [{"number": 2, "label": "Talk", "source": "choice"}],
    )
    assert desc_num.startswith("2: ")
    desc_btn_no_id = ar._ambiguous_act_candidate_desc(
        {"display_label": "Talk", "source": "button"},
        [{"number": 2, "label": "Talk", "source": "button"}],
    )
    assert not desc_btn_no_id.startswith("2: ")

    assert ar._target_looks_like_auto_continue("[x]") is True
    assert ar._target_looks_like_auto_continue("[]") is False

    snap = {"request": {"meta": "skip-str", "rows": ["skip-item", {"label": "Open Chest"}]}}
    assert ar._target_was_visible_in_snapshot("Open Chest", snap) is True

    dis_rendered = {
        "pending": "menu",
        "buttons": "1. Inventory",
        "_buttons_categorized": {"navigation"},
        "_data": {
            "pending": {
                "type": "choice",
                "choices": ["raw-str", {"label": "Locked", "disabled": True}],
                "actions": [{"id": "a-info", "label": "Gold: 10", "_category": "info"}],
            },
            "buttons": [
                {"id": "b-shop", "label": "Buy", "screen": "shop", "_category": "shop"},
                {"id": "b-nav", "label": "Save", "screen": "quick_menu", "_category": "navigation"},
            ],
        },
    }
    assert ar._disabled_options_state(dis_rendered) == "other"
    dis_only_filtered = dict(dis_rendered, _buttons_categorized=set())
    assert ar._disabled_options_state(dis_only_filtered) == "none"


def test_ar14_choice_index_refusal_flags_and_digit_conflict_edges() -> None:
    choice_r = {
        "_data": {
            "pending": {
                "type": "choice",
                "choices": [
                    "raw",
                    {"label": "Cap", "caption": True, "index": 1},
                    {"label": "Dis", "disabled": True, "index": 2},
                    {"label": "Live", "index": 3},
                ],
            }
        }
    }
    assert ar._choice_label_for_rendered_index(choice_r, 3) == "Live"
    assert ar._nothing_numbered_refusal(1, {"_overlay_active": True})["_nothing_numbered_at_act"] is True
    assert ar._nothing_numbered_refusal(1, {})["_nothing_numbered_at_act"] is True

    r_op = ar._control_operation_refusal({"label": "FallbackLbl", "disabled": True}, "act")
    assert r_op is not None and "FallbackLbl" in r_op["error"]
    r_btn_dis = ar._control_operation_refusal({"display_label": "ShownLbl", "enabled": False}, "act")
    assert r_btn_dis is not None and "ShownLbl" in r_btn_dis["error"]

    c_two = [
        {"number": 1, "label": "2", "source": "button", "id": "b2"},
        {"number": 3, "label": "2", "source": "button", "id": "b2b"},
        {"number": 2, "label": "Safe", "source": "button", "id": "bs"},
    ]
    r_multi_conf = ar._digit_target_refusal("2", c_two, "act")
    assert r_multi_conf is not None and r_multi_conf["reason"] == "ambiguous_digit_target"


# ---------------------------------------------------------------------------
# AR15: Seen-sameness, partial targets, info stem, drag & numeric/label branches
# ---------------------------------------------------------------------------


def test_ar15_seen_numbered_follow_and_shown_partial_target_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import format as fmt_mod

    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    c1 = {"source": "choice", "type": "choice", "display_label": "[unlabelled choice]", "index": 1}
    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}
    tbl = PresentedTable.from_dict(
        {
            "request_id": "r1",
            "decision": dec,
            "controls": [{"number": 1, "label": "[unlabelled choice]", "source": "choice"}],
            "delivered": [{"number": 1, "label": "[unlabelled choice]", "source": "choice"}],
            "interactions": [c1],
        }
    )
    pd_shifted = {
        "_controls": [{"number": 2, "label": "[unlabelled choice]", "source": "choice"}],
        "_interactions": [c1],
    }
    set_presentation(pd_shifted, snapshot={"s": 1}, decision=dict(dec, surface="s2"))
    call_unlbl = SimpleNamespace(
        idx=1,
        table=tbl,
        expected_decision=dec,
        pre_data=pd_shifted,
        pre_state_result={},
        seen_number=None,
    )
    assert ar._seen_numbered_follow(call_unlbl) is None

    b_a = {"id": "ba", "source": "button", "type": "shop", "display_label": "Potion"}
    b_b = {"id": "bb", "source": "button", "type": "shop", "display_label": "Potion"}
    tka = decision_target_key(b_a)
    dec_b = dict(dec, target_occurrences={tka: 1})
    tbl_b = PresentedTable.from_dict(
        {
            "decision": dec_b,
            "controls": [{"number": 1, "id": "ba", "label": "Potion", "source": "button"}],
            "delivered": [{"number": 1, "id": "ba", "label": "Potion", "source": "button"}],
            "interactions": [b_a],
        }
    )
    pd_wrong_id = {
        "_controls": [{"number": 2, "id": "bb", "label": "Potion", "source": "button"}],
        "_interactions": [b_b],
    }
    set_presentation(pd_wrong_id, snapshot={"s": 2}, decision=dict(dec_b, surface="s2"))
    r_gone = ar._seen_numbered_follow(
        SimpleNamespace(idx=1, table=tbl_b, expected_decision=dec_b, pre_data=pd_wrong_id, pre_state_result={}, seen_number=None)
    )
    assert isinstance(r_gone, dict) and r_gone["_stale_numeric_act"] is True

    pd_dup = {
        "_controls": [
            {"number": 2, "id": "ba", "label": "Potion", "source": "button"},
            {"number": 3, "id": "ba", "label": "Potion", "source": "button"},
        ],
        "_interactions": [b_a],
    }
    set_presentation(pd_dup, snapshot={"s": 3}, decision=dict(dec_b, surface="s3"))
    r_dup = ar._seen_numbered_follow(
        SimpleNamespace(idx=1, table=tbl_b, expected_decision=dec_b, pre_data=pd_dup, pre_state_result={}, seen_number=None)
    )
    assert isinstance(r_dup, dict) and r_dup["_stale_numeric_act"] is True

    story_btn = {"id": "_focus_list:sb1", "source": "button", "type": "choice", "category": "choices", "display_label": "Accept", "screen": "story_hub"}
    ctrl_sb = [{"number": 1, "label": "Accept", "source": "choice"}]
    tbl_sb = PresentedTable.from_dict(
        {"decision": dec, "controls": ctrl_sb, "delivered": [decision_target_key(story_btn)], "interactions": [story_btn]}
    )
    assert ar._shown_partial_target(tbl_sb, story_btn) is True
    tbl_sb_undeliv = PresentedTable.from_dict(
        {"decision": dec, "controls": ctrl_sb, "delivered": [], "interactions": [story_btn]}
    )
    assert ar._shown_partial_target(tbl_sb_undeliv, story_btn) is False

    choice_no_src = {"type": "choice", "display_label": "North"}
    tbl_ch = PresentedTable.from_dict(
        {
            "decision": dec,
            "controls": [{"number": 1, "label": "North", "source": "choice"}],
            "delivered": [{"number": 1, "label": "North", "source": "choice"}],
            "interactions": [choice_no_src],
        }
    )
    assert ar._shown_partial_target(tbl_ch, choice_no_src) is True


def test_ar15_selector_parse_initial_presentedtable_validate() -> None:
    p_bool = _parse_initial(
        target=True,
        params={},
        default_wait=True,
        operation="act",
        presented=PresentedTable(),
        instance_id="i1",
        reset_generation=0,
        last_rendered_epoch=None,
    )
    assert p_bool.is_numeric is False

    r_in = _validate_pre_act(
        is_numeric=True,
        operation="act",
        presented=PresentedTable(),
        pre_state_result={"_data": {"pending": {"type": "input"}}},
        last_rendered_epoch=None,
        current_epoch=("i1", 0),
    )
    assert r_in is not None and "a text prompt" in r_in["error"]

    choice_start_state = {
        "_data": {
            "_lifecycle": {"context": "main_menu"},
            "pending": {"type": "choice", "choices": [{"label": "New Game", "index": 1}]},
        }
    }
    assert _detect_start(
        operation="act",
        is_numeric=True,
        idx=1,
        target_str="1",
        pre_state_result=choice_start_state,
        pre_data=choice_start_state["_data"],
    ) is True
    assert _detect_start(
        operation="act",
        is_numeric=False,
        idx=None,
        target_str="Continue",
        pre_state_result=choice_start_state,
        pre_data=choice_start_state["_data"],
    ) is False

    it_a = {"id": "x1", "source": "button", "display_label": "One"}
    assert ar._bind_snapshot_expected_interaction(
        expected_snapshot=None, expected_interaction=None, pre_data={"_interactions": [it_a]}, target_str="x1"
    ) is None
    assert ar._bind_snapshot_expected_interaction(
        expected_snapshot={"s": 1}, expected_interaction=None, pre_data={"_interactions": [it_a]}, target_str="x1"
    ) == interaction_fingerprint(it_a)


def test_ar15_selector_presentation_resolve_drag_reason() -> None:
    src_d = {"id": "d-src", "source": "input", "display_label": "2", "operations": ["drag_source"]}
    dst_d = {"id": "d-dst", "source": "input", "display_label": "Tray", "operations": ["drop_target"]}
    dec_d = {"request_id": None, "surface": "sd", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}
    ctrls_d = [
        {"number": 1, "id": "d-src", "label": "2", "source": "input"},
        {"number": 2, "id": "d-dst", "label": "Tray", "source": "input"},
    ]
    tbl_d = PresentedTable.from_dict(
        {"decision": dec_d, "controls": ctrls_d, "delivered": ctrls_d, "interactions": [src_d, dst_d]}
    )
    pd_d = {"_controls": ctrls_d, "_interactions": [src_d, dst_d]}
    set_presentation(pd_d, snapshot={"sd": 1}, decision=dec_d)

    _, r_drag_conf = _resolve_drag(
        params={"source": "2", "drop_target": "Tray"},
        table=tbl_d,
        pre_data=pd_d,
        pre_state_result=None,
        read_actionable_snapshot={"sd": 1},
        pre_actionable_snapshot={"sd": 1},
        expected_decision=dec_d,
        expected_epoch=("i1", 0),
        current_epoch=("i1", 0),
        expected_snapshot={"sd": 1},
        do_wait=True,
    )
    assert r_drag_conf is not None and r_drag_conf["reason"] == "ambiguous_digit_target"

    _, r_drag_lbl_id = _resolve_drag(
        params={"source": "d-src", "drop_target": "Tray", "by": "label"},
        table=tbl_d,
        pre_data=pd_d,
        pre_state_result=None,
        read_actionable_snapshot={"sd": 1},
        pre_actionable_snapshot={"sd": 1},
        expected_decision=dec_d,
        expected_epoch=("i1", 0),
        current_epoch=("i1", 0),
        expected_snapshot={"sd": 1},
        do_wait=True,
    )
    assert r_drag_lbl_id is not None and r_drag_lbl_id["input_started"] is False and r_drag_lbl_id["release_delivered"] is False


def test_ar15_numeric_and_label_resolution_deep_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vnflight import format as fmt_mod

    monkeypatch.setattr(fmt_mod, "presented_controls", lambda data, _res=None: list(data.get("_controls") or []))
    dec = {"request_id": "r1", "surface": "s1", "instance_id": "i1", "reset_generation": 0, "target_occurrences": {}}
    c_row = [{"number": 1, "label": "Attack", "source": "choice", "index": 1}]
    c_itr = {"type": "choice", "display_label": "Attack", "index": 1}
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

    # Duplicate choice interactions without index -> numbered_identity_mismatch.
    dup_itrs = [{"type": "choice", "display_label": "Attack"}, {"type": "choice", "display_label": "Attack"}]
    _, r_mm, fb_mm = _num(pre_data=dict(pd, _interactions=dup_itrs))
    assert r_mm is not None and r_mm["reason"] == "numbered_identity_mismatch" and r_mm["_stale_numeric_act"] is True and fb_mm is False

    # Control changed label at number 1 -> stale_numbered_surface.
    _, r_chg, fb_chg = _num(pre_data=dict(pd, _controls=[{"number": 1, "label": "Flee", "source": "choice"}]))
    assert r_chg is not None and r_chg["reason"] == "stale_numbered_surface" and r_chg["_stale_numeric_act"] is True and fb_chg is False

    # Operation mismatch -> unsupported_operation.
    _, r_op, fb_op = _num(operation="adjust")
    assert r_op is not None and r_op["reason"] == "unsupported_operation" and fb_op is False

    # Unmapped button & duplicate idless button label.
    b_row = [{"number": 1, "label": "Ping", "source": "button"}]
    tbl_b = PresentedTable.from_dict({"decision": dec, "controls": b_row, "delivered": b_row, "interactions": []})
    _, r_unmap, fb_unmap = _num(
        table=tbl_b,
        pre_data=dict(pd, _controls=b_row, _interactions=[{"id": "other", "source": "button", "display_label": "Pong"}]),
    )
    assert r_unmap is not None and r_unmap["_unmapped_numbered_button"] is True and fb_unmap is False

    b_dup = [{"number": 1, "label": "Ping", "source": "button"}, {"number": 2, "label": "Ping", "source": "button"}]
    tbl_bdup = PresentedTable.from_dict({"decision": dec, "controls": b_dup, "delivered": b_dup, "interactions": []})
    _, r_amb, fb_amb = _num(table=tbl_bdup, pre_data=dict(pd, _controls=b_dup, _interactions=[]))
    assert r_amb is not None and r_amb["ok"] is False and "unambiguous" in r_amb["error"] and fb_amb is False

    # Seen-mode updates expected_snapshot when no decision exists and target rewrites to non-numeric.
    pd_seen_nodec = {"_controls": b_row, "_interactions": []}
    p_seen, e_seen, _ = _num(
        table=tbl_b,
        pre_data=pd_seen_nodec,
        seen_follow_result=True,
        seen_number=1,
    )
    assert e_seen is None and p_seen is not None and p_seen.expected_snapshot is None


def test_ar15_label_info_stem_closed_section_and_id_collision_branches() -> None:
    info_itr = {"id": "inf-1", "source": "button", "type": "info", "category": "info", "display_label": "Gold Reserves", "disabled": True}
    nav_itr = {"id": "nav-1", "source": "button", "type": "nav", "category": "navigation", "display_label": "World Map", "enabled": True}
    dec = {"request_id": None, "timeline_serial": 1, "interaction_owner": "hub", "epoch": 1, "instance_id": "i1", "reset_generation": 0, "surface": "s1", "target_occurrences": {}}
    tbl = PresentedTable.from_dict(
        {
            "decision": dec,
            "controls": [{"number": 1, "id": "nav-1", "label": "World Map", "source": "button"}],
            "delivered": [{"number": 1, "id": "nav-1", "label": "World Map", "source": "button"}],
            "interactions": [info_itr, nav_itr],
            "closed_sections": [
                {
                    "cat": "navigation",
                    "header": "Navigation",
                    "members": [{"number": 9, "id": "nav-1", "label": "World Map"}],
                }
            ],
        }
    )
    live = {"decision": dec, "game_state": {"interactions": [info_itr, nav_itr]}}

    # Information stem refusal with navigation hint.
    _, r_stem, _ = _resolve_label(
        raw_target="Reserve",
        target_str="Reserve",
        by="auto",
        operation="act",
        do_wait=True,
        starts_timeline=False,
        table=tbl,
        pre_data={"_interactions": [info_itr, nav_itr]},
        pre_state_result={},
        expected_snapshot=None,
        expected_interaction=None,
        expected_epoch=("i1", 0),
        current_epoch=("i1", 0),
        live_state=live,
        shown_fence_record=None,
        last_shown_decision=dec,
        decision_prefix_delivered=True,
    )
    assert r_stem is not None and r_stem["reason"] == "target_not_visible" and r_stem["_target_not_visible_at_act"] is True
    assert "World Map" in r_stem["error"]

    # Partial match on closed section -> closed_section_refusal.
    _, r_closed, _ = _resolve_label(
        raw_target="World",
        target_str="World",
        by="auto",
        operation="act",
        do_wait=True,
        starts_timeline=False,
        table=tbl,
        pre_data={"_interactions": [nav_itr]},
        pre_state_result={},
        expected_snapshot=None,
        expected_interaction=None,
        expected_epoch=("i1", 0),
        current_epoch=("i1", 0),
        live_state={"decision": dec, "game_state": {"interactions": [nav_itr]}},
        shown_fence_record=None,
        last_shown_decision=dec,
        decision_prefix_delivered=True,
    )
    assert r_closed is not None and "Navigation" in r_closed["error"]

    # Label colliding with another row's id without its own id -> label_identity_unavailable.
    idless_colliding = {"source": "choice", "type": "choice", "display_label": "nav-1", "enabled": True}
    _, r_coll, _ = _resolve_label(
        raw_target="nav-1",
        target_str="nav-1",
        by="label",
        operation="act",
        do_wait=True,
        starts_timeline=False,
        table=PresentedTable(),
        pre_data={"_interactions": [idless_colliding, nav_itr]},
        pre_state_result={},
        expected_snapshot=None,
        expected_interaction=None,
        expected_epoch=("i1", 0),
        current_epoch=("i1", 0),
        live_state={"decision": dec, "game_state": {"interactions": [idless_colliding, nav_itr]}},
        shown_fence_record=None,
        last_shown_decision=dec,
        decision_prefix_delivered=True,
    )
    assert r_coll is not None and r_coll["reason"] == "label_identity_unavailable"


# ---------------------------------------------------------------------------
# AR16: handlers.py caller-seam verification (zero surviving seam drops)
# ---------------------------------------------------------------------------


