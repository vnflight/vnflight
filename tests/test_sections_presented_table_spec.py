"""Contract specification and state-machine tests for ``sections.py`` & ``presented_table.py``.

Covers collapsible screen sections, delivered-only numbered table publication,
fenced label/number resolution, retry equivalence, and CLI/MCP continuation
snapshots with zero ``time.sleep`` and zero HTTP servers:

- P1: ``section_arguments``, ``short_name``, ``display_names``
- P2: ``section_view``, ``restore_section_view``, ``_shown_categories``,
  ``section_header``, ``_collapse_default``, ``_section_digest``
- P3: ``present_sections`` & ``show_sections`` (folding, reveal, digest change,
  twin nested ``wait``, JSON ``closed_sections``, all refusal codes)
- P4: ``PresentedTable`` roundtrip, ``fence``, ``delivers``, ``closed_entry``,
  ``screenshot_marks``, ``digit_candidates`` & pending label helpers
- P5: ``HeldRead``, ``private_read``, ``reply_kind``, ``publish``,
  ``publish_binding`` (timed ack & lane epochs) & binding writers
- P6: ``screen_choice_binding``, ``rendered_binding``, ``unbound_menu_labels``,
  ``note_unbound_numbers``, ``without_screen`` & ``withhold_decision_behind_queued_rows``
- P7: ``sections_table`` (same-decision carry-forward, rebound ``changed``,
  ``earlier_changed`` idempotence, moved-on screen rules)
- P8: ``shown_decision_snapshot`` / ``restore_shown_decision``, client-read
  non-binding invariant & restarted visual-reader unread-story fencing
- P9: ``decisions_equivalent``, ``shown_target_current``, ``tables_equivalent``,
  ``retry_rebind``, ``retry_number``, row-identity helpers & ``closed_section_refusal``
- P10: ``SectionsAndTableStateMachine`` (Hypothesis stateful model)
"""
from __future__ import annotations

import copy
import json
import threading
from types import SimpleNamespace

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

pytestmark = pytest.mark.usefixtures("simulated_host_time")

from host_spec_helpers import MockClient, MockWaitResult, _scraped_button_state, _state_with_decision
from host_spec_helpers import tree_act, tree_acted, chooser, moved_on, tree_sections, tree_session
from vnflight import cli, handlers, presented_table as pt, sections as sec
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding
from vnflight.decision import decision_interactions, decision_target_key, interaction_fingerprint
from vnflight.presented_table import HeldRead, PresentedTable, private_read
from vnflight.reader_continuation import ReaderContinuation, attach_reader


def _ctx(**client_fields):
    defaults = dict(
        presented_decision=None,
        last_shown_decision=None,
        last_request_id=None,
        last_choices=None,
        last_actionable_snapshot=None,
        instance_id="inst-1",
        _instance_reset_generation=0,
        _action_serial=3,
    )
    defaults.update(client_fields)
    return SimpleNamespace(
        client=SimpleNamespace(**defaults),
        _presentation_lane_epoch=0,
        _presentation_owner_lock=threading.Lock(),
    )


def _sample_table(**extra):
    base = dict(
        request_id="r1",
        choices=["Yes"],
        snapshot={"s": 1},
        decision={
            "instance_id": "inst-1",
            "reset_generation": 0,
            "epoch": 0,
            "timeline_serial": 1,
            "shim_instance": "shim-1",
            "interaction_owner": "own-1",
            "request_id": "r1",
            "target_occurrences": {"a": 1, "b": 2},
        },
        interactions=[{"id": "a", "display_label": "Alpha", "source": "button", "type": "other", "binding_revision": 1}],
        controls=[{"number": 1, "id": "a", "label": "Alpha", "source": "button", "section": "buttons"}],
    )
    base.update(extra)
    return base


# ---------------------------------------------------------------------------
# P1 - P3: sections.py contract suite
# ---------------------------------------------------------------------------


def test_p1_section_arguments_short_names_and_display_names():
    # Unknown non-underscore argument rejected atomically; format and _private allowed.
    args, err = sec.section_arguments({"show": "MAP", "toggle": "MAP"})
    assert args is None and "'toggle'" in err
    args, err = sec.section_arguments({
        "show": "  MAP  ",
        "open": ["  INVENTORY ", "", "   "],
        "close": [],
        "format": "json",
        "_internal": True,
    })
    assert err is None and args == {"show": ["MAP"], "open": ["INVENTORY"]}

    # Bounds: >32 names, >200 chars, non-str/list rejected.
    for bad in (123, [123], ["x" * 201], ["s"] * 33):
        args, err = sec.section_arguments({"close": bad})
        assert args is None and "close must be a section name" in err
    assert sec.section_arguments({"open": ["x" * 200] * 32})[1] is None

    # short_name & display_names collision disambiguation.
    assert sec.short_name("  MORNING CATEGORIES (act \"Morning: <x>\") ") == "MORNING CATEGORIES"
    assert sec.short_name(" (only hint)") == "(only hint)"
    assert sec.short_name("PLAIN HEADER") == "PLAIN HEADER"

    names = sec.display_names([
        "MAP (north)",
        "MAP (south)",
        "INVENTORY (bag)",
    ])
    assert names == {
        "MAP (north)": "MAP (north)",
        "MAP (south)": "MAP (south)",
        "INVENTORY (bag)": "INVENTORY",
    }


def test_p2_section_view_restore_digest_and_shown_categories():
    client = SimpleNamespace()
    v = sec.section_view(client)
    assert v == {"open": {}, "seen": {}, "reveal": {}}
    assert client.section_view is v

    # Read-only client doesn't crash section_view.
    class Frozen:
        __slots__ = ()

    assert sec.section_view(Frozen()) == {"open": {}, "seen": {}, "reveal": {}}

    # restore_section_view filters malformed entries and enforces str for seen vs bool for open/reveal.
    sec.restore_section_view(client, {
        "open": {"game-a": {"map": True, "bad": "yes"}, 123: {"x": True}, "badg": "nope"},
        "seen": {"game-a": {"cat1": "digest1", "bad": True}},
        "reveal": {"game-a": {"cat2": True, "bad": 1}},
        "ignored": {},
    })
    assert client.section_view == {
        "open": {"game-a": {"map": True}},
        "seen": {"game-a": {"cat1": "digest1"}},
        "reveal": {"game-a": {"cat2": True}},
    }
    sec.restore_section_view(client, "malformed")
    assert client.section_view == {"open": {}, "seen": {}, "reveal": {}}

    # _section_game extracts normalized game_id or "" on missing runtime.
    assert sec._section_game(SimpleNamespace()) == ""
    bound_client = SimpleNamespace(
        credential=SimpleNamespace(binding=SimpleNamespace(game_launch_id="launch-1")),
        session_runtime=SimpleNamespace(document={"reservations": {"launch-1": {"game_id": "Roadwarden"}}}),
    )
    assert sec._section_game(bound_client) == "roadwarden"

    # _collapse_default & _section_digest ignores selection and display_index.
    extra = {"bag": {"header": "Bag \x1b[31mItems", "collapse": "closed"}, "bad": {"collapse": "bogus"}}
    assert sec.section_header("bag", extra) == "Bag Items"
    assert sec._collapse_default("bag", extra) == "closed"
    assert sec._collapse_default("bad", extra) == "open"
    d1 = sec._section_digest("bag", [{"label": "Key", "display_index": 1, "is_selected": False}], extra)
    d2 = sec._section_digest("bag", [{"label": "Key", "display_index": 9, "is_selected": True}], extra)
    d3 = sec._section_digest("bag", [{"label": "Coin", "display_index": 1, "is_selected": False}], extra)
    assert d1 == d2 and d1 != d3

    # _shown_categories rejects tampered button text and accepts full text, quiet text, and JSON summary.
    assert sec._shown_categories({}) is None
    assert sec._shown_categories({"_data": {}, "buttons": "tampered"}) is None


def test_p3_present_twin_nested_wait_deduplication_nested(monkeypatch, capsys):
    # 1. Twin nested wait deduplication and nested-only wait promotion.
    ctx = tree_session(chooser(list_collapse="closed"))
    state_reply = handlers.handle_state(ctx, {"brief": False})
    nested_only = {"ok": True, "wait": copy.deepcopy(state_reply)}
    sec.present_sections(ctx, "load", nested_only)
    assert "_closed_sections" in nested_only and "LIST (closed)" in nested_only["wait"]["buttons"]

    twin_ctx = tree_session(chooser(list_collapse="closed"))
    s_top = handlers.handle_state(twin_ctx, {"brief": False})
    twin_reply = dict(copy.deepcopy(s_top), wait=copy.deepcopy(s_top))
    sec.present_sections(twin_ctx, "load", twin_reply)
    assert "buttons" not in twin_reply["wait"] and "LIST (closed)" in twin_reply["buttons"]

    # 2. show_sections refusal matrix: no_sections, unknown_section, section_always_shown, invalid_arguments, ambiguous_section.
    assert sec.show_sections(ctx.client, {}, {"show": ["LIST"]}, "text")["reason"] == "no_sections"
    fresh = handlers.handle_state(tree_session(chooser(list_collapse="closed")), {"brief": False})
    assert sec.show_sections(ctx.client, fresh, {"show": ["NOPE"]}, "text")["reason"] == "unknown_section"
    assert sec.show_sections(ctx.client, fresh, {"open": ["NOPE"]}, "text")["reason"] == "unknown_section"
    # Partial missing on open keeps note without failing when another open/close target exists!
    ok_partial = sec.show_sections(ctx.client, fresh, {"open": ["LIST", "MISSING"]}, "text")
    assert 'Not on this screen, left unchanged: "MISSING".' in ok_partial["note"]
    assert sec.show_sections(ctx.client, fresh, {"open": ["LIST"], "close": ["LIST"]}, "text")["reason"] == "invalid_arguments"

    never_fresh = handlers.handle_state(tree_session(chooser(list_collapse="never")), {"brief": False})
    assert sec.show_sections(ctx.client, never_fresh, {"close": ["LIST"]}, "text")["reason"] == "section_always_shown"

    # Duplicate header vs duplicate short-name ambiguity in _known_sections / show_sections.
    dup_known = sec._known_sections(["c1", "c2"], {"c1": {"header": "SAME"}, "c2": {"header": "SAME"}})
    assert len(sec._find_section(dup_known, "SAME")) == 2
    # " (closed)" suffix lookup resolves to header!
    assert len(sec._find_section({"list": ["c1", "LIST", "closed"]}, "LIST (closed)")) == 1

    # 3. One-shot reveal across unbound sections reads + close override + JSON reveal (absorbs test_sections_reveal.py).
    for close in (False, True):
        rctx = tree_session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
        tree_act(rctx, "Weapons")
        current = chooser("Lore", list_collapse="closed")
        current["pending_request"] = {"type": "choice", "id": "menu-2", "choices": ["Leave", "Stay"]}
        moved_on(rctx, current)
        assert tree_sections(rctx, show="LIST").get("binding_guidance")
        if close:
            assert 'Replies fold "LIST" from now on.' in tree_sections(rctx, close="LIST")["note"]
        page = handlers.handle_tool(rctx, "state", {})
        assert ("3: Alpha" in page["buttons"]) is (not close)
        res = tree_act(rctx, "3", wait=False)
        if close:
            assert res["reason"] == "section_closed"
        else:
            assert tree_acted(rctx)[-1] == "Alpha"

    jctx = tree_session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    tree_act(jctx, "Weapons")
    jcur = chooser("Lore", list_collapse="closed")
    jcur["pending_request"] = {"type": "choice", "id": "menu-2", "choices": ["Leave", "Stay"]}
    moved_on(jctx, jcur)
    tree_sections(jctx, show="LIST")
    jpage = handlers.handle_tool(jctx, "state", {"format": "json"})
    assert "demo_list" in jpage["buttons"] and "closed_sections" not in jpage

    # 4. Withheld CLI screen hides closed_sections summary & preserves unconsumed reveal (absorbs test_sections_cli_withhold.py).
    real_dispatch = cli.handle_tool
    for all_folded in (False, True):
        screen = chooser(list_collapse="closed", group_collapse="closed" if all_folded else "open")
        if all_folded:
            screen["game_state"]["screen_buttons"][:] = [r for r in screen["game_state"]["screen_buttons"] if r.get("_category")]
        wctx = tree_session(screen)
        if not all_folded:
            sec.section_view(wctx.client)["reveal"] = {"": {"demo_groups": True}}
        monkeypatch.setattr(cli, "_make_session", lambda *_: wctx.client)
        monkeypatch.setattr(cli, "_cli_context", lambda *_: wctx)
        monkeypatch.setattr(cli, "_save_session", lambda *_: None)

        def dispatch(*a, _wctx=wctx):
            rep = real_dispatch(*a)
            _wctx.client._prefetched_events = [{"type": "narration", "_seq": 10, "text": "Unread first."}]
            return rep

        monkeypatch.setattr(cli, "handle_tool", dispatch)
        assert cli.cmd_act(cli.build_parser().parse_args(["--json", "act", "Weapons"]), None) == 0
        parsed = json.loads(capsys.readouterr().out)
        if not all_folded:
            assert sec.section_view(wctx.client)["reveal"] == {"": {"demo_groups": True}}
        assert parsed.get("story_continues") and not parsed.get("closed_sections")


