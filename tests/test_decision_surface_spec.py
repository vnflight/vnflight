"""Contract specification and state-machine tests for ``decision.py`` & ``action_surface.py``.

Covers every decision-lease, drag-endpoint, overlay-coverage, playback-hold,
choice/button projection, refusal-diff, and signature contract with zero sleeps
and zero HTTP servers:

- A1: ``choice_surface_matches_request`` & ``decision_interactions``
- A2: ``interaction_fingerprint`` & ``decision_target_key``
- A3: ``DecisionRef``, ``decision_still_valid``, ``decision_change`` &
  ``DecisionLeaseStateMachine``
- A4: ``drag_request_endpoints``
- A5: ``modal_overlay_tags``, ``surface_overlay_state`` & ``action_screen_signature``
- A6: ``selectable_row``, ``enabled_button_content``, ``has_new_actionable_button``,
  ``is_interaction_successor`` & ``has_new_actionable_choice_button``
- A7: ``auto_reading_line``, ``line_held_by_playback`` & ``line_awaits_click``
- A8: Choice/bridge/presented projections, ``presentation_chrome``,
  ``playback_shortcut``, ``presentation_information``, ``decision_surface_rows``,
  ``describe_surface_change``, ``request_decision_id``, actionable signatures,
  and ``GameState`` / ``BridgeClient`` delegator contracts.
"""
from __future__ import annotations

import json

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from vnflight.action_surface import (
    _is_choice_row,
    _serialize_surface,
    action_request_signature,
    action_screen_signature,
    actionable_request_content_signature,
    actionable_request_signature,
    actionable_request_surface,
    actionable_screen_signature,
    auto_reading_line,
    choice_screen_content_signature,
    decision_surface_rows,
    describe_surface_change,
    drag_request_endpoints,
    enabled_button_content,
    enabled_button_content_signature,
    has_new_actionable_button,
    has_new_actionable_choice_button,
    is_interaction_successor,
    line_awaits_click,
    line_held_by_playback,
    modal_overlay_tags,
    normalize_choice_content_label,
    playback_shortcut,
    presentation_chrome,
    presentation_information,
    project_bridge_actionable_items,
    project_choice_content_items,
    project_presented_actionable_items,
    request_decision_id,
    selectable_row,
    surface_overlay_state,
)
from vnflight.bridge import GameState
from vnflight.client import _project_actionable_items as client_project_items
from vnflight.decision import (
    DecisionRef,
    choice_surface_matches_request,
    decision_change,
    decision_interactions,
    decision_still_valid,
    decision_target_key,
    interaction_fingerprint,
)


# ---------------------------------------------------------------------------
# A1: choice_surface_matches_request & decision_interactions
# ---------------------------------------------------------------------------


def test_a1_choice_surface_matches_request():
    assert choice_surface_matches_request({"id": "r1"}, {"choice_request_id": "r1", "_seq": 1}) is True
    assert choice_surface_matches_request({"id": "r1", "_seq": 1}, {"choice_request_id": "r2", "_seq": 5}) is False
    assert choice_surface_matches_request({"id": "r1", "_seq": 5}, {"_seq": 4}) is False
    assert choice_surface_matches_request({"id": "r1", "_seq": 5}, {"_seq": 5}) is True
    assert choice_surface_matches_request({"id": "r1", "_seq": 5}, {"_seq": 6}) is True
    # Bool or missing _seq never rejects unowned scrape as stale.
    assert choice_surface_matches_request({"id": "r1", "_seq": True}, {"_seq": 0}) is True
    assert choice_surface_matches_request({"id": "r1", "_seq": 5}, {"_seq": False}) is True


def test_a1_decision_interactions_branches():
    hud_btn = {"id": "hud:map", "source": "button", "type": "nav", "display_label": "Map"}
    scr_choice = {"id": "c1", "source": "choice", "type": "choice", "display_label": "Yes"}

    # 1. Explicit canonical empty interactions withdraws raw_screen interactions.
    assert decision_interactions({
        "game_state": {"interactions": []},
        "screen": {"interactions": [hud_btn]},
    }) == []
    # Before game_state carries interactions, falls back to raw_screen interactions.
    assert decision_interactions({
        "game_state": {},
        "screen": {"interactions": [hud_btn]},
    }) == [hud_btn]

    # 2. Covered surface, modal_overlay_screens, or suspended/stale lifecycle returns screen rows only.
    pending_with_rows = {
        "id": "m1",
        "type": "choice_request",
        "choices": ["A", "B"],
        "interactions": [{"id": "p1", "source": "choice", "type": "choice", "display_label": "A"}],
    }
    assert decision_interactions({
        "game_state": {"interactions": [hud_btn], "choices_covered": True},
        "pending_request": pending_with_rows,
    }) == [hud_btn]
    assert decision_interactions({
        "game_state": {"interactions": [hud_btn], "modal_overlay_screens": ["confirm"]},
        "pending_request": pending_with_rows,
    }) == [hud_btn]
    assert decision_interactions({
        "context": {"context": "game_menu", "_seq": 5},
        "game_state": {"interactions": [hud_btn]},
        "pending_request": dict(pending_with_rows, _seq=2),
    }) == [hud_btn]
    assert decision_interactions({
        "context": {"context": "main_menu", "_seq": 5},
        "game_state": {"interactions": [hud_btn], "screen_buttons": [{"label": "Start", "actions": ["Start"]}]},
        "pending_request": dict(pending_with_rows, _seq=2),
    }) == [hud_btn]

    # 3. Explicitly owned scrape matching pending["id"] returns screen rows directly.
    assert decision_interactions({
        "game_state": {"interactions": [hud_btn, scr_choice], "choice_request_id": "m1"},
        "pending_request": pending_with_rows,
    }) == [hud_btn, scr_choice]

    # 4. Unowned/pre-scrape request carrying canonical interactions list returns pending["interactions"].
    assert decision_interactions({
        "game_state": {"interactions": [hud_btn]},
        "pending_request": pending_with_rows,
    }) == pending_with_rows["interactions"]

    # 5. Request without interactions list reuses screen_choices ONLY when enabled non-caption labels match!
    matched_screen = [
        hud_btn,
        {"id": "cap", "source": "choice", "type": "choice", "display_label": "Prompt", "caption": True},
        {"id": "dis", "source": "choice", "type": "choice", "display_label": "Locked", "disabled": True},
        {"id": "s1", "source": "choice", "type": "choice", "display_label": "East"},
        {"id": "s2", "type": "choice", "label": "West"},
    ]
    out_reused = decision_interactions({
        "game_state": {"interactions": matched_screen},
        "pending_request": {"id": "m2", "type": "choice", "choices": [{"label": "East"}, "West"]},
    })
    assert out_reused[0] == hud_btn
    assert [r["id"] for r in out_reused[1:]] == ["cap", "dis", "s1", "s2"]

    # 6. Mismatched screen_choices synthesizes _request_only rows instead of borrowing outer-menu labels!
    out_synth = decision_interactions({
        "game_state": {"interactions": [hud_btn, scr_choice]},
        "pending_request": {"id": "m3", "type": "choice_request", "choices": [{"id": "custom", "label": "North"}, "South"]},
    })
    assert out_synth[0] == hud_btn
    assert out_synth[1:] == [
        {"id": "custom", "display_label": "North", "source": "choice", "type": "choice", "index": 1, "_request_only": True},
        {"id": "2", "display_label": "South", "source": "choice", "type": "choice", "index": 2, "_request_only": True},
    ]

    # Button with type="choice" and source="button" is NOT treated as a story choice to strip.
    btn_choice = {"id": "b1", "source": "button", "type": "choice", "display_label": "Card"}
    out_keep_btn = decision_interactions({
        "game_state": {"interactions": [btn_choice]},
        "pending_request": {"id": "m4", "type": "choice_request", "choices": ["Pick"]},
    })
    assert out_keep_btn[0] == btn_choice and out_keep_btn[1]["_request_only"] is True

    # Non-choice input_request or empty choice_request returns screen rows without synthesizing choices.
    assert decision_interactions({
        "game_state": {"interactions": [hud_btn]},
        "pending_request": {"id": "inp1", "type": "input_request", "prompt": "Name?"},
    }) == [hud_btn]
    assert decision_interactions({
        "game_state": {"interactions": [hud_btn]},
        "pending_request": {"id": "empty", "type": "choice_request", "choices": []},
    }) == [hud_btn]


# ---------------------------------------------------------------------------
# A2 & A3: Fingerprints, DecisionRef, decision_change & Lease State Machine
# ---------------------------------------------------------------------------