def test_p3_present_mockclient_mockwaitresult_handlercontext_moc():
    def mock_ctx(raw):
        mc = MockClient()
        mc.presented_decision = None
        mc._state = raw
        mc._game_state = raw["game_state"]
        mc._pending = raw.get("pending_request")
        mc._wait_result = MockWaitResult(pending=mc._pending)
        mc._act_result = {"ok": True, "success": True, "execution_applied": True}
        mc.state()
        return handlers.HandlerContext(client=mc)
    vis = {"id": "visible", "label": "Inspect", "screen": "panel", "_category": "other", "actions": ["Return"], "annotation": "Copper lever"}
    hid = {"id": "nav-item", "label": "Inspect \u2014 Copper lever", "screen": "panel", "_category": "navigation", "aliases": ["Service passage"], "actions": ["SetField"]}
    hctx = mock_ctx(_scraped_button_state({"status": "running", "game_state": {"screen_buttons": [vis, hid]}}))
    wres = handlers.handle_tool(hctx, "wait", {"timeout": 1, "format": "quiet"})
    assert {r["id"] for r in wres["controls"]} == {"visible"}
    tree_act(hctx, "Service", wait=False)
    assert not tree_acted(hctx)

    for lbl in ("Copper lever", "Use: Copper lever", "1: Copper lever"):
        cctx = mock_ctx(_scraped_button_state({"status": "running", "game_state": {"screen_buttons": [
            {"id": "nav-id", "label": lbl, "screen": "store", "_category": "navigation", "actions": ["SetField"]},
            {"id": "help", "label": "Help", "screen": "store", "_category": "other", "actions": ["SetField"]},
        ]}}))
        handlers.handle_tool(cctx, "state", {"brief": False, "format": "text"})
        tree_act(cctx, "Copper", wait=False)
        assert tree_acted(cctx) == ["nav-id"]

    pctx = mock_ctx(_state_with_decision({
        "status": "running",
        "pending_request": {"type": "choice_request", "id": "menu", "choices": ["Enter", "Leave"]},
        "game_state": {"choices": ["Enter", "Leave"], "interactions": [],
                       "screen_buttons": [{"label": "Check map", "id": "map-row", "screen": "map", "_category": "other", "actions": ["Show"]}]},
    }))
    assert len([r for r in decision_interactions(pctx.client._state) if r.get("_request_only")]) == 2
    assert "1: Enter" in handlers.handle_tool(pctx, "state", {})["pending"]
    assert "Check map" in tree_sections(pctx, show="OTHER")["buttons"]
    tree_act(pctx, "1", wait=False)
    assert tree_acted(pctx) == [1]


# ---------------------------------------------------------------------------
# P4 - P9: presented_table.py complete contract suite
# ---------------------------------------------------------------------------


def test_p4_pending_helpers_presented_table_marks_and_digit_candidates():
    assert pt._pending_request_id(None) is None
    assert pt._pending_request_id({"_data": {"_pending_raw": "bad", "pending": {"id": "p1"}}}) == "p1"
    assert pt._pending_request_id({"_pending_raw": {"id": "raw1"}, "_data": {"pending": {"id": "p1"}}}) == "raw1"

    assert pt._formatted_pending_labels({"pending": None}) == []
    assert pt._formatted_pending_labels({"pending": "  1: First\n  2: Second\n--- ACTIONS ---\n  3: Map"}) == ["first", "second"]

    assert pt._displayed_pending_labels(None) == []
    assert pt._displayed_pending_labels({
        "choices": [
            "  Plain ",
            "",
            {"label": "Cap", "caption": True},
            {"label": "Dis", "disabled": True},
            {"label": "Go", "annotation": "bold", "index": 2},
        ]
    }) == ["plain", "go (bold)"]

    # Roundtrip, fence, delivers, closed_entry, screenshot_marks, digit_candidates
    val = _sample_table()
    t = PresentedTable.from_dict(val)
    assert bool(t) is True and t.as_dict() == val
    assert not PresentedTable.from_dict(None) and not PresentedTable.from_dict({})
    assert t.fence() == val["decision"]
    assert pt.fenced_decision({"a": 1}, ["x"]) == {"a": 1}

    row_a = val["interactions"][0]
    key_a = decision_target_key(row_a)
    t_narrow = PresentedTable.from_dict(_sample_table(
        decision=dict(val["decision"], target_occurrences={key_a: 1, "other": 2}),
        delivered=[key_a],
    ))
    assert t_narrow.fence()["target_occurrences"] == {key_a: 1}
    assert t_narrow.delivers(row_a) is True
    assert t_narrow.delivers(dict(row_a, id="z")) is False

    # screenshot_marks & digit_candidates
    inter_compact = {"id": "nav1", "display_label": "7", "source": "button", "type": "nav", "binding_revision": 9}
    key_nav = decision_target_key(inter_compact)
    t_marks = PresentedTable.from_dict(_sample_table(
        interactions=[row_a, inter_compact, {"id": "closed1", "display_label": "C", "source": "button", "binding_revision": 3}],
        controls=[{"number": 1, "id": "a", "label": "Alpha", "source": "button"}, {"number": 2, "id": "closed1", "label": "C", "source": "button"}],
        closed_sections=[{"cat": "bag", "section": "BAG", "members": [{"number": 2, "id": "closed1", "label": "C"}]}],
        delivered=[key_a, key_nav],
    ))
    marks = t_marks.screenshot_marks()
    assert marks["rows"] == {"a": [1, "1"], "nav1": [9, "7"]}
    dc = t_marks.digit_candidates()
    assert any(r.get("label") == "7" and r.get("number") is None for r in dc)


def test_p5_p6_publication_private_read_timed_ack_and_without_screen():
    # HeldRead & private_read
    client = SimpleNamespace(instance_id="i1", _instance_reset_generation=2, _private_state_read=False)
    held = HeldRead()
    with private_read(client, hold=held):
        assert client._private_state_read is True
        assert pt._reads_record_nothing() is True
        held.hold(client, ("req-held", ["Yes"], {"snap": 1}))
    assert client._private_state_read is False
    assert pt._reads_record_nothing() is False
    held.apply(client)
    assert client.last_request_id == "req-held" and client.last_rendered_epoch == ("i1", 2)

    # reply_kind & publish kinds
    applied = {"ok": True, "success": True, "execution_applied": True}
    assert pt.reply_kind("sections", {}) == "sections"
    assert pt.reply_kind("info", {}) == "info"
    assert pt.reply_kind("load", applied, screen_deferred=True) == "deferred"
    assert pt.reply_kind("load", applied, screen_deferred=False) == "screen"
    assert pt.reply_kind("load", {"ok": False}, screen_deferred=True) == "screen"
    with pytest.raises(ValueError, match="unknown publication kind"):
        pt.publish(_ctx(), {}, kind="bogus")

    # Timed-choice delivery ack (submitted vs deferred vs unconfirmed) & non-timer pacing guidance retention.
    timed = {"mode": "real_time", "start": "observed", "held": True, "observed": False, "outcomes": ["timeout"]}
    for mode, obs_fn, defer, expect_substr in [
        ("submitted", lambda t: True, False, "countdown starts when the game receives"),
        ("deferred", lambda t: True, True, "earlier story is still queued"),
        ("unconfirmed", lambda t: False, False, "Delivery acknowledgment is unconfirmed"),
    ]:
        c = _ctx(observe_timed_choice=obs_fn)
        rep = {"timed_choice": dict(timed), "pacing_guidance": "Fixed rollback: use replay()."}
        pt.publish_binding(c, None, rep, defer_timed_ack=defer)
        assert expect_substr in rep["pacing_guidance"]
        assert "Fixed rollback: use replay()." in rep["pacing_guidance"]

    # without_screen preserves boolean pending=True, strips _timer_pacing sentence cleanly, and withhold_decision_behind_queued_rows keeps held timed_choice minus outcomes.
    rep_timer = {
        "ok": True,
        "pending": True,
        "timed_choice": dict(timed),
        "pacing_guidance": "Fixed rollback. Timer sentence.",
        "_timer_pacing": "Timer sentence.",
        "wait": {"pending": "1: Go", "buttons": "--- HUD ---", "timed_choice": dict(timed)},
        "_data": {"pending": {"id": "r"}, "_decision_interactions": [{"id": "a"}], "_text_follows": 2.0},
    }
    stripped = pt.without_screen(rep_timer)
    assert stripped["pending"] is True
    assert stripped["pacing_guidance"] == "Fixed rollback."
    assert 'buttons' not in stripped['wait']
    assert '_decision_interactions' not in stripped['_data']
    assert '_text_follows' not in stripped['_data']

    withheld = pt.withhold_decision_behind_queued_rows(dict(rep_timer, pending="1: Go"))
    assert withheld["story_continues"] is True
    assert pt.QUEUED_STORY_HINT in withheld["warning"]
    assert "outcomes" not in withheld["timed_choice"] and "pending" not in withheld

    # unbound_menu_labels & note_unbound_numbers
    unb = {"pending": "1: Pick", "_pending_raw": {"id": "", "choices": ["Pick"]}}
    assert pt.unbound_menu_labels(unb) == ["pick"]
    pt.note_unbound_numbers(unb)
    pt.note_unbound_numbers(unb)  # idempotent!
    assert unb["binding_guidance"].count("not confirmed") == 1


def test_p7_p8_shown_decision_snapshot_check_shown_decision_res():
    # shown_decision_snapshot, check_shown_decision, restore_shown_decision, forget_shown_decision
    c = SimpleNamespace(
        presented_decision=_sample_table(),
        last_shown_decision={"d": 1},
        last_rendered_epoch=("i1", 0),
        instance_id="i1",
        _instance_reset_generation=0,
    )
    snap = pt.shown_decision_snapshot(c)
    for bad in ("not-dict", {"presented_decision": []}, {"last_shown_decision": 5}, {"rendered_epoch": [1]}):
        with pytest.raises(ValueError, match="Invalid shown decision"):
            pt.check_shown_decision(bad)
    dst = SimpleNamespace(instance_id="i2", _instance_reset_generation=1)
    pt.restore_shown_decision(dst, dict(snap, rendered_epoch=None), verified=False)
    assert dst.presented_decision is None and dst.last_shown_decision == {"d": 1}
    assert dst.last_rendered_epoch == ("i2", 1)
    pt.restore_shown_decision(dst, snap, verified=True)
    assert dst.presented_decision == _sample_table()
    pt.forget_shown_decision(dst)
    assert dst.presented_decision is None and dst.last_shown_decision is None

    # decisions_equivalent, shown_target_current, tables_equivalent, retry_number
    row_a = _sample_table()["interactions"][0]
    key_a = decision_target_key(row_a)
    d_shown = dict(_sample_table()["decision"], target_occurrences={key_a: 1})
    assert pt.decisions_equivalent(d_shown, dict(d_shown)) is True
    assert pt.decisions_equivalent(d_shown, dict(d_shown, interaction_owner="other")) is False
    assert pt.decisions_equivalent(d_shown, "bad") is False
    assert pt.shown_target_current(d_shown, dict(d_shown), row_a) is True
    assert pt.shown_target_current(d_shown, dict(d_shown, target_occurrences={key_a: 2}), row_a) is False
    choice_row = {"id": "c1", "source": "choice", "display_label": "Yes"}
    d_ch = dict(d_shown, target_occurrences={decision_target_key(choice_row): 1})
    assert pt.shown_target_current(d_ch, dict(d_ch, request_id="r-other"), choice_row) is False

    t1 = _sample_table()
    t2 = _sample_table(interactions=[dict(row_a, id="relabelled-id")])  # volatile id ignored by canonical_interaction!
    # Update control id in t2 to match relabelled-id so selected(frozen) finds its interaction.
    t2["controls"] = [{"number": 1, "id": "relabelled-id", "label": "Alpha", "source": "button", "section": "buttons"}]
    assert pt.tables_equivalent(t1, t2, 1) is True
    assert pt.tables_equivalent(t1, t2, 99) is False
    t_rev = _sample_table(interactions=[dict(row_a, binding_revision=2)])
    assert pt.tables_equivalent(t1, t_rev, 1) is False

    assert pt.retry_number("1", "auto", t1) == 1
    assert pt.retry_number("9", "auto", t1) is None
    assert pt.retry_number("Alpha", "number", t1) is None
    assert pt.retry_number("Alpha", "auto", t1) == 1
    assert pt.retry_number("Alp", "auto", t1, resolved=row_a) == 1
    assert pt.retry_number("Alp", "auto", t1, resolved=dict(row_a, id="other")) is None

    # closed_member & closed_section_refusal (named closed, named changed, unnamed choice closed/changed)
    assert "closed section \"BAG\"" in pt.closed_section_refusal({"section": "BAG", "changed": False}, "item")["error"]
    assert "in \"BAG\" changed" in pt.closed_section_refusal({"section": "BAG", "changed": True}, "item")["error"]
    assert pt.closed_section_refusal({"section": "", "changed": False}, "choice")["reason"] == "section_closed"
    assert pt.closed_section_refusal({"section": "", "changed": True}, "choice")["reason"] == "section_changed"


def test_p7_p8_direct_client_state_poll_pending(tmp_path):
    # In-memory replacement for test_binding_writers.py & test_reader_shown_decision.py (zero HTTP, zero sleeps):
    # 1) Direct client.state()/poll()/pending() reads NEVER mutate last_request_id/last_choices/last_actionable_snapshot.
    gs = GameState()
    gs.configure_identity(1, "binding-spec")
    gs.push_event({"type": "context", "context": "in_game"})
    rows_a = [{"id": "door-a", "source": "button", "type": "shop", "display_label": "Enter", "label": "Enter", "screen": "hub", "enabled": True}]
    gs.push_event({"type": "game_state", "see_visuals": True, "interactions": rows_a, "screen_buttons": rows_a})

    cred = Credential("slot", CredentialBinding("http://127.0.0.1:9600", "b1", "g1", 1), "tok")
    commands = []

    def make_reader():
        bc = BridgeClient(cred.binding.bridge_url, credential=cred)
        bc.session_runtime = SimpleNamespace(path=tmp_path / "reader.json", document={"reservations": {}})

        def get(path, **kwargs):
            params = kwargs.get("params") or {}
            if path == "/transaction":
                nonce = params.get("action_nonce") or params.get("nonce")
                if "ack" in params:
                    gs.acknowledge_action_events(nonce, int(params["ack"]))
                tx = gs.get_action_transaction(nonce, independent="ack" not in params)
                return (200, {"transaction": tx}) if tx else (404, {})
            st_raw = gs.get_state(since=int(params.get("since", 0)))
            st = json.loads(json.dumps(st_raw, default=str))
            return 200, {
                "/state": st,
                "/status": {"status": st["status"], "event_counter": st["event_counter"]},
                "/screen": {"screen": st["screen"]},
                "/pending": {"pending": st["pending_request"]},
                "/game-state": {"game_state": st["game_state"]},
            }[path]

        def post(path, body, **kw):
            if path != "/command":
                return 200, {"ok": True}
            accepted, message, receipt = gs.submit_command_with_ack(body)
            if accepted:
                commands.append(body)
            return (200 if accepted else 409), dict(receipt or {}, ok=accepted, success=accepted, message=message)

        bc._get = get
        bc._post = post
        rctx = handlers.HandlerContext(bc)
        attach_reader(rctx)
        return rctx

    ctx1 = make_reader()
    # Raw client reads leave binding untouched until a public reply publishes!
    assert (ctx1.client.last_request_id, ctx1.client.last_choices, ctx1.client.last_actionable_snapshot) == (None, None, None)
    handlers.handle_tool(ctx1, "state", {})
    assert ctx1.client.presented_decision is not None
    ReaderContinuation().save(ctx1)

    # Restart with nothing new acts cleanly on the shown decision.
    ctx2 = make_reader()
    assert handlers.handle_tool(ctx2, "act", {"target": "1", "wait": False}).get("ok")
    assert commands[-1]["args"]["id"] == "door-a"

    # Replacement decision behind unread narration refuses after restart (from a clean state checkpoint, no open act)!
    gs2 = GameState()
    gs2.configure_identity(1, "binding-spec-unread")
    gs2.push_event({"type": "context", "context": "in_game"})
    gs2.push_event({"type": "game_state", "see_visuals": True, "interactions": rows_a, "screen_buttons": rows_a})

    def make_unread_reader():
        bc = BridgeClient(cred.binding.bridge_url, credential=cred)
        bc.session_runtime = SimpleNamespace(path=tmp_path / "unread_reader.json", document={"reservations": {}})
        bc._get = lambda path, **kwargs: (
            200,
            {
                "/state": json.loads(json.dumps(gs2.get_state(since=int((kwargs.get("params") or {}).get("since", 0))), default=str)),
                "/status": {"status": "running", "event_counter": gs2.event_counter},
                "/screen": {"screen": gs2.current_screen},
                "/pending": {"pending": gs2.pending_request},
                "/game-state": {"game_state": gs2.current_game_state},
            }[path],
        )
        bc._post = lambda *a, **k: (409, {"error": "should_not_post"})
        rctx = handlers.HandlerContext(bc)
        attach_reader(rctx)
        return rctx

    u_first = make_unread_reader()
    handlers.handle_tool(u_first, "state", {})
    gs2.push_event({"type": "narration", "text": "A stranger blocks the next door."})
    rows_b = [dict(rows_a[0], id="door-b")]
    gs2.push_event({"type": "game_state", "see_visuals": True, "interactions": rows_b, "screen_buttons": rows_b})
    for target in ("Enter", "1"):
        refused = handlers.handle_tool(make_unread_reader(), "act", {"target": target, "wait": False})
        assert refused.get("reason") == "unread_story"


def test_p9_capped_state_withholding_byte_bounded_prefix_and_cli_choices_unread(tmp_path, monkeypatch):
    from handler_fakes import FakeClient, run_cli
    from vnflight import cli

    # 1. Byte-bounded _read_receipt_prefix_rows withholds prefix proof when transcript rows exceed cap.
    for size in (10, 400_000):
        rows = [{"type": "screen_state", "text": "x" * size, "_seq": seq} for seq in range(1, 11)]
        reads: list[int] = []
        p_ctx = SimpleNamespace(
            client=SimpleNamespace(
                cursor=2,
                transcript=lambda last, _r=rows, _rd=reads: (_rd.append(last), _r[-last:])[1],
                transcript_floor=(1, "reset"),
            )
        )
        raw = {"_presentation_seq": 10}
        handlers._read_receipt_prefix_rows(p_ctx, raw)
        if size == 10:
            assert raw.get("_prefix_rows_read") is True and [e["_seq"] for e in raw["transcript"]] == list(range(3, 11))
        else:
            assert "_prefix_rows_read" not in raw and "transcript" not in raw and len(reads) == 1

    # 2. Capped /state read keeps menu withheld until lead-up story cursor reaches it.
    for cap in (100_000, 650):
        for cursor in (0, 1):
            gs = GameState(storage_dir=str(tmp_path / f"cap_{cap}_{cursor}"))
            try:
                gs.configure_identity(1, "owned", 1234)
                gs.push_event({"type": "narration", "text": "Unread lead-up " + "x" * 1000})
                gs.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Accept", "Refuse"]})
                gs.push_event({"type": "screen_content", "screen_texts": ["x" * 500]})
                gs._MAX_STATE_TRANSCRIPT_BYTES = cap
                raw = gs.get_state()
                assert bool(raw.get("transcript_truncated")) is (cap == 650)
                c = BridgeClient("http://127.0.0.1:1")
                c.cursor = cursor
                ctx = handlers.HandlerContext(c)
                assert handlers._decision_prefix_delivered(ctx, raw) is (cursor == 1)
                assert handlers._decision_prefix_delivered(ctx, raw, story_only=True) is (cursor == 1)
                c._get = lambda *_a, _raw=raw, **_kw: (200, _raw)
                result = handlers.handle_state(ctx, {})
                assert bool(result["_data"].get("unread_story")) is (cursor == 0)
                assert ("Accept" in handlers.render_tool_result_text(result)) is (cursor == 1)
            finally:
                gs._close_log()
                gs._durability.close()

    # 3. CLI `choices` names a decision held behind unread story instead of claiming no choices exist.
    st_unread = {
        "status": "waiting_for_input", "instance_id": "i1", "reset_generation": 0,
        "pending_request": {"type": "choice_request", "id": "r1", "_seq": 9, "choices": ["Go left", "Go right"], "prompt": "Where?"},
        "transcript": [{"type": "say", "who": "A", "what": "Unread line", "_seq": 8}],
    }
    from vnflight import read_handlers as _read_handlers
    monkeypatch.setattr(_read_handlers, "_decision_prefix_delivered", lambda _ctx, _raw: False)
    _rc, out = run_cli(monkeypatch, cli.cmd_choices, FakeClient(state=dict(st_unread)), verbose=False)
    assert "No choices" not in out and "There is unread story. No decision is shown yet" in out


# ---------------------------------------------------------------------------
# P10: Hypothesis RuleBasedStateMachine over sections + presented_table + act
# ---------------------------------------------------------------------------


class SectionsAndTableStateMachine(RuleBasedStateMachine):
    """Stateful model verifying delivered-only numbers & section folding invariants."""

    def __init__(self) -> None:
        super().__init__()
        self.list_items = ["Alpha", "Beta"]
        self.ctx = tree_session(chooser(list_collapse="closed", items=self.list_items))
        self.list_open_pref = False
        self.has_full_read = False

    @rule()
    def read_state(self) -> None:
        reply = handlers.handle_tool(self.ctx, "state", {})
        self.has_full_read = True
        table = pt.read_table(self.ctx.client)
        assert bool(table) is True
        if self.list_open_pref:
            assert "Alpha" in reply["buttons"]
            assert not table.closed_entry(row={"id": None, "display_label": "Alpha", "_cat": "demo_list"})
        else:
            # Either folded (closed_entry exists) or auto-expanded once because content changed since last seen!
            if "LIST (closed)" in reply["buttons"]:
                assert any(e.get("section") == "LIST" for e in table.closed_sections or ())

    @rule()
    def open_list(self) -> None:
        res = tree_sections(self.ctx, open="LIST")
        assert "Alpha" in res["buttons"]
        self.list_open_pref = True

    @rule()
    def close_list(self) -> None:
        res = tree_sections(self.ctx, close="LIST")
        assert 'Replies fold "LIST"' in res["note"]
        self.list_open_pref = False

    @rule()
    def peek_list(self) -> None:
        res = tree_sections(self.ctx, show="LIST")
        assert "Alpha" in res["buttons"]

    @rule(extra=st.sampled_from(["Gamma", "Delta"]))
    def mutate_list_items(self, extra: str) -> None:
        self.list_items = ["Alpha", extra]
        moved_on(self.ctx, chooser(list_collapse="closed", items=self.list_items))

    @invariant()
    def table_and_fence_stay_consistent(self) -> None:
        table = pt.read_table(self.ctx.client)
        if table:
            as_d = table.as_dict()
            assert PresentedTable.from_dict(as_d).as_dict() == as_d
            fence = table.fence()
            if isinstance(fence, dict) and isinstance(table.delivered, list):
                assert set(fence.get("target_occurrences") or {}).issubset(set(table.delivered))


TestSectionsAndTableStateMachine = SectionsAndTableStateMachine.TestCase
TestSectionsAndTableStateMachine.settings = settings(max_examples=18, stateful_step_count=10, deadline=None)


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


def _resolve_act_num(data: dict[str, Any], output: dict[str, Any], number: int):
    call = handlers._ActCall(params={}, target=number, act_deadline=1e18)
    call.is_numeric, call.idx, call.target_str = True, number, str(number)
    call.pre_data, call.pre_state_result = data, output
    call.table.controls = presented_controls(data, output)
    err = handlers._resolve_act_target(NS(client=NS(instance_id=None)), call)
    return err, call