def test_a2_a3_interaction_fingerprint_control_operations():
    ops = ["drag_source", "drop_target"]
    drag_row = {
        "id": "d1", "display_label": "Gem", "screen": "board", "type": "drag",
        "source": "button", "choice_index": None, "action_strs": ["Drag"],
        "annotation": "red", "binding_revision": 3, "binding_support": "snapshot",
        "control_id": "input:gem", "operations": ops, "extra_ignored": 99,
    }
    fp = interaction_fingerprint(drag_row)
    assert fp["control_id"] == "input:gem" and fp["operations"] == ops and fp["operations"] is not ops
    assert "extra_ignored" not in fp
    non_drag = dict(drag_row, type="button")
    assert "control_id" not in interaction_fingerprint(non_drag)
    drag_tuple_ops = dict(drag_row, operations=("drag_source",))
    assert interaction_fingerprint(drag_tuple_ops)["operations"] == ("drag_source",)


def test_a2_a3_interaction_fingerprint_decision_target():
    btn = {"id": "b1", "display_label": "Çağrı", "screen": "hud", "type": "other", "source": "button"}
    choice = {"id": "c1", "display_label": "Yes", "screen": "choice", "type": "choice", "source": "choice"}
    btn_fp = interaction_fingerprint(btn)
    btn_key = decision_target_key(btn_fp)
    import hashlib
    assert btn_key == hashlib.sha256(
        json.dumps(btn_fp, sort_keys=True, ensure_ascii=True).encode("ascii")
    ).hexdigest()

    base_binding = {
        "instance_id": "inst-1",
        "reset_generation": 0,
        "epoch": 1,
        "timeline_serial": 2,
        "shim_instance": "shim-a",
        "interaction_owner": "owner-1",
        "request_id": "req-1",
        "surface": "surf-1",
        "target_occurrences": {btn_key: 4},
    }

    # 1. Timeline mismatch retires even dispatched leases; dispatched=True ignores post-dispatch surface churn.
    ref_plain = DecisionRef.from_binding(base_binding)
    assert decision_change(ref_plain, dict(base_binding, timeline_serial=3), dispatched=True) == "timeline"
    assert decision_still_valid(ref_plain, dict(base_binding, request_id="req-2", target_occurrences=None), dispatched=True) is True

    # 2. Missing occurrence evidence (on ref or live).
    no_occ_ref = DecisionRef.from_binding(dict(base_binding, target_occurrences=None))
    assert decision_change(no_occ_ref, base_binding, presentation_only=True) == "occurrence_evidence_missing"
    assert decision_change(ref_plain, dict(base_binding, target_occurrences=None), presentation_only=True) == "occurrence_evidence_missing"

    # 3. Interaction owner mismatch.
    assert decision_change(ref_plain, dict(base_binding, interaction_owner="owner-2")) == "interaction_owner"

    # 4. Unselected / numbered presentation checks: request, surface, occurrences vs presentation_only.
    assert decision_change(ref_plain, dict(base_binding, request_id="req-2")) == "request"
    assert decision_change(ref_plain, dict(base_binding, surface="surf-2")) == "surface"
    changed_occ = dict(base_binding, target_occurrences={btn_key: 5})
    assert decision_change(ref_plain, changed_occ, presentation_only=False) == "occurrences"
    assert decision_change(ref_plain, changed_occ, presentation_only=True) is None

    # 5. Selected button target (numbered=False): ignores request/surface changes on neighbor menu, checks own occurrence & unique match!
    ref_btn = DecisionRef.from_binding(base_binding, target=btn_fp, numbered=False)
    live_new_menu = dict(base_binding, request_id="req-99", surface="surf-99")
    assert decision_change(ref_btn, live_new_menu, interactions=[btn]) is None
    assert decision_change(ref_btn, live_new_menu, interactions=[]) == "target_matches 0"
    assert decision_change(ref_btn, live_new_menu, interactions=[btn, dict(btn)]) == "target_matches 2"
    assert decision_change(ref_btn, dict(live_new_menu, target_occurrences={}), interactions=[btn]) == "target_occurrence 4 -> None"
    ref_btn_unshown = DecisionRef.from_binding(dict(base_binding, target_occurrences={}), target=btn_fp, numbered=False)
    assert decision_change(ref_btn_unshown, live_new_menu, interactions=[btn]) == "target_occurrence_not_shown"

    # 6. Numbered button target ALSO requires unchanged request and surface.
    ref_btn_num = DecisionRef.from_binding(base_binding, target=btn_fp, numbered=True)
    assert decision_change(ref_btn_num, dict(base_binding, surface="surf-2"), interactions=[btn]) == "surface"

    # 7. Selected choice target (source="choice" or source=None + type="choice"): pinned by request_id, not button target_occurrences!
    for ch_row in (choice, {"id": "c2", "display_label": "No", "type": "choice"}):
        ch_fp = interaction_fingerprint(ch_row)
        ref_ch = DecisionRef.from_binding(dict(base_binding, target_occurrences={}), target=ch_fp, numbered=False)
        assert decision_change(ref_ch, dict(base_binding, target_occurrences={}), interactions=[ch_row]) is None
        assert decision_change(ref_ch, dict(base_binding, request_id="req-other", target_occurrences={}), interactions=[ch_row]) == "request"


class DecisionLeaseStateMachine(RuleBasedStateMachine):
    """Stateful model checking pre-dispatch vs post-dispatch decision lease validity."""

    def __init__(self) -> None:
        super().__init__()
        self.btn = {"id": "b1", "display_label": "Map", "screen": "hud", "type": "nav", "source": "button", "binding_revision": 1}
        self.key = decision_target_key(interaction_fingerprint(self.btn))
        self.live = {
            "instance_id": "g1",
            "reset_generation": 0,
            "epoch": 0,
            "timeline_serial": 1,
            "shim_instance": "s1",
            "interaction_owner": "o1",
            "request_id": "r1",
            "surface": "surf1",
            "target_occurrences": {self.key: 1},
        }
        self.captured_binding = dict(self.live, target_occurrences=dict(self.live["target_occurrences"]))
        self.timeline_moved = False
        self.owner_moved = False
        self.request_moved = False
        self.surface_moved = False
        self.occ_moved = False

    @rule()
    def bump_timeline(self) -> None:
        self.live["timeline_serial"] += 1
        self.timeline_moved = True

    @rule()
    def bump_owner(self) -> None:
        self.live["interaction_owner"] = self.live["interaction_owner"] + "x"
        self.owner_moved = True

    @rule()
    def bump_request(self) -> None:
        self.live["request_id"] = self.live["request_id"] + "n"
        self.request_moved = True

    @rule()
    def bump_surface(self) -> None:
        self.live["surface"] = self.live["surface"] + "s"
        self.surface_moved = True

    @rule()
    def bump_occurrence(self) -> None:
        self.live["target_occurrences"] = {self.key: self.live["target_occurrences"][self.key] + 1}
        self.occ_moved = True

    @invariant()
    def lease_rules_hold(self) -> None:
        fp = interaction_fingerprint(self.btn)
        ref_dispatched = DecisionRef.from_binding(self.captured_binding, target=fp, numbered=True)
        assert decision_still_valid(ref_dispatched, self.live, interactions=[self.btn], dispatched=True) == (not self.timeline_moved)

        ref_unnumbered = DecisionRef.from_binding(self.captured_binding, target=fp, numbered=False)
        expected_unnumbered = not (self.timeline_moved or self.owner_moved or self.occ_moved)
        assert decision_still_valid(ref_unnumbered, self.live, interactions=[self.btn]) == expected_unnumbered

        ref_numbered = DecisionRef.from_binding(self.captured_binding, target=fp, numbered=True)
        expected_numbered = expected_unnumbered and not (self.request_moved or self.surface_moved)
        assert decision_still_valid(ref_numbered, self.live, interactions=[self.btn]) == expected_numbered


TestDecisionLeaseStateMachine = DecisionLeaseStateMachine.TestCase
TestDecisionLeaseStateMachine.settings = settings(max_examples=50, stateful_step_count=15, deadline=None)


# ---------------------------------------------------------------------------
# A4 - A8: action_surface.py complete contract suite
# ---------------------------------------------------------------------------