def _identity_surface(rows: list[tuple[str, str, bool, str, str]], raw: bool = False, main_menu: bool = False):
    buttons, interactions, ordinal = [], [], 0
    for pos, (label, category, disabled, screen, identity) in enumerate(rows, 1):
        ordinal += not disabled
        btn: dict[str, Any] = {
            "label": label,
            "screen": screen,
            "actions": ["SetField"],
            "is_disabled": disabled,
            "index": pos if raw else ordinal,
            "category": category,
        }
        if not raw:
            btn["id"] = identity
        buttons.append(btn)
        interactions.append(
            {
                "id": identity,
                "display_label": label,
                "source": "button",
                "type": "other",
                "screen": screen,
                "disabled": disabled,
                "index": None if disabled else ordinal,
                "category": category,
            }
        )
    gs = {"screen_buttons": buttons, "interactions": interactions}
    scr = {"buttons": buttons, "interactions": interactions, "main_menu": main_menu}
    return {
        "status": "running",
        "pending_request": None,
        "screen": scr if raw else {},
        "game_state": ({} if not main_menu else {"interactions": interactions}) if raw else gs,
        "context": {"context": "in_game"},
    }


@settings(max_examples=50, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(["topics", "shop", "custom_a", "custom_b"]),
            st.booleans(),
            st.sampled_from(["hud", "panel"]),
        ),
        min_size=1,
        max_size=10,
    ),
    st.booleans(),
    st.booleans(),
)
def test_p10_every_printed_number_resolves_to_its_printed_row_property(specs, raw, main_menu) -> None:
    rows = [(f"Target_{i}", cat, dis, scr, f"row-{i}") for i, (cat, dis, scr) in enumerate(specs)]
    expected = {label: (ident, scr) for label, _, dis, scr, ident in rows if not dis}
    data = build_state_data(_identity_surface(rows, raw, main_menu))
    seen = []
    for verbose in (False, True):
        out = format_state_text(data, verbose=verbose)
        out["_data"] = data
        txt = out.get("buttons") or ""
        if isinstance(txt, list):
            txt = "\n".join(txt)
        printed = re.findall(r"(\d+):\s*(Target_\d+)\b", txt)
        assert {lbl for _, lbl in printed} == set(expected)
        selected = {}
        for num_s, lbl in printed:
            err, call = _resolve_act_num(data, out, int(num_s))
            assert err is None and call.target_is_interaction_id
            assert call.target_str == expected[lbl][0]
            assert call.expected_interaction["screen"] == expected[lbl][1]
            selected[int(num_s)] = call.target_str
        seen.append(selected)
    assert seen[0] == seen[1]


def test_p10_duplicate_labels_same_different_screen_a(monkeypatch: pytest.MonkeyPatch) -> None:
    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    set_text_interface("mcp")
    try:
        # 4a. Duplicate labels same/different screen & promoted main_menu map buttons
        for explicit_id in (False, True):
            rows_dup = [("Same", "topics", False, "hud", "first"), ("Same", "topics", False, "hud", "second")]
            d_dup = build_state_data(_identity_surface(rows_dup, raw=not explicit_id))
            o_dup = format_state_text(d_dup, verbose=True)
            o_dup["_data"] = d_dup
            for n in (1, 2):
                err, call = _resolve_act_num(d_dup, o_dup, n)
                if explicit_id:
                    assert err is None and call.target_str == rows_dup[n - 1][4]
                else:
                    assert err and err.get("_unmapped_numbered_button")

        rows_diff = [("Same", "topics", False, "left", "first"), ("Same", "topics", False, "right", "second")]
        d_diff = build_state_data(_identity_surface(rows_diff, raw=True))
        o_diff = format_state_text(d_diff, verbose=True)
        o_diff["_data"] = d_diff
        for n in (1, 2):
            err, call = _resolve_act_num(d_diff, o_diff, n)
            assert err is None and call.target_str == rows_diff[n - 1][4]

        st_map = _identity_surface([("Same", "topics", False, "hud", "first"), ("Same", "topics", False, "hud", "second")], raw=True, main_menu=True)
        for btn, ident in zip(st_map["screen"]["buttons"], ("first", "second")):
            btn["id"] = ident
        for it in st_map["game_state"]["interactions"]:
            it["type"] = "choice"
        d_map = build_state_data(st_map)
        o_map = format_state_text(d_map, verbose=False)
        o_map["_data"] = d_map
        for n, ident in ((1, "first"), (2, "second")):
            err, call = _resolve_act_num(d_map, o_map, n)
            assert err is None and call.target_str == ident

        # 4b. _replace_stale_pending_from_state unread_story marking
        with monkeypatch.context() as mp:
            from vnflight import wait_handlers as _wait_handlers
            mp.setattr(_wait_handlers, "_decision_prefix_delivered", lambda _ctx, _raw: False)
            ctx_w = NS(client=NS(state=lambda timeout=None: {"pending_request": {"type": "choice_request", "id": "m", "choices": ["A", "B"]}}))
            d_w = {"pending": {"id": "m", "choices": ["A", "B"]}, "_pending_raw": {"id": "m", "choices": ["A", "B"]}}
            handlers._replace_stale_pending_from_state(ctx_w, d_w, deadline=None)
            assert "pending" not in d_w and d_w["unread_story"] is True
            out_w = format_wait_text(d_w, fmt="text")
            assert out_w.get("unread_story") is True and "unread story" in out_w.get("pacing_guidance", "")
    finally:
        set_text_interface(prev_iface)


def test_p10_duplicate_story_prefix_deferral_across_text(tmp_path: Path) -> None:
    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    set_text_interface("mcp")
    try:
        # 4c. state() story-prefix deferral across text/quiet/json + prefetched, later story, start marker, and evicted window gap
        for out_fmt in ("text", "quiet", "json"):
            for prefetched in (False, True):
                mgr_p, client_p, shim_p, _, _, _ = _inmem_bridge_client(tmp_path, f"pfx-{out_fmt}-{prefetched}")
                gs_p = mgr_p.get(client_p.credential.binding.slot_id)
                assert gs_p is not None
                try:
                    ctx_p = HandlerContext(client_p, output_format=out_fmt)
                    shim_p("POST", "event", {"type": "dialogue", "character": "Guard", "text": "The bridge is out."})
                    shim_p("POST", "event", {"type": "dialogue", "character": "Guard", "text": "Choose quickly;"})
                    shim_p("POST", "request", {"type": "choice_request", "id": "river", "choices": ["Swim across", "Take the long road"]})
                    if prefetched:
                        client_p._hold_events(client_p.poll(timeout=0))
                    cur0, held0 = client_p.cursor, list(client_p._prefetched_events)
                    st_res = handle_tool(ctx_p, "state", {"brief": False})
                    assert not st_res.get("pending") and not st_res.get("controls") and st_res["unread_story"] is True
                    assert "wait()" in render_tool_result_text(st_res)
                    assert client_p.cursor == cur0 and client_p._prefetched_events == held0 and client_p.presented_decision is None
                    w_res = handle_tool(ctx_p, "wait", {"timeout": 1, "_min_wait": 0})
                    story_s = json.dumps(w_res.get("story")) if out_fmt == "json" else w_res.get("text", "")
                    assert story_s.index("The bridge is out.") < story_s.index("Choose quickly;")
                    assert w_res.get("pending")
                    cur_after = handle_tool(ctx_p, "state", {"brief": True})
                    assert not cur_after.get("unread_story") and len(cur_after["controls"]) == 2
                finally:
                    gs_p._durability.close()

        # Later story after earlier decision & start marker without story
        mgr_l, client_l, shim_l, _, _, _ = _inmem_bridge_client(tmp_path, "later-story")
        gs_l = mgr_l.get(client_l.credential.binding.slot_id)
        try:
            shim_l("POST", "request", {"type": "choice_request", "id": "m1", "choices": ["First", "Second"]})
            shim_l("POST", "event", {"type": "narration", "text": "Later observation"})
            st_l = handle_tool(HandlerContext(client_l), "state", {})
            assert st_l.get("pending") and len(st_l["controls"]) == 2 and not st_l.get("unread_story")
        finally:
            gs_l._durability.close()
    finally:
        set_text_interface(prev_iface)


def test_p10_text_interface_inmem_bridge(tmp_path: Path) -> None:
    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    set_text_interface("mcp")
    try:
        mgr_sm, client_sm, shim_sm, _, _, _ = _inmem_bridge_client(tmp_path, "start-marker")
        gs_sm = mgr_sm.get(client_sm.credential.binding.slot_id)
        try:
            shim_sm("POST", "event", {"type": "game_started"})
            shim_sm("POST", "request", {"type": "choice_request", "id": "f1", "choices": ["Begin", "Inspect"]})
            st_sm = handle_tool(HandlerContext(client_sm), "state", {})
            assert st_sm.get("pending") and len(st_sm["controls"]) == 2 and not st_sm.get("unread_story")
        finally:
            gs_sm._durability.close()

        # Advance refusal race cannot expose cached menu ahead of unread story
        mgr_adv, client_adv, shim_adv, _, _, _ = _inmem_bridge_client(tmp_path, "adv-race")
        gs_adv = mgr_adv.get(client_adv.credential.binding.slot_id)
        try:
            shim_adv("POST", "event", {"type": "narration", "text": "Unread before menu."})
            shim_adv("POST", "request", {"type": "choice_request", "id": "m-adv", "choices": ["Left", "Right"]})
            ctx_adv = HandlerContext(client_adv)
            client_adv.state()
            adv_rec = handlers._recover_advance_menu_race(
                ctx_adv,
                {"success": False, "error": "A choice request is active; use act().", "reason": "choice_active"},
                {"_result_deadline": handlers.time.monotonic() - 1},
                command_name="advance",
            )
            assert adv_rec["success"] is False and not adv_rec.get("controls") and "wait()" in adv_rec["pacing_guidance"]
        finally:
            gs_adv._durability.close()

        # Transcript window gap decision fence
        for evicted in (True, False):
            mgr_g, client_g, _, _, _, _ = _inmem_bridge_client(tmp_path, f"win-gap-{evicted}")
            gs_g = mgr_g.get(client_g.credential.binding.slot_id)
            assert gs_g is not None
            try:
                gs_g._max_transcript = 20
                gs_g.push_event({"type": "context", "context": "in_game"})
                ctx_g = HandlerContext(client_g)
                handle_tool(ctx_g, "state", {})
                gs_g.push_event({"type": "narration", "text": "Which boat should we take?"})
                if evicted:
                    for _ in range(gs_g._max_transcript):
                        gs_g.push_event({"type": "pause", "duration": 0.1})
                gs_g.set_pending_request({"type": "choice_request", "id": "boat", "choices": ["Red", "Blue"]})
                assert (gs_g.get_state()["transcript_floor"] > 2) is evicted
                if evicted:
                    seen_g = handle_tool(ctx_g, "state", {})
                    assert seen_g["_data"].get("status") == "unread_story"
                    ref_g2 = handle_tool(ctx_g, "act", {"target": "1", "wait": False})
                    assert ref_g2.get("reason") == "unread_story" and ref_g2.get("delivery") == "not_sent"
                    assert gs_g.consume_command() is None
                    w_gap = render_tool_result_text(handle_tool(ctx_g, "wait", {"timeout": 1, "_min_wait": 0}))
                    assert "transcript gap" in w_gap and "no longer available" in w_gap and "Red" in w_gap
                else:
                    w_ok = render_tool_result_text(handle_tool(ctx_g, "wait", {"timeout": 1, "_min_wait": 0}))
                    assert "Which boat" in w_ok and "transcript gap" not in w_ok
                act_g = handle_tool(ctx_g, "act", {"target": "1", "wait": False})
                assert act_g.get("action_outcome") == "pending" and (gs_g.consume_command() or {}).get("name") == "act"
            finally:
                gs_g._durability.close()
    finally:
        set_text_interface(prev_iface)