def test_a4_drag_request_endpoints_validation():
    src = {
        "id": "card:1", "display_label": "Ace", "screen": "table", "type": "drag",
        "source": "button", "binding_revision": 1, "binding_support": "snapshot",
        "control_id": "input:card1", "operations": ["drag_source"],
    }
    dst = {
        "id": "slot:1", "display_label": "Pile", "screen": "table", "type": "drag",
        "source": "button", "binding_revision": 2, "binding_support": "snapshot",
        "control_id": "input:slot1", "operations": ["drop_target"],
    }
    valid_args = {
        "id": "card:1",
        "expected_interaction": interaction_fingerprint(src),
        "target_id": "slot:1",
        "expected_target_interaction": interaction_fingerprint(dst),
    }
    assert drag_request_endpoints(valid_args, [src, dst]) == (src, dst)

    # Every rejection condition must return None cleanly.
    bad_cases = [
        (dict(valid_args, expected_interaction="not-a-dict"), [src, dst]),
        (dict(valid_args, id=123), [src, dst]),
        (dict(valid_args, expected_interaction={}), [src, dst]),
        (dict(valid_args, id="other"), [src, dst]),
        (valid_args, [src]),  # missing dst
        (valid_args, [src, dst, dict(dst)]),  # duplicate dst
        (valid_args, [dict(src, operations=["drop_target"]), dst]),  # wrong role
        (valid_args, [dict(src, type="button"), dst]),
    ]
    for bad_rev in (0, -1, True, None, "1"):
        s_bad = dict(src, binding_revision=bad_rev)
        bad_cases.append((dict(valid_args, expected_interaction=interaction_fingerprint(s_bad)), [s_bad, dst]))
    for key, val in [
        ("binding_support", "live"),
        ("disabled", True),
        ("is_disabled", True),
        ("caption", True),
        ("is_caption", True),
        ("control_id", "button:card1"),
        ("control_id", None),
    ]:
        s_bad = dict(src, **{key: val})
        bad_cases.append((dict(valid_args, expected_interaction=interaction_fingerprint(s_bad)), [s_bad, dst]))
    # Same control_id or same id across endpoints rejected.
    dst_same_ctrl = dict(dst, control_id="input:card1")
    bad_cases.append((dict(valid_args, expected_target_interaction=interaction_fingerprint(dst_same_ctrl)), [src, dst_same_ctrl]))
    both_roles = dict(src, operations=["drag_source", "drop_target"])
    fp_both = interaction_fingerprint(both_roles)
    bad_cases.append(({"id": "card:1", "expected_interaction": fp_both, "target_id": "card:1", "expected_target_interaction": fp_both}, [both_roles]))

    for args, rows in bad_cases:
        assert drag_request_endpoints(args, rows) is None


def test_a5_modal_tags_surface_overlay_state_and_action_screen_signature():
    assert modal_overlay_tags(None) == []
    assert modal_overlay_tags({"modal_overlay_screens": ["a", "", "b", "a"]}) == ["a", "b"]
    # _serialize_surface preserves non-ASCII characters (ensure_ascii=False) and sorts keys deterministically.
    assert _serialize_surface({"b": "Çağrı", "a": 1}) == '{"a": 1, "b": "Çağrı"}'
    assert isinstance(_serialize_surface({1, 2}), str)

    # Newer screen_content covering choices withdraws immediately; newer uncovered screen waits for game_state!
    assert surface_overlay_state(
        {"_seq": 5, "choices_covered": False},
        {"_seq": 6, "overlay_active": True},
    )[0] is True
    assert surface_overlay_state(
        {"_seq": 5, "choices_covered": True},
        {"_seq": 6, "choices_covered": False},
    ) == (True, {"_seq": 5, "choices_covered": True})
    assert surface_overlay_state({"_seq": 5, "choices_covered": False}, {"_seq": 5, "overlay_active": True})[0] is False
    assert surface_overlay_state({"_seq": 5, "overlay_active": True}, None)[0] is True
    assert surface_overlay_state({}, {"modal_screens": ["confirm"]})[0] is True
    assert surface_overlay_state({}, {"texts": ["hello"]}, None) == (False, {"texts": ["hello"]})
    assert surface_overlay_state({}, None, {"id": "p1"}) == (False, {"id": "p1"})
    assert surface_overlay_state({}, None, {"choices_covered": True})[0] is True
    assert surface_overlay_state({}, None, None) == (False, {})

    assert action_screen_signature(None) == ""
    assert action_screen_signature({}) == ""
    assert json.loads(action_screen_signature({"interactions": None, "screen_buttons": None, "choices": None})) == {
        "interactions": [], "screen_buttons": [], "choices": [],
    }
    s1 = {"interactions": [{"id": "1", "label": "Go", "_auto_advancing": True}, "raw"], "choices": ["Go"]}
    s2 = {"interactions": [{"id": "1", "label": "Go"}, "raw"], "choices": ["Go"]}
    assert action_screen_signature(s1) == action_screen_signature(s2)
    assert "modal_overlay_screens" not in json.loads(action_screen_signature(s1))
    assert json.loads(action_screen_signature(dict(s1, modal_overlay_screens=["m"])))["modal_overlay_screens"] == ["m"]


def test_a6_selectable_button_content_and_successor_rules():
    assert normalize_choice_content_label(42) == 42
    assert normalize_choice_content_label("  Ask   ARIA  ") == "Ask ARIA"

    assert selectable_row({"label": "Ok"}) is True
    for flag in ("hidden", "caption", "is_caption", "disabled", "is_disabled"):
        assert selectable_row({flag: True}) is False

    scr = {
        "interactions": [
            "bad",
            {"source": "choice", "type": "choice", "label": "ChoiceNotBtn"},
            {"source": "button", "type": "nav", "label": "   "},
            {"source": "button", "type": "nav", "label": "Back", "disabled": True},
            {"source": "button", "type": "nav", "label": "  Menu ", "screen": "hud"},
            {"source": "button", "type": "topic", "display_label": "  Ask   more ", "screen": "dlg"},
        ]
    }
    assert enabled_button_content(None) == []
    assert enabled_button_content_signature(None) == ""
    assert enabled_button_content(scr) == [
        {"label": "Menu", "type": "nav", "screen": "hud"},
        {"label": "Ask more", "type": "topic", "screen": "dlg"},
    ]
    init_sig = enabled_button_content_signature({"interactions": [{"source": "button", "type": "other", "label": "Old", "screen": "s"}]})
    assert has_new_actionable_button(scr, "not-json") is False
    assert has_new_actionable_button(scr, "[]") is False
    # Only a nav button added -> NOT a successor; non-nav topic button added -> True!
    nav_only = {"interactions": [{"source": "button", "type": "nav", "label": "Menu", "screen": "hud"}]}
    assert has_new_actionable_button(nav_only, init_sig) is False
    assert has_new_actionable_button(scr, init_sig) is True

    # is_interaction_successor
    ctrl_row = {"id": "b1", "source": "button", "type": "other", "screen": "dlg", "display_label": "Next", "action_names": ["Return"]}
    assert is_interaction_successor(1, {"interaction_serial": 2, "awaited_screens": ["dlg"], "interactions": [ctrl_row]}) is True
    assert is_interaction_successor(2, {"interaction_serial": 2, "awaited_screens": ["dlg"], "interactions": [ctrl_row]}) is False
    assert is_interaction_successor(True, {"interaction_serial": 2, "awaited_screens": ["dlg"], "interactions": [ctrl_row]}) is False
    assert is_interaction_successor(1, {"interaction_serial": False, "awaited_screens": ["dlg"], "interactions": [ctrl_row]}) is False
    assert is_interaction_successor(1, {"interaction_serial": 2, "awaited_screens": [], "interactions": [ctrl_row]}) is False
    assert is_interaction_successor(1, {"interaction_serial": 2, "awaited_screens": ["dlg"], "_auto_advancing": True, "interactions": [ctrl_row]}) is False
    assert is_interaction_successor(1, {"interaction_serial": 2, "awaited_screens": ["other"], "interactions": [ctrl_row]}) is False
    choice_on_other = dict(ctrl_row, type="choice", screen="other")
    assert is_interaction_successor(1, {"interaction_serial": 2, "awaited_screens": ["dlg"], "interactions": [choice_on_other]}) is True

    # has_new_actionable_choice_button
    assert has_new_actionable_choice_button(scr, "bad", "{}") is False
    assert has_new_actionable_choice_button(scr, "[]", "{}") is False
    assert has_new_actionable_choice_button(scr, "{}", "{}") is False
    before_scr = action_screen_signature({
        "interactions": [{"label": "Locked", "disabled": True}, {"label": "Ask more"}],
        "choices": ["Existing"],
    })
    before_req = action_request_signature({"choices": [{"label": "Other"}]})
    assert has_new_actionable_choice_button(scr, before_scr, before_req) is False
    assert has_new_actionable_choice_button(
        {"interactions": [{"source": "button", "type": "choice", "label": "Brand new", "screen": "dlg"}]},
        before_scr, before_req,
    ) is True


def test_a7_playback_line_predicates_truth_table():
    assert auto_reading_line(None) is False
    assert line_held_by_playback(None) is False
    assert line_awaits_click(None) is False

    # auto_reading_line requires line_awaits_click is True, no pause_reason, and (auto_advance_requested or native_afm_enabled).
    assert auto_reading_line({"line_awaits_click": True, "pause_reason": None, "auto_advance_requested": True}) is True
    assert auto_reading_line({"line_awaits_click": True, "pause_reason": None, "auto_advance_requested": False, "native_afm_enabled": True}) is True
    assert auto_reading_line({"line_awaits_click": 1, "pause_reason": None, "auto_advance_requested": True}) is False
    assert auto_reading_line({"line_awaits_click": True, "pause_reason": "rewind_hold", "auto_advance_requested": True}) is False
    assert auto_reading_line({"line_awaits_click": True, "pause_reason": None, "auto_advance_requested": False, "native_afm_enabled": False}) is False

    # line_held_by_playback requires auto_advance_requested is False, native_afm_enabled is not True, pause_reason is None.
    assert line_held_by_playback({"auto_advance_requested": False, "native_afm_enabled": False, "pause_reason": None}) is True
    assert line_held_by_playback({"auto_advance_requested": None, "native_afm_enabled": False, "pause_reason": None}) is False
    assert line_held_by_playback({"auto_advance_requested": False, "native_afm_enabled": True, "pause_reason": None}) is False
    assert line_held_by_playback({"auto_advance_requested": False, "native_afm_enabled": False, "pause_reason": "dialogue_revealing"}) is False

    assert line_awaits_click({"auto_advance_requested": False, "native_afm_enabled": False, "pause_reason": None, "line_awaits_click": True}) is True
    assert line_awaits_click({"auto_advance_requested": False, "native_afm_enabled": False, "pause_reason": None, "line_awaits_click": None}) is False