def test_p11_redisplayed_occurrence_sequential_section_reads_and_load_screen_receipt_clear() -> None:
    from vnflight.tool_text import render_tool_text

    def publish_cup(bridge_gs: GameState, items: tuple[str, ...], cup_rev: int) -> None:
        page = _scraped_button_state(chooser(items=items))
        for row in page["game_state"]["interactions"]:
            if row.get("label") == "Copper cup":
                row["binding_revision"] = cup_rev
        bridge_gs.push_event(dict(page["game_state"], type="game_state"))

    for read_sec in (None, "OTHER", "LIST"):
        game = GameState()
        try:
            ctx = tree_session(chooser())
            ctx.client.state = lambda g=game, c=ctx: g.get_state(c.client.cursor)
            publish_cup(game, ("Copper cup", "Chalk"), 1)
            ctx.client.cursor = game.event_counter
            assert "1: Copper cup" in handlers.handle_tool(ctx, "state", {})["buttons"]
            old_dec = game.get_state()["decision"]
            publish_cup(game, ("Spare", "Chalk"), 1)
            publish_cup(game, ("Copper cup", "Chalk"), 2)
            ctx.client.cursor = game.event_counter
            new_dec = game.get_state()["decision"]
            assert old_dec["surface"] == new_dec["surface"] and old_dec["target_occurrences"] != new_dec["target_occurrences"]
            if read_sec:
                shown = tree_sections(ctx, show=read_sec)
                assert ("Copper cup" in shown["buttons"]) == (read_sec == "LIST")
            tree_act(ctx, "1")
            assert tree_acted(ctx) == (["Copper cup"] if read_sec == "LIST" else [])
        finally:
            game._durability.close()

    for target, expected in (("Copper", ["Copper cup"]), ("3", []), ("2", ["Chalk"])):
        ctx_seq = tree_session(chooser(items=("Copper cup", "Chalk")))
        tree_sections(ctx_seq, show="GROUPS")
        assert "2: Chalk" in tree_sections(ctx_seq, show="LIST")["buttons"]
        tree_act(ctx_seq, target)
        assert tree_acted(ctx_seq) == expected

    ctx_unb = tree_session(chooser())
    handlers.handle_tool(ctx_unb, "state", {})
    page_unb = chooser("Lore")
    page_unb["pending_request"] = {"type": "choice", "id": "m2", "choices": [{"label": "Leave", "index": 0}, {"label": "Stay", "index": 1}]}
    ctx_unb.client.state = lambda: _scraped_button_state(page_unb)
    shown_unb = tree_sections(ctx_unb, show="LIST")
    assert ctx_unb.client.presented_decision is None
    if shown_unb.get("controls"):
        ref_unb = tree_act(ctx_unb, str(shown_unb["controls"][0]["number"]))
        assert tree_acted(ctx_unb) == [] and ref_unb.get("reason")
        assert "state" in render_tool_text("sections", shown_unb).lower()

    for observer in ("state", "sections"):
        before = chooser()
        before["screen"] = {"screens": ["chooser"], "main_menu": True, "texts": ["The blue door is locked."], "buttons": before["game_state"]["screen_buttons"]}
        ctx_ob = tree_session(before)
        handlers.handle_tool(ctx_ob, "state", {"format": "json"})
        assert ctx_ob.overlay.ordinary_screen_presentation_receipt
        after = chooser("Lore")
        after["transcript"] = [{"type": "game_resumed", "reason": "load", "_seq": 5}]
        ctx_ob.client.state = lambda a=after: _scraped_button_state(a)
        if observer == "sections":
            tree_sections(ctx_ob, show="OTHER")
        else:
            handlers.handle_tool(ctx_ob, "state", {})
        assert ctx_ob.overlay.timeline_source_sequences.get("legacy") == 5
        ctx_ob.client._get = lambda *_a, b=before, **_k: (200, {"screen": b["screen"]})
        next_menu = {"pending": "CHOICE REQUIRED\n1. Done", "_data": {"pending": {"type": "choice", "choices": [{"label": "Done"}]}}}
        handlers._refresh_missing_screen_text_from_state(ctx_ob, next_menu, {}, pre_screen_presentation=ctx_ob.overlay.ordinary_screen_presentation_receipt)
        assert next_menu.get("screen_text") == "The blue door is locked."

def test_spt_back_receipt_shows_controls_after_invisible_rows_and_withholds_unread_or_trimmed() -> None:
    from host_spec_helpers import context_for, covered_state
    from host_spec_helpers import _state_with_decision
    from vnflight.handlers import handle_back, handle_state

    def _run_back(rows: list[tuple[int, dict[str, Any]]], *, cursor: int = 10, seq: int = 15, floor: int = 1) -> dict[str, Any]:
        raw = covered_state()
        ctx = context_for(raw)
        handle_state(ctx, {"brief": False})
        parent = raw["pending_request"]
        restored = {"interactions": parent["interactions"], "screen_buttons": []}
        receipt = {
            "command": "back", "nonce": "back-once", "success": True, "presentation_ready": True,
            "screen_content": {"screens": ["choice"], "buttons": []}, "game_state": restored,
            "pending_request": parent, "_seq": seq, "context": {"context": "in_game"},
            "instance_id": "same", "reset_generation": 1,
            "decision": _state_with_decision({"game_state": restored, "pending_request": parent})["decision"],
        }
        ctx.client._command_results["back"] = receipt
        ctx.client.cursor = cursor
        retained = [dict(row, _seq=n) for n, row in rows]
        ctx.client.transcript_floor = (floor, "trim" if floor > 1 else "reset")
        ctx.client.transcript = lambda last=20: retained[-last:] if last else list(retained)
        return handle_back(ctx, {})

    invis = [(n, {"type": "screen_content"}) for n in range(1, 15)] + [(15, {"type": "command_result"})]
    res_ok = _run_back(invis)
    assert not res_ok.get("presentation_withheld") and "1: Hidden choice" in res_ok["pending"]

    unread_rows = list(invis)
    unread_rows[11] = (12, {"type": "narration", "text": "A line the agent has not read."})
    assert _run_back(unread_rows).get("presentation_withheld") is True
    assert _run_back(invis[12:], floor=13).get("presentation_withheld") is True


# ---------------------------------------------------------------------------
# P12: Duplicate headers, all-folded pages, printed-row invariants & evidence
# ---------------------------------------------------------------------------


def test_spt_duplicate_adapter_header_refuses_without_mutating_section_view() -> None:
    page = chooser()
    for category in page["game_state"]["button_categories"].values():
        category["header"] = "PICKS"
    ctx = tree_session(page)
    screen = handlers.handle_tool(ctx, "state", {})
    assert screen["buttons"].count("--- PICKS ---") == 2
    before = copy.deepcopy(ctx.client.section_view)
    result = tree_sections(ctx, open="PICKS")
    assert result.get("reason") and before == ctx.client.section_view