def test_a8_choice_screen_content_and_action_request_signatures():
    # Choice content & request signatures
    assert choice_screen_content_signature(None) == ""
    assert choice_screen_content_signature({"interactions": [{"type": "button", "label": "Save"}]}) == ""
    assert action_request_signature(None) == ""
    assert json.loads(action_request_signature({
        "id": "r1",
        "choices": ["Go"],
        "_seq": 9,
        "_set_at": 1.0,
        "_source_id": "s",
        "_source_seq": 2,
        "_source_ts": 3.0,
    })) == {"id": "r1", "choices": ["Go"]}
    assert actionable_screen_signature(None) == ""
    assert actionable_request_surface(None) == {}
    assert actionable_request_content_signature(None) == ""
    assert actionable_request_signature(None) == ""

    assert project_choice_content_items(["   raw  ", {"label": "  A  B ", "id": "volatile", "aliases": ("z", "  a  ")}]) == [
        "raw",
        {"label": "A B", "aliases": ["a", "z"]},
    ]
    for marker in (
        {"source": "choice", "label": "Go"},
        {"type": "choice", "label": "Go"},
        {"category": "choices", "label": "Go"},
        {"_category": "choices", "label": "Go"},
    ):
        assert choice_screen_content_signature({"interactions": [marker]}) != ""

    # presentation_chrome, playback_shortcut, presentation_information, project_presented_actionable_items
    assert presentation_chrome("bad") is False
    assert presentation_chrome({"screen": "quick_menu", "label": "Auto"}) is True
    assert presentation_chrome({"screen": "quick_menu", "label": "Auto", "category": "hud"}) is False
    assert presentation_chrome({"screen": "_focus_list", "label": "Q.Load", "actions": ["FileLoad"]}) is True

    assert playback_shortcut({"modal": True, "screen": "quick_menu"}) is False
    assert playback_shortcut({"category": "other", "screen": "quick_menu"}) is False
    assert playback_shortcut({"actions": ["ShowMenu"], "screen": "hud"}) is True
    assert playback_shortcut({"actions": ["Jump"], "screen": "quick_menu"}) is True
    assert playback_shortcut({"actions": ["Jump"], "screen": "hud"}) is False
    assert playback_shortcut({"screen": "_focus_list", "actions": ["ScrollToBottom", "ShowMenu"]}) is True
    assert playback_shortcut({"screen": "_focus_list", "actions": ["Jump", "ShowMenu"], "label": "History"}) is False
    assert playback_shortcut({"screen": "_focus_list", "actions": ["Skip"], "label": "Skip"}) is True

    assert presentation_information("bad") is False
    assert presentation_information({"source": "choice", "type": "choice", "category": "info"}) is False
    assert presentation_information({"id": "n1", "label": "Notice"}, {"id": "n1", "type": "info"}) is True
    assert presentation_information({"id": "n1", "type": "info", "label": "Notice"}) is True

    assert _is_choice_row({"source": "choice"}) is True
    assert _is_choice_row({"type": "choice"}) is True
    assert _is_choice_row({"source": "button", "type": "choice"}) is False


def test_a8_projections_project_presented_actionable_index():
    raw_items = [
        {"id": "c1", "source": "choice", "type": "choice", "label": "Pick", "index": 1},
        {"id": "b1", "source": "button", "type": "other", "label": "Act", "index": 5},
        {"id": "info1", "label": "Toast", "index": 6},
        {"id": "qm", "screen": "quick_menu", "label": "Skip", "index": 7},
    ]
    inter_rows = [{"id": "info1", "source": "button", "type": "info"}]
    presented = project_presented_actionable_items(raw_items, interactions=inter_rows)
    assert [r["id"] for r in presented] == ["c1", "b1"]
    assert presented[0]["index"] == 1 and "index" not in presented[1]

    # decision_surface_rows & describe_surface_change
    r_before = decision_surface_rows(
        {"interactions": [{"id": "a", "label": "Alpha"}, {"id": "b", "label": "Beta"}], "choices": ["raw"]},
        {"choices": [{"id": "c", "label": "Gamma"}]},
        project_bridge_actionable_items,
    )
    assert len(decision_surface_rows({"interactions": [{"id": str(i)} for i in range(10)]}, {}, project_bridge_actionable_items, limit=3)) == 3
    assert describe_surface_change(None, []) is None
    assert describe_surface_change(r_before, r_before) is None
    assert describe_surface_change(r_before, list(reversed(r_before))) == "row order"
    r_after = decision_surface_rows(
        {"interactions": [{"id": "a", "label": "AlphaChanged"}, {"id": "d", "label": "Delta"}], "choices": ["raw"]},
        {"choices": [{"id": "c", "label": "Gamma"}]},
        project_bridge_actionable_items,
    )
    diff = describe_surface_change(r_before, r_after)
    assert "added 'Delta'" in diff and "removed 'Beta'" in diff and "'AlphaChanged': label" in diff

    # request_decision_id precedence chain
    assert request_decision_id(None) is None
    assert request_decision_id({"id": "1", "reissued_from_request_id": "2", "reissue_root_request_id": "3", "logical_request_id": "4"}) == "4"
    assert request_decision_id({"id": "1", "reissued_from_request_id": "2", "reissue_root_request_id": "3"}) == "3"
    assert request_decision_id({"id": "1", "reissued_from_request_id": "2"}) == "2"
    assert request_decision_id({"id": "1"}) == "1"

    assert choice_screen_content_signature({"interactions": [{"type": "choice", "label": "Go"}], "choices": None}) != ""


def test_a8_projections_project_bridge_actionable_request():
    assert project_bridge_actionable_items(["raw_str", {"id": "1", "label": "Go", "ignored": 9}]) == [
        "raw_str", {"id": "1", "label": "Go"},
    ]
    assert actionable_request_surface({"choices": ["A"]}, project_items=lambda items: ["custom"]) == {
        "choices": ["custom"], "interactions": ["custom"], "promoted_buttons": ["custom"], "screen_buttons": ["custom"],
    }
    assert "type" not in actionable_request_surface({"choices": ["A"]})
    assert decision_surface_rows(None, None, project_bridge_actionable_items) == []
    many_before = decision_surface_rows({"interactions": [{"id": str(i), "label": f"L{i}"} for i in range(6)]}, None, project_bridge_actionable_items)
    many_after = decision_surface_rows({"interactions": [{"id": str(i), "label": f"X{i}"} for i in range(6)]}, None, project_bridge_actionable_items)
    assert len(describe_surface_change(many_before, many_after).split("; ")) == 4

    # GameState & BridgeClient delegator parity (absorbs test_action_surface.py)
    class LabelOnlyGameState(GameState):
        _ACTIONABLE_ITEM_FIELDS = frozenset({"label"})

    screen = {"interactions": [{"id": "u", "label": "Continue", "action_strs": ["Return(True)"]}], "modal_overlay_screens": ["m"]}
    assert LabelOnlyGameState._actionable_screen_signature(screen) == actionable_screen_signature(
        screen, item_fields=frozenset({"label"}),
    )

    class CustomizedGameState(GameState):
        @staticmethod
        def _normalize_choice_label(value):
            return f"<{value}>"

        @classmethod
        def _project_actionable_items(cls, items):
            return [{"custom_items": len(items or [])}]

        @classmethod
        def _actionable_request_surface(cls, request):
            return {"custom_request": request.get("id")}

    cs = {"interactions": [{"type": "choice", "label": "Continue"}]}
    assert json.loads(CustomizedGameState._choice_screen_content_signature(cs))["interactions"] == [
        {"label": "<Continue>", "type": "choice"},
    ]
    req = {"id": "req-1", "type": "choice_request"}
    assert json.loads(CustomizedGameState._actionable_request_content_signature(req)) == {"custom_request": "req-1"}
    assert json.loads(CustomizedGameState._actionable_request_signature(req)) == {"custom_request": "req-1", "request_id": "req-1"}
    assert client_project_items([{"id": "f:1", "label": "Go", "aliases": ["b", "a"], "annotation": "note"}]) == [
        {"label": "Go", "aliases": ["a", "b"]},
    ]
    sig_direct = json.loads(actionable_request_signature({"id": "r-direct", "type": "choice_request", "choices": ["One"]}))
    assert sig_direct["request_id"] == "r-direct"