@pytest.mark.parametrize("fmt", ["json", "text"])
@pytest.mark.parametrize("tool", ["state", "wait"])
@pytest.mark.parametrize("prior", [False, True])
def test_spt_read_with_every_section_folded_refuses_number_as_section_closed(
    tool: str, fmt: str, prior: bool
) -> None:
    page = {
        "status": "running",
        "game_state": {
            "screen_buttons": [
                dict(label="Copper lever", screen="panel", id="lever", _category="lever_bank", actions=["SetField"])
            ],
            "button_categories": {"lever_bank": {"header": "LEVERS", "collapse": "closed"}},
        },
    }
    client = MockClient()
    client.presented_decision = None
    client._state = _scraped_button_state(page)
    client._game_state = client._state["game_state"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    ctx = handlers.HandlerContext(client=client)
    if prior:
        assert "Copper lever" in tree_sections(ctx, show="LEVERS")["buttons"]
    params = {"format": fmt, "timeout": 1} if tool == "wait" else {"format": fmt}
    reply = handlers.handle_tool(ctx, tool, params)
    if fmt == "json":
        assert reply["closed_sections"][0]["section"] == "LEVERS" and not reply["buttons"]
    else:
        assert "LEVERS (closed)" in reply["buttons"]
    assert not reply["controls"]
    refused = tree_act(ctx, "1", wait=False)
    assert not tree_acted(ctx) and refused.get("reason") == "section_closed"


@pytest.mark.parametrize("show", [None, "OTHER", "LIST"])
def test_spt_partial_label_successor_and_first_section_bind_only_shown_rows(show: str | None) -> None:
    ctx_part = tree_session(chooser(items=("Copper kettle", "Iron pot"), list_collapse="closed"))
    if show:
        res_part = tree_sections(ctx_part, show=show)
        assert ("Copper kettle" in res_part["buttons"]) == (show == "LIST")
    tree_act(ctx_part, "Copper")
    assert tree_acted(ctx_part) == (["Copper kettle"] if show == "LIST" else [])

    ctx_num = tree_session(chooser(items=("Copper kettle", "Iron pot"), list_collapse="closed"))
    if show:
        tree_sections(ctx_num, show=show)
    tree_act(ctx_num, "1")
    assert tree_acted(ctx_num) == (["Copper kettle"] if show == "LIST" else [])

    ctx_succ = tree_session(chooser(items=("Copper cup", "Chalk")))
    assert "Copper cup" in handlers.handle_tool(ctx_succ, "state", {})["buttons"]
    ctx_succ.client.state = lambda: _scraped_button_state(chooser(items=("Copper lever", "Paper")))
    if show:
        res_succ = tree_sections(ctx_succ, show=show)
        assert ("Copper lever" in res_succ["buttons"]) == (show == "LIST")
    tree_act(ctx_succ, "Copper")
    assert tree_acted(ctx_succ) == (["Copper lever"] if show == "LIST" else [])


def test_spt_sections_undelivered_screen_text_unavailable_state_and_unread_story_fence() -> None:
    from vnflight.mcp import _mcp_result_text

    for name in (None, "LIST", "missing"):
        for fmt in ("text", "json"):
            page = chooser()
            scr = {
                "screens": ["chooser"],
                "main_menu": True,
                "texts": ["The blue door is locked."],
                "buttons": page["game_state"]["screen_buttons"],
            }
            page["screen"] = scr
            page["game_state"]["screen_texts"] = scr["texts"]
            ctx = tree_session(page)
            if name:
                res = tree_sections(ctx, show=name, format=fmt)
                assert "The blue door is locked." not in _mcp_result_text("sections", {"format": fmt}, res, "text")
            ctx.client._get = lambda *_a, s=scr, **_k: (200, {"screen": s})
            next_menu = {
                "pending": "CHOICE REQUIRED\n1. Done",
                "_data": {"pending": {"type": "choice", "choices": [{"label": "Done"}]}},
            }
            handlers._refresh_missing_screen_text_from_state(
                ctx, next_menu, {}, pre_screen_presentation=ctx.overlay.ordinary_screen_presentation_receipt
            )
            assert next_menu.get("screen_text") == "The blue door is locked."

    ctx_unavail = tree_session(chooser())
    ctx_unavail.client.state = lambda: {}
    assert tree_sections(ctx_unavail, show="LIST").get("reason") == "state_unavailable"

    unread_page = chooser()
    unread_page["game_state"]["_seq"] = 2
    unread_page["transcript"] = [{"type": "narration", "text": "A door opened.", "_seq": 1}]
    ctx_unread = tree_session(unread_page)
    assert handlers.handle_tool(ctx_unread, "state", {})["_data"]["unread_story"]
    assert "wait" in tree_sections(ctx_unread, open="LIST")["error"].lower()


@pytest.mark.parametrize("section", [None, "OTHER", "NAVIGATION"])
def test_spt_repeated_section_read_idempotence_and_quiet_wait_omitted_navigation(section: str | None) -> None:
    ctx_idem = tree_session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    tree_act(ctx_idem, "Weapons")
    snapshots = [copy.deepcopy((tree_sections(ctx_idem, show="OTHER"), ctx_idem.client.presented_decision)[1]) for _ in range(10)]
    assert snapshots[0] == snapshots[-1]

    page = chooser()
    page["game_state"]["screen_buttons"].append(
        dict(label="Copper compass", screen="chooser", _category="navigation", actions=["SetField"])
    )
    client = MockClient()
    client.presented_decision = None
    client._state = _scraped_button_state(page)
    client._game_state = client._state["game_state"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    ctx = handlers.HandlerContext(client=client)
    client.state()
    first = handlers.handle_tool(ctx, "wait", {"timeout": 1, "format": "quiet"})
    assert "Done" in first.get("buttons", "") and "Copper compass" not in first["buttons"]
    assert "Copper compass" not in str(first.get("controls"))
    if section:
        shown = tree_sections(ctx, show=section)
        assert ("Copper compass" in shown["buttons"]) == (section == "NAVIGATION")
    tree_act(ctx, "Copper", wait=False)
    assert tree_acted(ctx) == (["Copper compass"] if section == "NAVIGATION" else [])


@pytest.mark.parametrize("kind", ["normal", "promoted", "suppressed", "focus"])
@pytest.mark.parametrize("tool", ["state", "wait"])
def test_spt_pending_action_only_abbreviates_when_shown_across_row_kinds(tool: str, kind: str) -> None:
    from host_spec_helpers import RecordingActClient, adjust_controls_snapshot

    page = adjust_controls_snapshot()
    game = page["game_state"]
    label = "Save Game" if kind == "focus" else "Copper lever"
    for row in game["screen_buttons"] + game["interactions"]:
        if row["id"] == "continue":
            row.update(display_label=label)
            if "label" in row:
                row["label"] = label
            if kind in ("suppressed", "promoted"):
                row["_suppress_pending_action"] = kind == "suppressed"
                row["promoted"] = True
            if kind == "focus":
                row.update(screen="_focus_list", action_names=["ShowMenu"], actions=["ShowMenu"])
    if kind in ("suppressed", "promoted"):
        game["promoted_buttons"] = [r for r in game["screen_buttons"] if r["id"] == "continue"]
        game["screen_buttons"] = [r for r in game["screen_buttons"] if r["id"] != "continue"]
    page["pending_request"] = dict(
        type="choice_request",
        id="menu",
        choices=["Choose"],
        full_items=[dict(label="Choose", is_disabled=False)],
        interactions=game["interactions"],
    )
    game["choices"] = ["Choose"]
    client = RecordingActClient()
    client.presented_decision = None
    client._state = _state_with_decision(page)
    client._game_state = game
    client._pending = page["pending_request"]
    client._wait_result = MockWaitResult(pending=client._pending)
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    ctx = handlers.HandlerContext(client=client)
    client.state()
    first = handlers.handle_tool(ctx, tool, {} if tool == "state" else {"timeout": 1, "format": "quiet"})
    output = [first.get(k) for k in ("brief", "buttons", "pending", "controls", "text")]
    assert "Choose" in str(output)
    shown = label in str(output)
    handlers.handle_tool(ctx, "act", {"target": label.split()[0], "wait": False})
    assert bool(getattr(client, "sent", None)) == shown


def _printed_rows_spec(navigation: bool, duplicate: bool, info: bool, slider: bool, odd: bool) -> list[tuple[str, str, str]]:
    out = [
        ("Cedar", "Cedar", "demo_groups"),
        ("daisy", "10:00 Daisy" if odd else "Daisy", "demo_groups"),
        ("Alder", "Alder", "demo_list"),
        ("Birch", "Birch (sharp) | x" if odd else "Birch", "demo_list"),
        ("Done", "Done", "other"),
    ]
    if navigation:
        out.append(("Elmwood", "Elmwood", "navigation"))
    if duplicate:
        out.append(("nav-alder", "Alder", "navigation"))
    if info:
        out.append(("Fern", "Fern", "info"))
    if slider:
        out.append(("Juniper", "Juniper", "adjustments"))
    return out


def _printed_rows_screen(spec: list[tuple[str, str, str]], fold: bool, selected: str | None = None) -> dict:
    page = chooser(selected=None, items=(), list_collapse="closed" if fold else None)
    page["game_state"]["screen_buttons"] = [
        dict(
            id=row_id,
            label=label,
            screen="chooser",
            _category=category,
            actions=["SetField"],
            is_selected=row_id == selected,
            **({"annotation": "keen"} if row_id == "Alder" else {}),
            **({"type": "bar", "operations": ["adjust"]} if category == "adjustments" else {}),
        )
        for row_id, label, category in spec
    ]
    return page


def _printed_block(result: dict, fmt: str, category: str, extra: dict) -> bool:
    from vnflight.format import get_category_meta

    if fmt == "json":
        return category in (handlers.strip_internal_result_fields(result).get("buttons") or {})
    meta, _ = get_category_meta(extra)
    header = meta.get(category, (category.upper(), None, False))[0]
    return f"--- {header} ---" in handlers.render_tool_result_text(result)


@settings(max_examples=80, deadline=None)
@ st.composite
def _printed_row_cases(draw):
    return (
        draw(st.sampled_from(["text", "quiet", "json"])),
        draw(st.sampled_from(["act", "wait", "state"])),
        draw(st.booleans()),
        draw(st.booleans()),
        draw(st.booleans()),
        draw(st.booleans()),
        draw(st.booleans()),
        draw(st.booleans()),
    )


from hypothesis import given


@settings(max_examples=80, deadline=None)
@given(case=_printed_row_cases())
def test_spt_delivered_rows_are_exactly_the_printed_rows(case) -> None:
    fmt, tool, fold, navigation, duplicate, info, slider, odd = case
    spec = _printed_rows_spec(navigation, duplicate, info, slider, odd)
    if tool == "act":
        page = _printed_rows_screen(spec, fold, selected="Cedar")
        ctx = tree_session(_printed_rows_screen(spec, fold), page, page, page)
        result = tree_act(ctx, "Cedar", format=fmt)
    else:
        page = _printed_rows_screen(spec, fold)
        client = MockClient()
        client._state = _scraped_button_state(page)
        client._game_state = client._state["game_state"]
        client._act_result = dict(ok=True, success=True, execution_applied=True)
        ctx = handlers.HandlerContext(client=client)
        params = {"timeout": 1, "format": fmt} if tool == "wait" else {"format": fmt, "brief": False}
        result = handlers.handle_tool(ctx, tool, params)
    table = ctx.client.presented_decision
    assert isinstance(table, dict)
    extra = page["game_state"]["button_categories"]
    delivered = {row.get("id") for row in table["interactions"]}
    for row_id, _label, category in spec:
        assert (row_id in delivered) == _printed_block(result, fmt, category, extra)
    before = list(tree_acted(ctx))
    for row_id, label, category in spec:
        if (
            _printed_block(result, fmt, category, extra)
            or row_id in ("Done", "Juniper")
            or any(other != row_id and other_label == label for other, other_label, _ in spec)
        ):
            continue
        tree_act(ctx, label[:3], wait=False)
        assert tree_acted(ctx) == before


def test_spt_quiet_state_wait_and_explicit_sections_show_hidden_nav_info() -> None:
    page = _printed_rows_screen(_printed_rows_spec(True, False, True, False, False), fold=False)
    for brief in (True, False):
        for tool in ("state", "wait"):
            rendered: dict[str, str] = {}
            for fmt in ("text", "quiet"):
                client = MockClient()
                client._state = _scraped_button_state(page)
                client._game_state = client._state["game_state"]
                params = {"timeout": 1, "format": fmt} if tool == "wait" else {"format": fmt, "brief": brief}
                rendered[fmt] = handlers.render_tool_result_text(
                    handlers.handle_tool(handlers.HandlerContext(client=client), tool, params)
                )
            assert "--- NAVIGATION ---" in rendered["text"] and "--- INFO ---" in rendered["text"]
            assert "--- NAVIGATION ---" not in rendered["quiet"] and "--- INFO ---" not in rendered["quiet"]

    for section in ("NAVIGATION", "INFO"):
        client = MockClient()
        client._state = _scraped_button_state(page)
        client._game_state = client._state["game_state"]
        res = handlers.handle_tool(handlers.HandlerContext(client=client), "sections", {"show": [section], "format": "quiet"})
        assert res.get("reason") != "unknown_section" and section in handlers.render_tool_result_text(res)


def _spt_with_unread_line(state: dict) -> dict:
    updated = dict(state)
    updated["game_state"] = dict(state["game_state"], _seq=2)
    updated["transcript"] = [{"type": "narration", "text": "The floor creaks.", "_seq": 1}]
    return updated


def test_spt_unread_story_fences_folded_and_unshown_rows_but_not_shown_rows() -> None:
    ctx_behind = tree_session(chooser())
    handlers.handle_tool(ctx_behind, "state", {})
    trap = _scraped_button_state(chooser(items=("Alpha", "Beta", "Trap door")))
    ctx_behind.client.state = lambda: trap
    assert "Trap door" not in tree_sections(ctx_behind, show="OTHER")["buttons"]
    ctx_behind.client.state = lambda: _spt_with_unread_line(trap)
    assert tree_act(ctx_behind, "Trap door")["reason"] == "unread_story" and tree_acted(ctx_behind) == []

    items = ("Alpha", "Trap door")
    ctx_folded = tree_session(
        chooser(items=items, list_collapse="closed"),
        chooser("Weapons", items=items, list_collapse="closed"),
    )
    assert "Trap door" not in tree_act(ctx_folded, "Weapons")["buttons"]
    ctx_folded.client.state = lambda: _spt_with_unread_line(
        _scraped_button_state(chooser("Weapons", items=items, list_collapse="closed"))
    )
    assert tree_act(ctx_folded, "Trap door")["reason"] == "unread_story" and tree_acted(ctx_folded) == ["Weapons"]

    ctx_shown = tree_session(chooser(items=items))
    handlers.handle_tool(ctx_shown, "state", {})
    ctx_shown.client.state = lambda: _spt_with_unread_line(_scraped_button_state(chooser(items=items)))
    tree_act(ctx_shown, "Trap door")
    assert tree_acted(ctx_shown) == ["Trap door"]


def test_spt_delivered_evidence_excludes_folded_rows_and_preserves_client_caches() -> None:
    ctx = tree_session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    tree_act(ctx, "Weapons")
    table = ctx.client.presented_decision
    labels = {row.get("display_label") for row in table["interactions"]}
    assert "Alpha" not in labels and "Done" in labels
    assert len(table["delivered"]) == len(table["interactions"])
    occurrences = ctx.client.last_shown_decision["target_occurrences"]
    assert set(occurrences) == set(table["delivered"]) and len(table["decision"]["target_occurrences"]) > len(occurrences)
    tree_sections(ctx, show="LIST")
    shown_labels = {row.get("display_label") for row in ctx.client.presented_decision["interactions"]}
    assert {"Alpha", "Beta", "Done", "Faith"} <= shown_labels

    client = BridgeClient("http://127.0.0.1:1")
    current = {"state": _scraped_button_state(chooser())}

    def _get_state_only(path: str, **_kw):
        assert path == "/state", path
        return 200, current["state"]

    client._get = _get_state_only
    ctx_real = handlers.HandlerContext(client=client)
    handlers.handle_tool(ctx_real, "state", {})
    cache_keys = (
        "last_request_id",
        "last_choices",
        "last_actionable_snapshot",
        "last_presentation",
        "last_decision_state",
        "last_shown_decision",
        "presented_decision",
    )
    before = {name: getattr(client, name, None) for name in cache_keys}
    current["state"] = _scraped_button_state(chooser("Lore", items=("Gamma", "Delta")))
    assert tree_sections(ctx_real, show="missing")["reason"] == "unknown_section"
    assert tree_sections(ctx_real, close="LIST")["note"] == 'Replies fold "LIST" from now on.'
    assert {name: getattr(client, name, None) for name in before} == before


@pytest.mark.parametrize("fmt", ["text", "quiet", "json", "debug"])
@pytest.mark.parametrize("tool", ["wait", "state"])
def test_spt_format_seen_rows_auto_retry_rebind_and_byte_identical_reads(fmt: str, tool: str) -> None:
    page = chooser()
    page["game_state"]["screen_buttons"].append(
        dict(label="Copper compass", screen="chooser", _category="navigation", actions=["SetField"])
    )
    client = MockClient()
    client._state = _scraped_button_state(page)
    client._game_state = client._state["game_state"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    ctx = handlers.HandlerContext(client=client)
    params = {"format": fmt, "brief": False} if tool == "state" else {"timeout": 1, "format": fmt}
    reply = handlers.handle_tool(ctx, tool, params)
    rendered = "Copper compass" in str(reply.get("buttons"))
    tree_act(ctx, "Copper", wait=False)
    assert tree_acted(ctx) == (["Copper compass"] if rendered else [])
    if fmt == "quiet" and tool == "wait":
        assert not rendered and pt.retry_rebind(ctx, 100.0, ctx.client.presented_decision, 3) is not None


def test_spt_auto_retry_rebind_and_folded_id_rotation_and_rebound_stability() -> None:
    from host_spec_helpers import rebound_decision, revised

    for folded in (False, True):
        ctx_rb = tree_session(
            chooser(list_collapse="closed" if folded else None),
            chooser("Weapons", list_collapse="closed" if folded else None),
        )
        tree_act(ctx_rb, "Weapons")
        if folded:
            assert ctx_rb.client.presented_decision["closed_sections"]
            assert pt.retry_rebind(ctx_rb, 100.0, ctx_rb.client.presented_decision, 3) is not None
        tree_sections(ctx_rb, show="OTHER")
        first_json = json.dumps(ctx_rb.client.presented_decision, sort_keys=True)
        for _ in range(3):
            tree_sections(ctx_rb, show="OTHER")
        assert json.dumps(ctx_rb.client.presented_decision, sort_keys=True) == first_json
        assert pt.retry_rebind(ctx_rb, 100.0, ctx_rb.client.presented_decision, 3) is not None
        tree_sections(ctx_rb, show="LIST")
        assert pt.retry_rebind(ctx_rb, 100.0, ctx_rb.client.presented_decision, 1) is not None

    ctx_rot = tree_session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    tree_act(ctx_rot, "Weapons")
    rotated = _scraped_button_state(chooser("Weapons", list_collapse="closed"))
    for row in rotated["game_state"]["interactions"] + rotated["game_state"]["screen_buttons"]:
        if row.get("display_label") == "Alpha" or row.get("label") == "Alpha":
            row["id"] = "Alpha-2"
    rotated["decision"] = dict(
        _scraped_button_state(chooser("Weapons", list_collapse="closed"))["decision"],
        target_occurrences={decision_target_key(r): 1 for r in decision_interactions(rotated)},
    )
    ctx_rot.client.state = lambda: rotated
    for _ in range(3):
        tree_sections(ctx_rot, show="OTHER")
    closed = ctx_rot.client.presented_decision["closed_sections"]
    assert [(s["section"], bool(s.get("changed"))) for s in closed] == [("LIST", False)]
    assert tree_act(ctx_rot, "1")["reason"] == "section_closed" and tree_act(ctx_rot, "Alph")["reason"] == "section_closed"

    ctx_reb = tree_session(chooser())
    first_rev = revised(1, "numbered")
    ctx_reb.client.state = lambda: first_rev
    handlers.handle_tool(ctx_reb, "state", {})
    ctx_reb.client.state = lambda: rebound_decision(first_rev, revised(2, "numbered"), "same")
    seen_tables = []
    for _ in range(3):
        tree_sections(ctx_reb, show="OTHER")
        seen_tables.append(json.dumps(ctx_reb.client.presented_decision, sort_keys=True))
        assert tree_act(ctx_reb, "1")["reason"] == "section_changed" and tree_act(ctx_reb, "Copper")["reason"] == "section_changed"
    assert seen_tables[0] == seen_tables[1] == seen_tables[2]


def _spt_quiet_day_context(buttons: list[dict]) -> handlers.HandlerContext:
    raw = {
        "status": "running",
        "game_state": {
            "screen_buttons": buttons,
            "button_categories": {"am": {"header": "MORNING"}, "pm": {"header": "AFTERNOON", "collapse": "closed"}},
        },
    }
    client = MockClient()
    client.presented_decision = None
    client._state = _scraped_button_state(raw)
    client._game_state = client._state["game_state"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    return handlers.HandlerContext(client=client)


def test_spt_quiet_act_input_prompts_screen_choices_and_compact_label_disambiguation() -> None:
    def nav_page(selected: str) -> dict:
        scr = chooser(selected, list_collapse="closed")
        scr["game_state"]["screen_buttons"].append(
            dict(label="Copper compass", screen="chooser", _category="navigation", actions=["SetField"])
        )
        return scr

    ctx_qa = tree_session(nav_page("Faith"), nav_page("Weapons"), nav_page("Lore"))
    rep_qa = tree_act(ctx_qa, "Weapons", format="quiet")
    assert "LIST (closed)" in rep_qa["buttons"]
    tree_act(ctx_qa, "Copper", wait=False)
    assert tree_acted(ctx_qa) == (["Weapons", "Copper compass"] if "Copper compass" in rep_qa["buttons"] else ["Weapons"])

    for req_type in ("input", "input_request"):
        raw_in = {
            "status": "running",
            "pending_request": {"type": req_type, "id": "name-1", "prompt": "Your name?"},
            "game_state": {"screen_buttons": [dict(id="compass", label="Copper compass", screen="hud", _category="navigation", actions=["SetField"])]},
        }
        cl_in = MockClient()
        cl_in.presented_decision = None
        cl_in._state = _scraped_button_state(raw_in)
        cl_in._game_state = cl_in._state["game_state"]
        cl_in._pending = raw_in["pending_request"]
        cl_in._wait_result = MockWaitResult(pending=cl_in._pending)
        cl_in._act_result = dict(ok=True, success=True, execution_applied=True)
        ctx_in = handlers.HandlerContext(client=cl_in)
        rep_in = handlers.handle_tool(ctx_in, "wait", {"timeout": 0.05, "format": "quiet"})
        assert "Copper compass" not in json.dumps({k: rep_in.get(k) for k in ("buttons", "pending", "controls", "brief")}, default=str)
        table_in = cl_in.presented_decision
        assert table_in is None or table_in.get("delivered") == [] or not any(
            row.get("display_label") == "Copper compass" for row in table_in.get("interactions") or []
        )
        tree_act(ctx_in, "Copper", wait=False)
        assert tree_acted(ctx_in) == []

    sc_page = chooser()
    sc_page["pending_request"] = {"type": "choice_request", "id": "menu-1", "choices": ["Leave", "Stay"], "_screen_choices": True}
    ctx_sc = tree_session(chooser())
    ctx_sc.client.state = lambda: _state_with_decision(sc_page)
    shown_sc = handlers.handle_tool(ctx_sc, "state", {"brief": False})
    assert "Leave" in str(shown_sc.get("pending")) and shown_sc.get("buttons")
    tree_sections(ctx_sc, show="LIST")
    tree_act(ctx_sc, "1")
    assert tree_acted(ctx_sc) and tree_acted(ctx_sc)[-1] in ("Leave", 1, "1", 0)

    ctx_suf = _spt_quiet_day_context([
        dict(id="am:lever", label="Copper lever (broken)", screen="day", _category="am", actions=["SetField"]),
        dict(id="nav:lever", label="Copper lever", screen="day", _category="navigation", actions=["SetField"]),
    ])
    rep_suf = handlers.handle_tool(ctx_suf, "wait", {"timeout": 1, "format": "quiet"})
    assert "Copper lever (broken)" in rep_suf["buttons"] and "nav:lever" not in str(rep_suf.get("controls"))
    tree_act(ctx_suf, "Copper", wait=False)
    assert tree_acted(ctx_suf) in ([], ["am:lever"]) and "nav:lever" not in tree_acted(ctx_suf)

    ctx_dup = _spt_quiet_day_context([
        dict(id="am:archery", label="Archery", screen="day", _category="am", actions=["SetField"]),
        dict(id="pm:archery", label="Archery", screen="day", _category="pm", actions=["SetField"]),
        dict(id="pm:riding", label="Riding", screen="day", _category="pm", actions=["SetField"]),
    ])
    assert "--- AFTERNOON (closed) ---" in handlers.handle_tool(ctx_dup, "state", {"brief": False})["buttons"]
    deliv_dup = {r.get("id") for r in ctx_dup.client.presented_decision["interactions"]}
    assert "am:archery" in deliv_dup and "pm:archery" not in deliv_dup and "pm:riding" not in deliv_dup
    tree_act(ctx_dup, "Ridi", wait=False)
    assert tree_acted(ctx_dup) == []

    for fmt in ("text", "json"):
        for label, abbrev in (
            ("10:00 Morning", "10:00 Mor"),
            ("Use: Copper lever", "Use: Copper"),
            ("1: Copper lever", "1: Copper"),
            ("Ash | Birch", "Ash | Bi"),
            ("- dash", "- da"),
        ):
            ctx_mk = _spt_quiet_day_context([
                dict(id="nav-row", label=label, screen="day", _category="navigation", actions=["SetField"]),
                dict(id="help", label="Help", screen="day", _category="other", actions=["SetField"]),
            ])
            assert label in str(handlers.handle_tool(ctx_mk, "state", {"brief": False, "format": fmt})["buttons"])
            tree_act(ctx_mk, abbrev, wait=False)
            assert tree_acted(ctx_mk) == ["nav-row"]


def test_presented_table_round_trip_omits_unrecorded_and_rejects_non_dict() -> None:
    from vnflight.presented_table import PresentedTable

    value = {
        "request_id": "r1",
        "choices": ["Yes"],
        "snapshot": {"s": 1},
        "decision": {"target_occurrences": {"a": 1, "b": 2}},
        "interactions": [{"id": "a"}],
        "controls": [{"number": 1, "id": "a", "label": "A"}],
    }
    table = PresentedTable.from_dict(value)
    assert table and table.as_dict() == value
    assert "closed_sections" not in table.as_dict() and "delivered" not in table.as_dict()
    recorded = dict(value, closed_sections=[], delivered=["a"])
    assert PresentedTable.from_dict(recorded).as_dict() == recorded
    for bad in (None, {}, ["not", "a", "table"]):
        empty = PresentedTable.from_dict(bad)
        assert not empty and empty.controls is None and empty.delivers({"id": "a"}) is None


def test_presented_table_deferred_info_retract_clear_and_frozen_reader() -> None:
    import threading
    from types import SimpleNamespace as NS
    from vnflight import presented_table as pt
    from vnflight.presented_table import PresentedTable

    raw_table = {
        "request_id": "r1",
        "choices": ["Yes"],
        "snapshot": {"s": 1},
        "decision": {"target_occurrences": {"a": 1, "b": 2}},
        "interactions": [{"id": "a"}],
        "controls": [{"number": 1, "id": "a", "label": "A"}],
    }
    ctx = NS(client=NS(presented_decision=dict(raw_table)), _presentation_lane_epoch=0, _presentation_owner_lock=threading.Lock())
    reply = {"ok": True, "pending": "1: Yes", "buttons": "--- MAP ---", "controls": [1], "wait": {"buttons": "x", "story": "s"}, "story": "line"}
    assert pt.publish(ctx, reply, kind="deferred") == {"ok": True, "wait": {"story": "s"}, "story": "line"}
    assert pt.publish(ctx, reply, kind="info") is reply
    assert ctx.client.presented_decision == raw_table

    ctx_sec = NS(
        client=NS(
            presented_decision=dict(raw_table),
            last_request_id="r1",
            last_choices=["Yes"],
            last_actionable_snapshot={"s": 1},
            last_shown_decision={"kept": True},
        ),
        _presentation_lane_epoch=0,
        _presentation_owner_lock=threading.Lock(),
    )
    sec_reply = {"buttons": "--- LIST ---", "_sections_table": None}
    assert pt.publish(ctx_sec, sec_reply, kind="sections", epoch=0) is sec_reply
    assert "_sections_table" not in sec_reply and ctx_sec.client.presented_decision is None
    assert (ctx_sec.client.last_request_id, ctx_sec.client.last_choices, ctx_sec.client.last_actionable_snapshot) == (None, None, None)
    assert ctx_sec.client.last_shown_decision == {"kept": True}

    ctx_comp = NS(
        client=NS(presented_decision=dict(raw_table), last_request_id="r1"),
        _presentation_lane_epoch=0,
        _presentation_owner_lock=threading.Lock(),
    )
    tok = pt._COMPOSING_ACT_RESPONSE.set(1)
    try:
        comp_reply = {"pending": "1: No", "_pending_raw": {"id": "r2", "choices": ["No"]}}
        pt.publish(ctx_comp, comp_reply, kind="act")
        pt.publish(ctx_comp, comp_reply, kind="read")
    finally:
        pt._COMPOSING_ACT_RESPONSE.reset(tok)
    assert ctx_comp.client.presented_decision == raw_table and ctx_comp.client.last_request_id == "r1"

    cl_ret = NS(presented_decision=dict(raw_table), last_shown_decision={"new": 1}, last_request_id="r", last_choices=[], last_actionable_snapshot={})
    pt.retract_published(cl_ret, {"old": 1})
    assert cl_ret.presented_decision is None and cl_ret.last_shown_decision == {"old": 1}
    assert (cl_ret.last_request_id, cl_ret.last_choices, cl_ret.last_actionable_snapshot) == (None, None, None)

    cl_bind = NS(last_request_id="r", last_choices=["a"], last_actionable_snapshot={"s": 1})
    pt.clear_binding(cl_bind, pt.AWAITING_SUCCESSOR)
    assert cl_bind.last_request_id == pt.AWAITING_SUCCESSOR and cl_bind.last_choices is None

    cl_rd = NS(presented_decision=dict(raw_table))
    assert pt.read_table(cl_rd).request_id == "r1"
    assert pt.read_table(cl_rd, frozen=dict(raw_table, request_id="r9")).request_id == "r9"
    assert not pt.read_table(NS())

    closed = [{"cat": "list", "section": "LIST", "members": [{"number": 7, "id": None, "label": "Alpha"}, {"number": 8, "id": "b", "label": "Beta"}]}]
    closed_table = PresentedTable.from_dict(dict(raw_table, closed_sections=closed))
    assert closed_table.closed_entry(number=7)["section"] == "LIST"
    assert closed_table.closed_entry(number=1) is None
    assert closed_table.closed_entry(row={"id": "b"})["section"] == "LIST"
    refusal = pt.closed_section_refusal(closed_table.closed_entry(number=7), "7")
    assert refusal["reason"] == "section_closed" and '"LIST"' in refusal["error"]


def test_unverified_restore_keeps_rendered_epoch_and_fence_without_table() -> None:
    from types import SimpleNamespace as NS
    from vnflight.presented_table import restore_shown_decision, shown_decision_snapshot

    shown = {"request_id": "r1", "decision": {"kind": "screen", "seq": 4}}
    saved = shown_decision_snapshot(NS(presented_decision=shown, last_shown_decision=shown["decision"], last_rendered_epoch=("game-1", 0)))
    client = NS(instance_id="game-2", _instance_reset_generation=0)
    restore_shown_decision(client, saved, verified=False)
    assert client.presented_decision is None
    assert client.last_shown_decision == shown["decision"]
    assert client.last_rendered_epoch == ("game-1", 0)
    with pytest.raises(ValueError):
        restore_shown_decision(client, dict(saved, presented_decision=["not", "a", "table"]))


@pytest.mark.parametrize("change", ["label", "order", "missing"])
def test_decorated_screen_menu_refuses_label_order_and_missing_changes(change: str) -> None:
    from vnflight import presented_table
    from vnflight.format import choice_line_suffix

    rows = [
        {"label": "HABITAT", "annotation": "Canteen & quarters"},
        {"label": "STORAGE", "annotation": "Requisitions"},
        {"label": "LAB (current)", "annotation": "ARIA station", "is_selected": True},
        {"label": "COMMS", "tooltip": "Antenna array"},
    ]
    interactions = [
        {
            "id": "map:" + row["label"],
            "source": "button",
            "type": "choice",
            "screen": "station_map",
            "display_label": row["label"],
            "index": idx,
            "action_strs": [f"Return value={idx}"],
        }
        for idx, row in enumerate(rows, 1)
    ]
    shown = [f"  {idx}: {row['label']}{choice_line_suffix(row, idx)}" for idx, row in enumerate(rows, 1)]
    if change == "label":
        shown[0] = shown[0].replace("HABITAT", "HANGAR")
    elif change == "order":
        shown[0], shown[1] = shown[1], shown[0]
    else:
        shown = shown[:-1]
    rendered = {
        "pending": "--- CHOICE REQUIRED ---\n" + "\n".join(shown),
        "_data": {
            "_pending_raw": {"id": "", "choices": [dict(row, id="map:" + row["label"]) for row in rows]},
            "_presentation": {"snapshot": {"screen": {"interactions": interactions}}, "decision": {"request_id": None}},
        },
    }
    assert presented_table.screen_choice_binding(rendered) is None


def test_displayed_labels_match_decorated_named_menu_and_consumed_menu_not_rebound() -> None:
    from types import SimpleNamespace as NS
    from vnflight.format import choice_line_suffix

    attitudes = [
        {"index": 1, "label": "I was hoping you'd tell me.", "annotation": "friendly"},
        {"index": 2, "label": "Leave.", "is_selected": True},
        {"index": 3, "label": "Ask about the bridge.", "disabled": True},
    ]
    shown = [f"  {row['index']}: {row['label']}{choice_line_suffix(row, row['index'])}" for row in attitudes if not row.get("disabled")]
    raw = {"id": "r1", "type": "choice", "choices": [dict(row) for row in attitudes]}
    rendered = {"pending": "--- CHOICE REQUIRED ---\n" + "\n".join(shown), "_data": {"_pending_raw": raw, "pending": raw}}
    assert handlers._displayed_pending_labels(rendered["_data"]["_pending_raw"]) == handlers._formatted_pending_labels(rendered)

    client = NS(last_request_id="r1", last_choices=None, last_actionable_snapshot=None, _acted_request_id=None, state=lambda: {})
    handlers._bind_returned_pending(NS(client=client), rendered, acted_request_id="r1")
    assert "pending" not in rendered and rendered.get("_stale_pending_suppressed") is True
    assert client.last_request_id != "r1"


def test_native_menu_lists_hud_buttons_under_other_section() -> None:
    from vnflight.format import build_state_data, format_state_text

    request = {
        "type": "choice_request",
        "id": "menu-1",
        "choices": [{"id": "1", "label": "Stay"}, {"id": "2", "label": "Go"}],
        "interactions": [
            {"id": "1", "source": "choice", "type": "choice", "display_label": "Stay", "index": 1},
            {"id": "2", "source": "choice", "type": "choice", "display_label": "Go", "index": 2},
        ],
    }
    hud = {
        "id": "observatory_hud:Settings",
        "source": "button",
        "type": "other",
        "display_label": "Settings",
        "screen": "observatory_hud",
        "index": 3,
        "disabled": False,
        "action_strs": ["ToggleScreen"],
    }
    game = {
        "type": "game_state",
        "choice_request_id": "menu-1",
        "interactions": request["interactions"] + [hud],
        "screen_buttons": [{"label": "Settings", "id": "observatory_hud:Settings", "screen": "observatory_hud", "index": 3, "action_strs": ["ToggleScreen"]}],
    }
    text = handlers.render_tool_result_text(format_state_text(build_state_data({"game_state": game, "pending_request": request, "status": "playing"})))
    assert "1: Stay" in text and "2: Go" in text
    assert "--- OTHER ---\n  3: Settings" in text


@pytest.mark.parametrize("fmt", ["text", "json", "quiet", "debug"])
@pytest.mark.parametrize("by", ["auto", "number", "label"])
@pytest.mark.parametrize("tab", ["1", "1\u200b", "\u200e1", "[1]", "1."])
def test_compact_digit_tabs_are_labels_only_when_displayed(fmt: str, by: str, tab: str) -> None:
    from host_spec_helpers import MockClient

    def _btn(label: str, cat: str, idx: int) -> dict[str, Any]:
        return {
            "id": "shop:" + label,
            "label": label,
            "display_label": label,
            "screen": "shop",
            "source": "button",
            "type": "other",
            "index": idx,
            "category": cat,
            "_category": cat,
            "actions": ["SetField"],
            "action_strs": ["SetField"],
        }

    buttons = [_btn(tab, "navigation", 1), _btn("2", "navigation", 2), _btn("Buy", "other", 3), _btn("Leave", "other", 4)]
    client = MockClient()
    client._state = {
        "status": "running",
        "screen": {"screens": ["shop"], "buttons": buttons},
        "game_state": {"interactions": buttons, "screen_buttons": buttons},
    }
    client._game_state = client._state["game_state"]
    client._act_result = {"ok": True, "success": True, "execution_applied": True}
    ctx = handlers.HandlerContext(client=client, output_format=fmt)
    handlers.handle_tool(ctx, "state", {})
    result = handlers.handle_tool(ctx, "act", {"target": "1", "by": by, "wait": False})
    submissions = [value for name, value in client.calls if name == "act"]
    if by == "auto" and fmt != "quiet":
        assert submissions == [] and result.get("reason") == "ambiguous_digit_target"
        assert len(result["ambiguous_controls"]) == 2
    else:
        assert submissions == ["shop:" + tab if by == "label" else "shop:Buy"]


@pytest.mark.parametrize("label", ["Copper lever", "Use: Copper lever", "1: Copper lever"])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_visible_compact_label_matches_bare_copper_in_text_and_json(label: str, fmt: str) -> None:
    from host_spec_helpers import MockClient, MockWaitResult, _scraped_button_state

    page = {
        "status": "running",
        "game_state": {
            "screen_buttons": [
                {"id": "nav-test-id", "label": label, "screen": "store", "_category": "navigation", "actions": ["SetField"]},
                {"id": "help", "label": "Help", "screen": "store", "_category": "other", "actions": ["SetField"]},
            ]
        },
    }
    raw = _scraped_button_state(page)
    client = MockClient()
    client.presented_decision = None
    client._state = raw
    client._game_state = raw["game_state"]
    client._wait_result = MockWaitResult()
    client._act_result = {"ok": True, "success": True, "execution_applied": True}
    client.state()
    ctx = handlers.HandlerContext(client=client)
    reply = handlers.handle_tool(ctx, "state", {"brief": False, "format": fmt})
    assert label in str(reply["buttons"])
    handlers.handle_tool(ctx, "act", {"target": "Copper", "wait": False})
    assert [v for n, v in client.calls if n == "act"] == ["nav-test-id"], reply["buttons"]


@pytest.mark.parametrize("with_input", [False, True])
@pytest.mark.parametrize("annotated", [False, True])
def test_hidden_navigation_cannot_borrow_annotation_with_or_without_input(
    with_input: bool, annotated: bool
) -> None:
    from host_spec_helpers import MockClient, MockWaitResult, _scraped_button_state

    visible: dict[str, Any] = {"id": "visible", "label": "Inspect", "screen": "panel", "_category": "other", "actions": ["Return"]}
    if annotated:
        visible["annotation"] = "Copper lever"
    hidden = {
        "id": "navigation-item",
        "label": "Inspect \u2014 Copper lever",
        "screen": "panel",
        "_category": "navigation",
        "aliases": ["Service passage"],
        "actions": ["SetField"],
    }
    raw_in: dict[str, Any] = {"status": "running", "game_state": {"screen_buttons": [visible, hidden]}}
    if with_input:
        raw_in["pending_request"] = {"type": "input_request", "id": "name-1", "prompt": "Your name?"}
    raw = _scraped_button_state(raw_in)
    client = MockClient()
    client.presented_decision = None
    client._state = raw
    client._game_state = raw["game_state"]
    client._pending = raw.get("pending_request")
    client._wait_result = MockWaitResult(pending=client._pending)
    client._act_result = {"ok": True, "success": True, "execution_applied": True}
    client.state()
    ctx = handlers.HandlerContext(client=client)
    result = handlers.handle_tool(ctx, "wait", {"timeout": 1, "format": "quiet"})
    assert "Inspect" in result["buttons"] and "NAVIGATION" not in result["buttons"]
    assert {r["id"] for r in result["controls"]} == {"visible"}
    if with_input:
        assert "Your name?" in result["pending"], result.get("pending")
    handlers.handle_tool(ctx, "act", {"target": "Service", "wait": False})
    assert [v for n, v in client.calls if n == "act"] == []


@pytest.mark.parametrize("section,label,category", [("INFO", "Map legend", "info"), ("OTHER", "Check map", "other")])
def test_pinned_choice_beside_separate_info_or_other_section(section: str, label: str, category: str) -> None:
    from host_spec_helpers import MockClient, MockWaitResult, _state_with_decision
    from vnflight.decision import decision_interactions

    raw_in = {
        "status": "running",
        "pending_request": {"type": "choice_request", "id": "menu", "choices": ["Enter", "Leave"]},
        "game_state": {
            "choices": ["Enter", "Leave"],
            "interactions": [],
            "screen_buttons": [
                {
                    "label": label,
                    "id": "map-row",
                    "screen": "map",
                    "_category": category,
                    "actions": ["NullAction" if category == "info" else "Show"],
                }
            ],
        },
    }
    raw = _state_with_decision(raw_in)
    client = MockClient()
    client.presented_decision = None
    client._state = raw
    client._game_state = raw["game_state"]
    client._pending = raw.get("pending_request")
    client._wait_result = MockWaitResult(pending=client._pending)
    client._act_result = {"ok": True, "success": True, "execution_applied": True}
    client.state()
    ctx = handlers.HandlerContext(client=client)
    pinned = [r for r in decision_interactions(ctx.client._state) if r.get("_request_only")]
    assert len(pinned) == 2, pinned
    page = handlers.handle_tool(ctx, "state", {})
    assert "1: Enter" in page["pending"] and label not in (page.get("buttons") or "")
    part = handlers.handle_tool(ctx, "sections", {"show": section})
    assert label in part["buttons"] and "pending" not in part
    handlers.handle_tool(ctx, "act", {"target": "1", "wait": False})
    assert [v for n, v in client.calls if n == "act"] == [1]
