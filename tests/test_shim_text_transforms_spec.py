"""Canonical pure-shim specification for awaited screens, interaction serials, pause control-flow rules, text markup/transforms, title context, and visual page sampling."""
from __future__ import annotations

from types import SimpleNamespace as NS
import pytest
from shim_spec_helpers import (
    Container,
    Text,
    scrape,
    shim,
)
from shim_spec_helpers import load_shim_functions


# ---- Awaited screens, interaction serials, and pause control-flow rules ----

def _sor_pf(serial: int, texts: dict[str, list[str]], rows=(), settles=None, **kw):
    from shim_spec_helpers import prompt_frame

    return prompt_frame(serial, texts, rows=rows, settles=settles, **kw)


_SOR_PROMPT_SHAPES = {
    "ticking text (called prompt with a clock)": [
        _sor_pf(1, {"q": ["Which road?", "clock 1"]}, ["Which road?", "clock 1"]),
        _sor_pf(1, {"q": ["Which road?", "clock 2"]}),
        _sor_pf(1, {"q": ["Which road?", "clock 3"]}, act=True),
        _sor_pf(2, {}, awaited=[], settles=False),
    ],
    "back-to-back calls of one screen": [
        _sor_pf(1, {"q": ["Alpha?"]}, ["Alpha?"], showing={"q": "call1"}, act=True),
        _sor_pf(2, {"q": ["Beta?"]}, ["Beta?"], showing={"q": "call2"}, drawn=1, settles=True),
    ],
    "call loop with the same words": [
        _sor_pf(1, {"shop": ["Buy bread?"]}, ["Buy bread?"], showing={"shop": "call1"}, act=True),
        _sor_pf(2, {"shop": ["Buy bread?"]}, showing={"shop": "call2"}, drawn=1, settles=True),
    ],
    "options only, called twice": [
        _sor_pf(1, {"pick": []}, showing={"pick": "call1"}, act=True),
        _sor_pf(2, {"pick": []}, showing={"pick": "call2"}, drawn=1, settles=True),
    ],
    "page turn": [
        _sor_pf(1, {"letter": ["Page one."]}, ["Page one."], act=True),
        _sor_pf(1, {"letter": ["Page one."]}),
        _sor_pf(1, {"letter": ["Page two."]}, ["Page two."], drawn=1, settles=False),
    ],
    "page turn with a ticking clock": [
        _sor_pf(1, {"letter": ["Page one.", "clock 1"]}, ["Page one.", "clock 1"]),
        _sor_pf(1, {"letter": ["Page one.", "clock 2"]}, act=True),
        _sor_pf(1, {"letter": ["Page one.", "clock 3"]}, settles=False),
        _sor_pf(1, {"letter": ["Page two.", "clock 3"]}, ["Page two."], drawn=1, settles=False),
        _sor_pf(1, {"letter": ["Page two.", "clock 4"]}, drawn=1, settles=False),
    ],
    "show + ui.interact loop, modal, with text": [
        _sor_pf(1, {"dial": ["Dial reads 0."]}, ["Dial reads 0."], act=True),
        _sor_pf(2, {"dial": ["Dial reads 1."]}, ["Dial reads 1."], drawn=1, settles=True),
    ],
    "show + ui.interact loop, modal, no text": [
        _sor_pf(1, {"dial": []}, act=True),
        _sor_pf(2, {"dial": []}, drawn=1, settles=True),
    ],
    "show + ui.interact loop, non-modal, with text": [
        _sor_pf(1, {"board": ["Press the plate."]}, ["Press the plate."], act=True),
        _sor_pf(2, {"board": ["Press the plate."]}, drawn=1, settles=True),
    ],
    "show + ui.interact loop, non-modal, no text": [
        _sor_pf(1, {"board": []}, act=True),
        _sor_pf(2, {"board": []}, drawn=1, settles=True),
    ],
    "game-menu round trip": [
        _sor_pf(1, {"q": ["East or west?"]}, ["East or west?"], act=True),
        _sor_pf(2, {"prefs": ["Preferences"]}, ctx="menu", stack=["main", "menu"], menu=True, drawn=1, settles=True),
        _sor_pf(1, {"q": ["East or west?"]}, drawn=1, act=True),
        _sor_pf(3, {}, awaited=[], drawn=2, settles=False),
    ],
    "rollback or load into a prompt": [
        _sor_pf(1, {"q": ["East or west?"]}, ["East or west?"]),
        _sor_pf(5, {"q": ["East or west?"]}, ["East or west?"], reset=True, showing={"q": "call2"}),
    ],
    "timers: a held timer and the next call": [
        _sor_pf(1, {"q": ["Jump now!"]}, ["Jump now!"], showing={"q": "call1"}),
        _sor_pf(2, {"q": ["Too late. Again?"]}, ["Too late. Again?"], showing={"q": "call2"}),
        _sor_pf(2, {"q": ["Too late. Again? 3"]}, showing={"q": "call2"}),
    ],
    "Confirm over a called shop": [
        _sor_pf(1, {"shop": ["Buy the sword?"]}, ["Buy the sword?"], act=True),
        _sor_pf(1, {"confirm": ["Are you sure?"], "shop": ["Buy the sword?"]}, ["Are you sure?"], showing={"confirm": "confirm1"}, drawn=1, settles=False),
        _sor_pf(1, {"shop": ["Buy the sword?"]}, drawn=2),
        _sor_pf(1, {"confirm": ["Are you sure?"], "shop": ["Buy the sword?"]}, ["Are you sure?"], showing={"confirm": "confirm2"}, drawn=3, act=True),
        _sor_pf(2, {}, awaited=[], drawn=4, settles=False),
    ],
    "renpy.call_screen from Python twice, same question": [
        _sor_pf(1, {"ask": ["Owned question?"]}, ["Owned question?"], showing={"ask": "call1"}, act=True),
        _sor_pf(2, {"ask": ["Owned question?"]}, showing={"ask": "call2"}, drawn=1, settles=True),
    ],
    "nested call (invoke_in_new_context)": [
        _sor_pf(1, {"outer": ["Outer?"]}, ["Outer?"], act=True),
        _sor_pf(2, {"inner": ["Inner?"]}, ["Inner?"], ctx="nested", stack=["main", "nested"], drawn=1, settles=True),
        _sor_pf(2, {"inner": ["Inner?"]}, ctx="nested", stack=["main", "nested"], drawn=1, act=True),
        _sor_pf(3, {"outer": ["Outer?"]}, ["Outer?"], showing={"outer": "call2"}, drawn=2, settles=True),
    ],
}


@pytest.mark.parametrize("shape", sorted(_SOR_PROMPT_SHAPES))
def test_sor_prompt_story_rows_and_settle_follow_table_rule(shape: str) -> None:
    from shim_spec_helpers import run_prompt_shape

    frames = _SOR_PROMPT_SHAPES[shape]
    got = run_prompt_shape(frames)
    want = [(frame["rows"], frame["settles"] if frame["settles"] is not None else got[i][1]) for i, frame in enumerate(frames)]
    assert got == want


def test_sor_settle_rule_needs_new_serial_that_awaits_screens() -> None:
    from vnflight.action_surface import is_interaction_successor

    rows = [{"screen": "q", "source": "button"}]
    assert is_interaction_successor(1, {"interaction_serial": 2, "awaited_screens": ["q"], "interactions": rows})
    assert not is_interaction_successor(1, {"interaction_serial": 1, "awaited_screens": ["q"], "interactions": rows})
    assert not is_interaction_successor(1, {"interaction_serial": 2, "interactions": rows})
    assert not is_interaction_successor(None, {"interaction_serial": 2, "awaited_screens": ["q"], "interactions": rows})
    assert not is_interaction_successor(1, {"awaited_screens": ["q"], "interactions": rows})
    assert not is_interaction_successor(1, None)


@pytest.mark.parametrize("modal", [False, True])
def test_sor_shown_screen_awaited_by_plain_interaction_shows_question(modal: bool) -> None:
    from shim_spec_helpers import prompt_interact, prompt_pipeline, prompt_published, screen_text_rows

    s = prompt_pipeline(None)
    try:
        s.ns["renpy"].exports.current_interact_type = lambda: "misc"
        prompt_interact(s)
        first = s.scrape("owned_board", text="Owned board: press the plate.", modal=modal, button=True)
        assert [r["texts"] for r in screen_text_rows(first)] == [["Owned board: press the plate."]]
        gs = prompt_published(s)
        assert gs["awaited_screens"] == ["owned_board"] and type(gs["interaction_serial"]) is int
        assert "Owned board: press the plate." in first["state"]["screen_text"]
        prompt_interact(s)
        again = s.scrape("owned_board", text="Owned board: press the plate.", modal=modal, button=True)
        assert not screen_text_rows(again)
        assert prompt_published(s)["interaction_serial"] == gs["interaction_serial"] + 1
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("kind", ["say", "with"])
def test_sor_shown_screen_during_line_or_transition_stays_passive(kind: str) -> None:
    from shim_spec_helpers import prompt_interact, prompt_pipeline, prompt_published, screen_text_rows

    s = prompt_pipeline(None)
    try:
        s.ns["renpy"].exports.current_interact_type = lambda: "misc" if kind == "with" else "say"
        s.ns["renpy"].game.interface = type("Interface", (), {"trans_pause": kind == "with"})()
        prompt_interact(s)
        result = s.scrape("owned_hud", text="Owned HUD text.", button=True)
        assert not screen_text_rows(result)
        assert "awaited_screens" not in prompt_published(s)
    finally:
        s.p.bridge._durability.close()


def test_sor_new_interaction_on_unchanged_content_is_published() -> None:
    from shim_spec_helpers import prompt_interact, prompt_pipeline

    s = prompt_pipeline(None)
    try:
        s.ns["renpy"].exports.current_interact_type = lambda: "misc"
        prompt_interact(s)
        s.scrape("owned_dial", text="", modal=True, button=True)
        scrape_fn = s.ns["_vnf_scrape_visible_screens"]
        scrape_fn(force=False)
        scrape_fn(force=False)
        states = [e for e in s.wire if e["type"] == "game_state"]
        before = states[-1]["interaction_serial"]
        scrape_fn(force=False)
        assert len([e for e in s.wire if e["type"] == "game_state"]) == len(states)
        prompt_interact(s)
        scrape_fn(force=False)
        after = [e for e in s.wire if e["type"] == "game_state"]
        assert len(after) == len(states) + 1 and after[-1]["interaction_serial"] == before + 1
    finally:
        s.p.bridge._durability.close()


def test_sor_page_turn_scraped_after_tick_is_story() -> None:
    from shim_spec_helpers import prompt_pipeline, screen_text_rows

    s = prompt_pipeline("owned_letter")
    try:
        runtime = s.ns["_vnf_runtime"]
        restart = load_shim_functions("_vnf_note_interact_core", namespace=s.ns)["_vnf_note_interact_core"]
        runtime.drag_frame_serial, runtime.click_render_pending = 5, None
        s.ns["_vnf_native_pending"] = lambda *kinds: False
        restart()
        first = s.scrape("owned_letter", text="Owned page one. Clock 1", modal=True, button=True)
        assert [r["texts"] for r in screen_text_rows(first)] == [["Owned page one. Clock 1"]]
        load_shim_functions("_vnf_note_prompt_action", namespace=s.ns)["_vnf_note_prompt_action"]()
        tick = s.scrape("owned_letter", text="Owned page one. Clock 2", modal=True, button=True)
        assert not screen_text_rows(tick)
        runtime.drag_frame_serial = 6
        tick = s.scrape("owned_letter", text="Owned page one. Clock 3", modal=True, button=True)
        assert not screen_text_rows(tick)
        restart()
        runtime.drag_frame_serial = 7
        page = s.scrape("owned_letter", text="Owned page two. Clock 3", modal=True, button=True)
        assert [r["texts"] for r in screen_text_rows(page)] == [["Owned page two. Clock 3"]]
        later = s.scrape("owned_letter", text="Owned page two. Clock 4", modal=True, button=True)
        assert not screen_text_rows(later)
    finally:
        s.p.bridge._durability.close()


def test_sor_game_menu_round_trip_keeps_question_without_republication() -> None:
    from shim_spec_helpers import prompt_pipeline, screen_text_rows

    s = prompt_pipeline(None)
    try:
        main = s.p.contexts[-1]
        s.ns["_vnf_called_screen_owner"] = lambda **kw: "owned_q" if s.p.contexts[-1] is main else "owned_prefs"
        first = s.scrape("owned_q", text="Owned q one: east or west?", button=True)
        assert [r["texts"] for r in screen_text_rows(first)] == [["Owned q one: east or west?"]]
        s.p.contexts.append(type(main)(current=("owned.rpy", 99)))
        s.scrape("owned_prefs", text="Owned preferences.", button=True)
        s.p.contexts.pop()
        back = s.scrape("owned_q", text="Owned q one: east or west?", button=True)
        assert not screen_text_rows(back)
        story = [r.get("text") for r in back["wait"].get("story") or ()]
        assert "Owned q one: east or west?" not in story
    finally:
        s.p.bridge._durability.close()


def test_sor_interaction_serial_belongs_to_its_context() -> None:
    ns = load_shim_functions("_vnf_note_interaction_start", "_vnf_current_interaction")
    contexts = [object()]
    ns["renpy"].game.context = lambda: contexts[-1]
    ns["renpy"].game.contexts = contexts
    ns["_vnf_note_interaction_start"]()
    outer = ns["_vnf_current_interaction"]()
    contexts.append(object())
    ns["_vnf_note_interaction_start"]()
    ns["_vnf_note_interaction_start"]()
    assert ns["_vnf_current_interaction"]() == outer + 2
    contexts.pop()
    assert ns["_vnf_current_interaction"]() == outer
    ns["_vnf_note_interaction_start"]()
    assert len(ns["_vnf_runtime"].context_interactions) == 1


def test_sor_start_interact_hook_is_registered_retired_and_owned() -> None:
    import ast as py_ast
    from shim_loader import SHIM, function_node, parse_shim_python

    source = SHIM.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert '_vnf_register_engine_callback("start_interact_callbacks",\n                                  _vnf_observer_hook(_vnf_note_interaction_start))' in source
    assert '_vnf_register_engine_callback("interact_callbacks",\n                                  _vnf_observer_hook(_vnf_note_interact_core), first=True)' in source
    retire = function_node(parse_shim_python(), "_vnf_retire_previous_runtime")
    assert "start_interact_callbacks" in [n.value for n in py_ast.walk(retire) if isinstance(n, py_ast.Constant)]
    rows = load_shim_functions("_vnf_state_lifetimes")["_vnf_state_lifetimes"]()["runtime"]
    for name in ("interaction_serial", "context_interactions", "published_interaction", "interact_core"):
        assert name in rows
    module = parse_shim_python()
    for name in (
        "_vnf_note_interaction_start",
        "_vnf_current_interaction",
        "_vnf_prompt_context",
        "_vnf_prompt_drawn_action",
        "_vnf_prompt_body_due_tags",
        "_vnf_forget_prompt_showings",
        "_vnf_note_interact_core",
        "_vnf_screen_awaits_return",
        "_vnf_prompt_screen_tags",
    ):
        assert not [n for n in py_ast.walk(function_node(module, name)) if isinstance(n, py_ast.JoinedStr)]


def test_sor_interaction_serial_and_awaited_screens_game_state_fields_validated() -> None:
    from vnflight.shim_schema import shim_payload_error

    base = dict(type="game_state", interactions=[])
    assert shim_payload_error(dict(base, interaction_serial=3, awaited_screens=["q"])) is None
    assert shim_payload_error(dict(base, interaction_serial="3"))
    assert shim_payload_error(dict(base, awaited_screens="q"))


@pytest.mark.parametrize("before", ["say", "choice"])
def test_sor_hud_sitting_through_story_is_not_awaited_by_pause(before: str) -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start
    from vnflight.action_surface import is_interaction_successor

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, hud=PAUSE_HUD)
        initial = None
        if before == "say":
            pause_prompt_start(s, "say")
            pause_prompt_scrape(s)
        else:
            pause_prompt_show(s, hud=PAUSE_HUD, q=("Owned which way?", True))
            pause_prompt_start(s, "screen", called="q")
            rows, gs = pause_prompt_scrape(s)
            assert rows == [["Owned which way?"]] and gs["awaited_screens"] == ["q"]
            initial = gs["interaction_serial"]
            pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        if before == "choice":
            assert not is_interaction_successor(initial, gs)
    finally:
        s.p.bridge._durability.close()


def test_sor_shown_screen_answered_in_pause_loop_stays_awaited() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start
    from vnflight.action_surface import is_interaction_successor

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, note=("Owned a note.", True))
        pause_prompt_start(s, "screen", called="note")
        pause_prompt_scrape(s)
        pause_prompt_show(s, door=("Owned knock on the door?", True))
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned knock on the door?"]] and gs["awaited_screens"] == ["door"]
        serial = gs["interaction_serial"]
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and gs["awaited_screens"] == ["door"]
        assert is_interaction_successor(serial, gs)
    finally:
        s.p.bridge._durability.close()


def test_sor_show_with_dissolve_then_pause_loop_emits_question_once() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        pause_prompt_show(s, door=("Owned knock on the door?", True))
        pause_prompt_start(s, "pause", with_transition=True)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned knock on the door?"]] and gs["awaited_screens"] == ["door"]
        pause_prompt_start(s, "pause")
        assert pause_prompt_scrape(s)[0] == []
    finally:
        s.p.bridge._durability.close()


def test_sor_show_then_say_then_ui_interact_emits_question_once() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, gate=("Owned open the gate?", True))
        pause_prompt_start(s, "say")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        pause_prompt_start(s, "misc")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned open the gate?"]] and gs["awaited_screens"] == ["gate"]
        pause_prompt_start(s, "misc")
        assert pause_prompt_scrape(s)[0] == []
    finally:
        s.p.bridge._durability.close()


def test_sor_call_loop_with_same_words_adds_no_second_row() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        binding = [object()]
        s.ns["_vnf_called_screen_owner"] = lambda binding_=False, **kw: binding[0] if kw.get("binding") else s.called[0]
        pause_prompt_show(s, shop=("Owned buy bread?", True))
        pause_prompt_start(s, "screen", called="shop")
        assert pause_prompt_scrape(s)[0] == [["Owned buy bread?"]]
        binding[0] = object()
        pause_prompt_start(s, "screen", called="shop")
        assert pause_prompt_scrape(s)[0] == []
    finally:
        s.p.bridge._durability.close()


def test_sor_scrape_between_interactions_awaits_no_shown_screen() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, door=("Owned knock on the door?", True))
        pause_prompt_start(s, "pause")
        s.p.contexts[-1].interacting = False
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        s.p.contexts[-1].interacting = True
        _rows2, gs2 = pause_prompt_scrape(s)
        assert gs2["awaited_screens"] == ["door"]
    finally:
        s.p.bridge._durability.close()


def test_sor_same_showing_awaited_again_adds_no_second_row() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline()
    try:
        pause_prompt_show(s, map=("Owned press escape to leave.", True))
        pause_prompt_start(s, "misc")
        assert pause_prompt_scrape(s)[0] == [["Owned press escape to leave."]]
        s.p.contexts[-1].interacting = False
        assert pause_prompt_scrape(s)[0] == []
        pause_prompt_start(s, "misc")
        assert pause_prompt_scrape(s)[0] == []
    finally:
        s.p.bridge._durability.close()


def _sor_pause_restore(s, load: bool) -> None:
    import copy

    old = s.p.contexts[-1]
    info = copy.deepcopy(old.info) if load else old.info
    s.p.contexts[:] = [NS(current=old.current, interacting=False, info=info)]
    s.ns["_vnf_runtime"].prompt_told = None
    s.ns["_vnf_prompt_bodies_shown"][:] = []


@pytest.mark.parametrize("load", [False, True])
def test_sor_hud_stays_unawaited_after_rollback_or_load_onto_pause(load: bool) -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        _sor_pause_restore(s, load)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("load", [False, True])
def test_sor_screen_shown_for_pause_stays_awaited_after_rollback_or_load(load: bool) -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        pause_prompt_show(s, hud=PAUSE_HUD, door=("Owned knock on the door?", True))
        pause_prompt_start(s, "pause")
        assert pause_prompt_scrape(s)[1]["awaited_screens"] == ["door"]
        _sor_pause_restore(s, load)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned knock on the door?"]] and gs["awaited_screens"] == ["door"]
    finally:
        s.p.bridge._durability.close()


def test_sor_hud_reshown_before_pause_is_not_awaited() -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start
    from vnflight.action_surface import is_interaction_successor

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        pause_prompt_show(s, hud=PAUSE_HUD, q=("Owned which way?", True))
        pause_prompt_start(s, "screen", called="q")
        initial = pause_prompt_scrape(s)[1]["interaction_serial"]
        pause_prompt_show(s, hud=PAUSE_HUD)
        del s.p.screens["hud"]
        pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        assert not is_interaction_successor(initial, gs)
    finally:
        s.p.bridge._durability.close()


def test_sor_another_screen_under_same_tag_before_pause_is_awaited() -> None:
    from shim_spec_helpers import PAUSE_HUD, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        pause_prompt_show(s, hud=PAUSE_HUD)
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        del s.p.screens["hud"]
        pause_prompt_show(s, hud=("Owned map: where to?", True))
        s.p.screens["hud"].screen_name = ("owned_map",)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned map: where to?"]] and gs["awaited_screens"] == ["hud"]
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("action_kind", ["jump", "call", "curry_jumps", "list_jump"])
@pytest.mark.parametrize("kind", ["pause", "misc"])
def test_sor_navigation_screen_whose_buttons_jump_is_awaited(kind: str, action_kind: str) -> None:
    from shim_spec_helpers import (
        Button,
        Container,
        PauseCall,
        PauseCurry,
        PauseJump,
        Text,
        pause_owned_jumps,
        pause_prompt_pipeline,
        pause_prompt_scrape,
        pause_prompt_start,
    )
    from vnflight.action_surface import is_interaction_successor

    action = {
        "jump": PauseJump("north"),
        "call": PauseCall("north"),
        "curry_jumps": PauseCurry(pause_owned_jumps, "north"),
        "list_jump": [PauseJump("north")],
    }[action_kind]
    s = pause_prompt_pipeline(with_jumps=True)
    try:
        s.ns["_vnf_runtime"].pause_scopes = [
            dict(context=s.p.contexts[-1], source="bare", hard=True, dismiss_pause=True, resolved_delay=None)
        ]
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["rooms"] = Container(Text("Owned you are in the yard. Where next?"), Button("Owned go north", action))
        pause_prompt_start(s, kind)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned you are in the yard. Where next?"]] and gs["awaited_screens"] == ["rooms"]
        serial = gs["interaction_serial"]
        assert not any(r.get("type") == "choice" for r in gs["interactions"])
        s.p.screens["rooms"] = Container(Text("Owned you are in the north hall. Where next?"), Button("Owned go north", action))
        pause_prompt_start(s, kind)
        rows2, gs2 = pause_prompt_scrape(s)
        assert rows2 == [["Owned you are in the north hall. Where next?"]] and gs2["awaited_screens"] == ["rooms"]
        assert is_interaction_successor(serial, gs2)
    finally:
        s.p.bridge._durability.close()


def test_sor_hud_whose_button_jumps_is_not_awaited_by_pause_after_line() -> None:
    from shim_spec_helpers import Button, Container, PauseJump, Text, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_start

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        s.p.screens["hud"] = Container(Text("Owned gold 3"), Button("Owned map", PauseJump("map")))
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        pause_prompt_start(s, "pause")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
    finally:
        s.p.bridge._durability.close()


def test_sor_jump_is_transferring_not_return_value() -> None:
    from shim_spec_helpers import PauseCall, PauseCurry, PauseJump, pause_owned_jumps, pause_prompt_pipeline

    s = pause_prompt_pipeline(with_jumps=True)
    try:
        facts = s.ns["_vnf_choice_action_facts"]
        assert [f["kind"] for f in facts([PauseJump("a"), PauseCall("b"), PauseCurry(pause_owned_jumps, "c")])] == ["transferring"] * 3
        assert all(f["value"] is None for f in facts([PauseJump("a"), PauseCurry(pause_owned_jumps, "c")]))
    finally:
        s.p.bridge._durability.close()


def _sor_enter_pause(s, *, timed: bool = False, hard: bool = False) -> None:
    from shim_spec_helpers import pause_prompt_start

    s.ns["_vnf_runtime"].pause_scopes[:] = [
        dict(
            context=s.p.contexts[-1],
            source="script" if timed else "bare",
            hard=hard,
            dismiss_pause=True,
            resolved_delay=2.0 if timed else None,
        )
    ]
    pause_prompt_start(s, "pause")


def _sor_other_callback(*_args) -> None:
    return None


@pytest.mark.parametrize(
    "action_spec,kind,timer",
    [
        ("jump", "transferring", "jump"),
        ("call", "transferring", "call"),
        ("curry_jumps", "transferring", "jump"),
        ("fn_jumps", "transferring", "jump"),
        ("fn_call", "transferring", "call"),
        ("fn_other", "callback", "game_defined"),
        ("curry_other", "callback", "game_defined"),
    ],
)
def test_sor_control_flow_is_unified_for_choice_facts_and_timers(action_spec: str, kind: str, timer: str) -> None:
    from shim_spec_helpers import (
        PauseCall,
        PauseCurry,
        PauseFunction,
        PauseJump,
        pause_owned_call,
        pause_owned_jumps,
        pause_prompt_pipeline,
    )

    action = {
        "jump": PauseJump("a"),
        "call": PauseCall("a"),
        "curry_jumps": PauseCurry(pause_owned_jumps, "a"),
        "fn_jumps": PauseFunction(pause_owned_jumps, "a"),
        "fn_call": PauseFunction(pause_owned_call, "a"),
        "fn_other": PauseFunction(_sor_other_callback, "a"),
        "curry_other": PauseCurry(_sor_other_callback, "a"),
    }[action_spec]
    s = pause_prompt_pipeline(with_functions=True)
    try:
        s.ns["_vnf_timer_descriptions"] = {}
        facts = s.ns["_vnf_choice_action_facts"](action)
        assert [f["kind"] for f in facts] == [kind] and facts[0]["value"] is None
        assert s.ns["_vnf_timer_part_outcome"](action)["kind"] == timer
        assert s.ns["_vnf_action_ends_interaction"](action) is (kind == "transferring")
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("target_kind", ["jumps", "call"])
def test_sor_function_jump_room_screen_is_awaited_by_hard_pause_loop(target_kind: str) -> None:
    from shim_spec_helpers import (
        Button,
        Container,
        PauseFunction,
        Text,
        pause_owned_call,
        pause_owned_jumps,
        pause_prompt_pipeline,
        pause_prompt_scrape,
        pause_prompt_start,
    )

    action = PauseFunction(pause_owned_jumps if target_kind == "jumps" else pause_owned_call, "north")
    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["rooms"] = Container(Text("Owned you are in the yard. Where next?"), Button("Owned go north", action))
        _sor_enter_pause(s, hard=True)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned you are in the yard. Where next?"]] and gs["awaited_screens"] == ["rooms"]
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize(
    "pause_kind,action_key,awaited",
    [
        ("timed", "return", False),
        ("timed", "jump", False),
        ("timed", "call", False),
        ("timed_hard", "return", False),
        ("timed_hard", "jump", False),
        ("click", "return", True),
        ("click", "jump", False),
        ("click", "call", False),
        ("click", "fn_jumps", False),
        ("hard", "return", True),
        ("hard", "jump", True),
        ("hard", "call", True),
        ("hard", "curry_jumps", True),
        ("hard", "fn_jumps", True),
    ],
)
def test_sor_pause_awaited_kinds_by_pause_termination_mode(pause_kind: str, action_key: str, awaited: bool) -> None:
    from shim_spec_helpers import (
        Button,
        Container,
        PauseCall,
        PauseCurry,
        PauseFunction,
        PauseJump,
        Return,
        Text,
        pause_owned_jumps,
        pause_prompt_pipeline,
        pause_prompt_scrape,
        pause_prompt_start,
    )

    action = {
        "return": Return("x"),
        "jump": PauseJump("map"),
        "call": PauseCall("bag"),
        "curry_jumps": PauseCurry(pause_owned_jumps, "map"),
        "fn_jumps": PauseFunction(pause_owned_jumps, "map"),
    }[action_key]
    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["shown"] = Container(Text("Owned shown text"), Button("Owned control", action))
        _sor_enter_pause(s, timed=pause_kind.startswith("timed"), hard=pause_kind.endswith("hard"))
        rows, gs = pause_prompt_scrape(s)
        assert (gs.get("awaited_screens") == ["shown"]) is awaited, gs.get("awaited_screens")
        assert rows == ([["Owned shown text"]] if awaited else [])
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("action_key", ["jump", "call", "return"])
def test_sor_ui_interact_awaits_any_ending_control(action_key: str) -> None:
    from shim_spec_helpers import Button, Container, PauseCall, PauseJump, Return, Text, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_start

    action = {"jump": PauseJump("map"), "call": PauseCall("bag"), "return": Return("x")}[action_key]
    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["shown"] = Container(Text("Owned shown text"), Button("Owned control", action))
        pause_prompt_start(s, "misc")
        assert pause_prompt_scrape(s)[1]["awaited_screens"] == ["shown"]
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("pause_kind", ["timed", "click"])
def test_sor_choice_never_settles_on_call_hud_shown_before_pause(pause_kind: str) -> None:
    from shim_spec_helpers import Button, Container, PauseCall, Text, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_show(s, q=("Owned which way?", True))
        pause_prompt_start(s, "screen", called="q")
        pause_prompt_scrape(s)
        del s.p.screens["q"]
        s.p.screens["hud"] = Container(Text("Owned hud gold 3"), Button("Owned hud bag", PauseCall("bag")))
        _sor_enter_pause(s, timed=pause_kind == "timed")
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
        del s.p.screens["hud"]
        s.p.screens["hud"] = Container(Text("Owned hud gold 3"), Button("Owned hud bag", PauseCall("bag")))
        _sor_enter_pause(s)
        rows2, gs2 = pause_prompt_scrape(s)
        assert rows2 == [] and "awaited_screens" not in gs2
    finally:
        s.p.bridge._durability.close()


def _sor_enter_new_context(s) -> None:
    parent = s.p.contexts[-1]
    info = NS(**vars(parent.info))
    s.p.contexts.append(NS(current=parent.current, interacting=False, info=info))


def test_sor_new_context_does_not_read_parents_screen_record() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_show(s, cmap=("Owned ctx map: leave?", True))
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        del s.p.screens["cmap"]
        _sor_enter_new_context(s)
        pause_prompt_show(s, cmap=("Owned ctx map: leave?", True))
        _sor_enter_pause(s, hard=True)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned ctx map: leave?"]] and gs["awaited_screens"] == ["cmap"]
    finally:
        s.p.bridge._durability.close()


def test_sor_new_context_keeps_its_own_screen_record() -> None:
    from shim_spec_helpers import pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_show, pause_prompt_start

    s = pause_prompt_pipeline(with_functions=True)
    try:
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        _sor_enter_new_context(s)
        pause_prompt_show(s, hud=("Owned child hud", True))
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        _sor_enter_pause(s)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [] and "awaited_screens" not in gs
    finally:
        s.p.bridge._durability.close()


@pytest.mark.parametrize("timed,words", [(True, "wait for it to finish"), (False, "screen controls")])
def test_sor_hard_pause_refusal_names_what_ends_it(timed: bool, words: str) -> None:
    ns = load_shim_functions(
        "_vnf_flow_command_refusal",
        namespace={"renpy": NS(store=NS(_dismiss_pause=True)), "_vnf_runtime": NS()},
    )
    ns["_vnf_runtime"].pause_scopes = [
        dict(
            context=ns["renpy"].game.context(),
            source="script" if timed else "bare",
            hard=True,
            dismiss_pause=True,
            resolved_delay=2.0 if timed else None,
        )
    ]
    result = ns["_vnf_flow_command_refusal"]("advance", {})
    assert result["reason"] == "hard_pause" and words in result["error"]


def test_sor_sdk_choice_jump_room_is_awaited_by_hard_pause() -> None:
    from sdk_action_bindings import install
    from shim_spec_helpers import Button, Container, Text, pause_prompt_pipeline, pause_prompt_scrape, pause_prompt_start

    s = pause_prompt_pipeline(with_functions=True)
    try:
        sdk = install(s.ns, "8.5.2")
        action = sdk.ChoiceJump("Go north", "north", "owned")
        sdk.renpy.exports = NS(in_fixed_rollback=lambda: False, roll_forward_info=lambda: None)
        pause_prompt_start(s, "say")
        pause_prompt_scrape(s)
        s.p.screens["rooms"] = Container(Text("Owned you are in the yard. Where next?"), Button("Owned go north", action))
        _sor_enter_pause(s, hard=True)
        rows, gs = pause_prompt_scrape(s)
        assert rows == [["Owned you are in the yard. Where next?"]]
        assert gs["awaited_screens"] == ["rooms"]
    finally:
        s.p.bridge._durability.close()


# ---- Text markup, manual fast continuation, game-menu counters, and utter_restart ----

@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
@pytest.mark.parametrize(
    "source,expected",
    [
        ("I {s}love{/s} like you.", "I ~~love~~ like you."),
        ("Shown{alpha=0} hidden{/alpha} tail", "Shown tail"),
        ("A{alpha=0.5}half{alpha=*0}gone{/alpha}{/alpha}B", "AhalfB"),
        ("A{alpha=-1.0}gone{s}x{/s}{/alpha}{alpha=+0}kept{/alpha}", "Akept"),
        ("Literal {{s} and {{alpha=0} stay", "Literal {s} and {alpha=0} stay"),
    ],
)
def test_sor_strike_and_zero_alpha_render_as_drawn(version: str, source: str, expected: str) -> None:
    from shim_spec_helpers import plain_text_shim

    assert plain_text_shim(version)["_vnf_plain_text"](source, allow=set()) == expected


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_sor_inline_dialogue_image_is_named_not_a_gap(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    plain = plain_text_shim(version)["_vnf_plain_text"]
    assert plain("Got {image=gui/coin.png} 5 coins.", allow=set(), dialogue=True) == "Got <coin> 5 coins."
    assert plain("Got {{image=coin} 5", allow=set(), dialogue=True) == "Got {image=coin} 5"
    assert plain("{image=coin} Pay", allow=set()) == "<coin> Pay"


def _sor_say_sequence(lines, version: str = "8.5.2", kind: str = "adv"):
    from engine_visible_text import engine
    from shim_spec_helpers import _FakeCharacter, _FakeSayNode, _character_callback_env

    mode = "nvl" if kind == "nvl" else None
    characters = {"e": _FakeCharacter("Eileen", mode), "l": _FakeCharacter("Lucy", mode)}
    callback, pushed, state = _character_callback_env(
        _FakeSayNode(), None, None, characters=characters, return_state=True
    )
    ns = callback.__globals__
    native = engine(version)
    ns["renpy"].text, ns["renpy"].character = native.text, native.character
    ns["_vnf_runtime"].timeline_serial = 1
    ns["_vnf_runtime"].menu_serial = 0
    ns["_vnf_runtime"].last_story = None
    for who, what in lines:
        state.last_say_who, state.last_say_what = who, what
        ns["renpy"].store._last_say_who, ns["renpy"].store._last_say_what = who, what
        if what == "nvl clear":
            continue
        if what == "choose":
            ns["_vnf_runtime"].menu_serial += 1
            continue
        if what == "show sprite":
            observed = load_shim_functions("_vnf_observe_visual", namespace=ns)
            observed["_vnf_observe_visual"]("show", ("sprite",), {})
            continue
        callback("begin", True, what=what, type="nvl" if kind == "nvl" else "say")
    return pushed


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_sor_manual_fast_continuation_publishes_only_appended_text(version: str) -> None:
    pushed = _sor_say_sequence([("e", "Hello.{nw}"), ("e", "Hello.{fast} And goodbye.")], version)
    assert [row["text"] for row in pushed] == ["Hello.", "Hello. And goodbye."]
    assert pushed[1]["extends"] == pushed[0]["story_id"]
    assert pushed[1]["append_text"] == " And goodbye."


@pytest.mark.parametrize(
    "lines",
    [
        [("e", "Hello."), ("e", "Hello. And goodbye.")],
        [("e", "Hello.{nw}"), ("l", "Hello.{fast} And goodbye.")],
        [("e", "Hello.{nw}"), ("e", "Bye.{fast} And goodbye.")],
        [("e", "Hello.{nw}"), ("e", "Hello.{{fast} literal")],
    ],
)
def test_sor_fast_without_proof_stays_separate_line(lines) -> None:
    pushed = _sor_say_sequence(lines)
    assert len(pushed) == 2 and "extends" not in pushed[1] and "append_text" not in pushed[1]


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("page_break", [False, True])
def test_sor_nvl_fast_continuation_keeps_both_page_entries(version: str, page_break: bool) -> None:
    lines = [("e", "Hello.{nw}")] + [(None, "nvl clear")] * page_break + [("e", "Hello.{fast} And goodbye.")]
    pushed = _sor_say_sequence(lines, version, kind="nvl")
    assert [row["text"] for row in pushed] == ["Hello.", "Hello. And goodbye."]
    assert "extends" not in pushed[1] and "append_text" not in pushed[1]


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("line", ["{fast}Nobody came.", "Nobody came.{fast}", "N{fast}obody came.", "{alpha=0}No{/alpha}{fast}Nobody came."])
def test_fast_tag_before_the_end_of_an_earlier_line_does_not_join_it(version, line):
    from vnflight.format import build_wait_data, format_wait_text

    events = _sor_say_sequence([("e", "No"), ("e", line)], version)
    rows = [dict(event, _seq=i) for i, event in enumerate(events, 1)]
    assert "extends" not in rows[1] and "append_text" not in rows[1]
    assert format_wait_text(build_wait_data(rows))["text"] == "[Eileen] No\n[Eileen] Nobody came."
    assert format_wait_text(build_wait_data(rows[1:]))["text"] == "[Eileen] Nobody came."


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_last_fast_tag_can_cover_the_formatted_base(version):
    rows = _sor_say_sequence([("e", "Hello."), ("e", "He{fast}{i}llo.{/i}{fast} Again.")], version)
    assert rows[1]["extends"] == rows[0]["story_id"]
    assert rows[1]["append_text"] == " Again."


def test_identical_fast_says_repeat_unless_redrawing_a_sprite() -> None:
    repeated = _sor_say_sequence([("e", "Well?"), ("e", "Well?{fast}")])
    assert [row["text"] for row in repeated] == ["Well?", "Well?"]
    assert "extends" not in repeated[1]
    redraw = _sor_say_sequence([("e", "Well?{nw}"), (None, "show sprite"), ("e", "Well?{fast}")])
    assert [row["type"] for row in redraw] == ["dialogue", "show"]


def test_sor_manual_fast_continuation_renders_once() -> None:
    from vnflight.format import build_wait_data

    pushed = _sor_say_sequence([("e", "Hello.{nw}"), ("e", "Hello.{fast} And goodbye.")])
    rows = [dict(row, _seq=seq) for seq, row in enumerate(pushed, 1)]
    assert [row["text"] for row in build_wait_data(rows)["story"]] == ["Hello. And goodbye."]


@pytest.mark.parametrize("menu_context", [False, True])
def test_sor_game_menu_prompts_and_lines_are_not_ending_evidence(menu_context: bool) -> None:
    runtime = NS(_vnf_gameplay_seen=False, _vnf_story_observed=0, _vnf_last_context="in_game")
    ns = load_shim_functions(
        "_vnf_note_gameplay_event",
        "_vnf_note_story_choice",
        "_vnf_in_game_menu_context",
        "_vnf_in_replay",
        namespace={
            "_vnf_runtime": runtime,
            "renpy": NS(store=NS(main_menu=False, _in_replay=None), context=lambda: NS(_menu=menu_context)),
        },
    )
    ns["_vnf_in_engine_startup"] = lambda: False
    ns["_vnf_note_gameplay_event"](dict(type="choice_request", id="r"))
    ns["_vnf_note_gameplay_event"](dict(type="narration", text="Return to the title?"))
    ns["_vnf_note_story_choice"]()
    assert (runtime._vnf_gameplay_seen, runtime._vnf_story_observed) == ((False, 0) if menu_context else (True, 2))


def _sor_utter_restart(session: dict[str, Any], seen: bool = True, story: int = 2, agent: bool = False):
    pushed = []
    runtime = NS(
        _vnf_gameplay_seen=seen,
        _vnf_story_observed=story,
        _vnf_agent_title_return=agent,
        adapter_ending_events=False,
    )
    ns = load_shim_functions(
        "_vnf_note_utter_restart_return",
        "_vnf_publish_utter_restart_return",
        "_vnf_classify_title_return",
        namespace={
            "_vnf_runtime": runtime,
            "renpy": NS(session=session),
            "_vnf_client": NS(push_event=pushed.append),
            "_vnf_log": lambda *_a: None,
        },
    )
    ns["_vnf_note_utter_restart_return"]()
    runtime._vnf_gameplay_seen, runtime._vnf_story_observed = False, 0
    runtime._vnf_agent_title_return = False
    ns["_vnf_publish_utter_restart_return"]()
    return [row["type"] for row in pushed], pushed, runtime


def test_sor_utter_restart_after_story_is_inferred_ending_after_reset() -> None:
    types_out, pushed, runtime = _sor_utter_restart({})
    assert types_out == ["ending", "left_to_title"] and pushed[0]["basis"] == "inferred"
    assert runtime._vnf_gameplay_seen is False and runtime._vnf_story_observed == 0
    assert runtime.utter_restart_return is None


def test_sor_utter_restart_without_story_or_by_agent_only_leaves_to_title() -> None:
    assert _sor_utter_restart({}, story=0)[0] == ["left_to_title"]
    types_out, pushed, _ = _sor_utter_restart({}, agent=True)
    assert types_out == ["left_to_title"] and pushed[0]["caused_by"] == "agent"


@pytest.mark.parametrize(
    "session",
    [{"_reload": True}, {"_reload_slot": "_reload-1"}, {"_reload_screen": "preferences"}, {"_main_menu_screen": "load"}],
)
def test_sor_development_reload_is_not_return_to_title(session: dict[str, Any]) -> None:
    assert _sor_utter_restart(session)[0] == []


def test_sor_first_init_or_title_restart_publishes_nothing() -> None:
    assert _sor_utter_restart({}, seen=False)[0] == []

# ---- Title context nested dialogue, title-showing predicate, and main-menu context stamps ----

def _sor_make_title_context_shim(screens: dict[str, Any], main_menu: bool, menu_ctx: bool, events: list[Any]):
    import time as time_mod
    import traceback

    clock = [100.0]
    renpy = NS(
        store=NS(main_menu=main_menu, gui=None),
        exports=NS(get_screen=lambda name, layer=None: screens.get(name), current_interact_type=lambda: "say"),
        context=lambda: NS(_menu=menu_ctx),
        loadsave=NS(list_slots=lambda: []),
    )
    runtime = NS(
        _vnf_last_context="main_menu",
        _vnf_last_context_time=0.0,
        _vnf_last_save_permission=None,
        _vnf_gameplay_seen=False,
        _vnf_story_observed=0,
        _vnf_agent_title_return=False,
        adapter_ending_events=False,
        _vnf_auto_advance_active=False,
    )
    ns = load_shim_functions(
        "_vnf_detect_context",
        "_vnf_is_generic_game_menu_showing",
        namespace=dict(
            renpy=renpy,
            _vnf_runtime=runtime,
            vnf_player=NS(enabled=True, debug=True, auto_advance_on_start=True),
            _vnf_clock=lambda: clock[0],
            _vnf_in_replay=lambda: False,
            _vnf_in_engine_startup=lambda: False,
            _vnf_rewind_refusal_reason=lambda: ("x", "y"),
            _vnf_capture_inventory_stats=lambda: (None, None),
            _vnf_save_permission_prompt=lambda: None,
            _vnf_get_showing_screens=lambda: list(screens.items()),
            _vnf_client=NS(push_event=events.append),
            _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_time_module=time_mod,
            _vnf_log=lambda *_a: None,
            _vnf_enable_auto_advance=lambda: events.append("auto_advance_enabled"),
            _VNF_CONTROL_EXCEPTIONS=(),
            _vnf_tb_module=traceback,
        ),
    )
    return ns, renpy, runtime, clock


@pytest.mark.parametrize("engine", ["6.99", "7.5", "8.5"])
def test_sor_title_context_dialogue_allows_advance_and_auto_advance(engine: str) -> None:
    from shim_spec_helpers import GUARD_MATRIX_SAY, run_interaction_guard_scenario

    cases = {
        "plain_dialogue (control)": dict(screens=[GUARD_MATRIX_SAY], itype="say"),
        "before_main_menu say": dict(screens=[GUARD_MATRIX_SAY], itype="say", main_menu=True, menu_ctx=True),
        "title call_in_new_context say": dict(screens=[GUARD_MATRIX_SAY], itype="say", main_menu=True, menu_ctx=True),
    }
    for name, sc in cases.items():
        result = run_interaction_guard_scenario(name, sc, engine)
        assert result["advance"] is None and result["auto"].startswith("fired"), (name, result)


@pytest.mark.parametrize(
    "main_menu,screens,expected",
    [
        (True, {}, False),
        (True, {"main_menu": object()}, True),
        (True, {"menu": object()}, True),
        (False, {"main_menu": object()}, False),
    ],
)
def test_sor_title_showing_predicate_and_owner_main_menu(
    main_menu: bool, screens: dict[str, Any], expected: bool
) -> None:
    renpy = NS(store=NS(main_menu=main_menu), exports=NS(get_screen=lambda name, layer=None: screens.get(name)))
    ns = load_shim_functions("_vnf_title_showing", namespace=dict(renpy=renpy))
    assert ns["_vnf_title_showing"]() is expected
    renpy_empty = NS(store=NS(main_menu=True), exports=NS(get_screen=lambda _name, layer=None: None))
    ns_owner = load_shim_functions("_vnf_interaction_owner", namespace=dict(renpy=renpy_empty))
    ns_owner["renpy"] = renpy_empty
    assert ns_owner["_vnf_title_showing"]() is False


def test_sor_shim_classifies_leaving_gameplay_for_main_menu_context_once_and_clears_stale_attribution() -> None:
    events: list[Any] = []
    ns, _renpy, runtime, clock = _sor_make_title_context_shim({}, True, True, events)
    runtime._vnf_last_context = "in_game"
    runtime._vnf_gameplay_seen = True
    runtime._vnf_story_observed = 2
    ns["_vnf_detect_context"]()
    assert [e.get("type") for e in events if isinstance(e, dict) and e.get("type") in ("ending", "left_to_title")] == [
        "ending",
        "left_to_title",
    ]
    del events[:]
    ns["renpy"].exports.get_screen = lambda name, layer=None: NS(screen_name=("main_menu",)) if name == "main_menu" else None
    clock[0] += 1
    runtime._vnf_last_context_time = None
    ns["_vnf_detect_context"]()
    assert not [e for e in events if isinstance(e, dict) and e.get("type") in ("ending", "left_to_title")]

    events2: list[Any] = []
    ns2, _renpy2, rt2, _clock2 = _sor_make_title_context_shim({}, True, True, events2)
    rt2._vnf_last_context = "in_game"
    rt2._vnf_gameplay_seen = False
    rt2._vnf_agent_title_return = True
    ns2["_vnf_detect_context"]()
    assert rt2._vnf_agent_title_return is False
    assert not [e for e in events2 if isinstance(e, dict) and e.get("type") in ("ending", "left_to_title")]


@pytest.mark.parametrize("menu_screen,expected", [(False, False), (True, True)])
def test_sor_inherited_menu_flag_is_not_game_menu_without_menu_screen(menu_screen: bool, expected: bool) -> None:
    showing = [("game_menu_page", NS(tag="menu"))] if menu_screen else []
    renpy = NS(
        store=NS(main_menu=True),
        context=lambda: NS(_menu=True),
        exports=NS(get_screen=lambda _name, layer=None: None, current_interact_type=lambda: "misc"),
    )
    ns = load_shim_functions(
        "_vnf_is_generic_game_menu_showing",
        namespace=dict(renpy=renpy, _vnf_get_showing_screens=lambda: [("menu", s) for _t, s in showing]),
    )
    ns["renpy"] = renpy
    assert ns["_vnf_is_generic_game_menu_showing"](allow_main_menu=True, require_menu_tag=False) is expected


@pytest.mark.parametrize("title_drawn,rows", [(False, ["Continue (click outside)"]), (True, [])])
def test_sor_native_dismiss_row_follows_title_showing_and_shim_stamps_main_menu_fact(
    title_drawn: bool, rows: list[str]
) -> None:
    from shim_loader import SHIM
    from shim_spec_helpers import dismiss_environment

    p = dismiss_environment()
    p.renpy.store.main_menu = True
    screens = {"main_menu": object()} if title_drawn else {}
    p.renpy.exports = NS(get_screen=lambda name, layer=None: screens.get(name))
    found = p.ns["_vnf_native_dismiss_rows"]() or []
    assert [row.get("label") for row in found] == rows

    source = " ".join(SHIM.read_text(encoding="utf-8").split())
    assert source.count('event["main_menu_context"] = bool(getattr(renpy.store, "main_menu", False))') == 2
    assert 'if (event.get("type") in ("dialogue", "narration", "say") and "main_menu_context" not in event):' in source
# ---------------------------------------------------------------------------
# Visible text tags, alt speaker plates, virtual pointer, screen categories,
# early screen build stack restoration, and NVL head-trim delta retention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
def test_sor_space_tag_separates_words_and_preserves_escaped_braces(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    ns = plain_text_shim(version)
    assert ns["_vnf_plain_text"]("Word{space=20}word", allow=[]) == "Word word"
    assert ns["_vnf_plain_text"]("Keep {{space=20} escaped", allow=[]) == "Keep {space=20} escaped"


@pytest.mark.parametrize("version", ["7.5.2", "8.2.3"])
@pytest.mark.parametrize(
    "who, expected",
    [
        ("{image=side_eileen_icon.png}{alt}Eileen{/alt}", ("dialogue", "Eileen")),
        ("Eileen", ("dialogue", "Eileen")),
    ],
)
def test_sor_icon_speaker_name_uses_alt_text_in_character_callback(
    version: str, who: str, expected: tuple[str, str]
) -> None:
    from shim_spec_helpers import _FakeSayNode, _character_callback_env, plain_text_shim

    plain = plain_text_shim(version)["_vnf_plain_text"]
    callback, pushed = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who=None,
        last_say_what=None,
        engine_version=tuple(int(part) for part in version.split(".")),
    )
    g = callback.__globals__
    g.update(
        _vnf_plain_text=plain,
        _vnf_text=str,
        _vnf_extend_delta=lambda *a, **k: None,
        _vnf_publish_story_event=lambda event, *parent, **kw: pushed.append(event),
        _vnf_take_shim_advance=lambda: True,
        _vnf_clock=lambda: 0.0,
        _vnf_engine_entry=lambda *a, **k: None,
        _vnf_extend_scope=lambda: None,
        _vnf_menu_redisplay_statement=lambda: False,
    )
    g["_vnf_runtime"] = type(
        "R",
        (),
        dict(
            drawing_empty_window=False,
            say_owner=None,
            _vnf_last_shim_action_time=None,
            display_say_payload=(who, "I'm right here."),
        ),
    )()
    callback("begin", True, type="say")
    assert (pushed[0]["type"], pushed[0].get("character")) == expected


@pytest.mark.parametrize("version", ["7.5.2", "8.2.3"])
def test_sor_nvl_entry_event_resolves_same_alt_speaker_name_as_callback(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    ns = plain_text_shim(version, "_vnf_nvl_entry_event")
    ns["_vnf_text"] = str
    row = ns["_vnf_nvl_entry_event"](
        ("{image=side_eileen_icon.png}{alt}Eileen{/alt}", "Hello there.", {})
    )
    assert (row["type"], row.get("character"), row["text"]) == (
        "dialogue",
        "Eileen",
        "Hello there.",
    )


def _sor_virtual_mouse_tracker(pointer: list[tuple[int, int]]):
    import ast
    from shim_spec_helpers import parse_shim_python

    node = next(
        n
        for n in parse_shim_python().body
        if isinstance(n, ast.ClassDef) and n.name == "_VNFMouseTracker"
    )
    ns = {
        "_VNF_NATIVE_OBJECT_TYPE": object,
        "vnf_player": NS(move_host_pointer=True),
        "_vnf_exception": NS(exception_flag=False),
        "renpy": NS(
            game=NS(after_rollback=False),
            display=NS(draw=NS(get_mouse_pos=lambda: pointer[0])),
        ),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<tracker>", "exec"), ns)
    return ns["_VNFMouseTracker"]()


def test_sor_virtual_mouse_tracker_treats_parked_scaled_pointer_and_first_read_as_idle() -> None:
    pointer = [(640, 360)]
    mouse = _sor_virtual_mouse_tracker(pointer)
    mouse.parked(640, 360)
    assert mouse.is_user_active() is False
    pointer[0] = (900, 500)
    assert mouse.is_user_active() is True

    initial_pointer = [(700, 500)]
    fresh_mouse = _sor_virtual_mouse_tracker(initial_pointer)
    assert fresh_mouse.is_user_active() is False
    assert (fresh_mouse.park_x, fresh_mouse.park_y) == (700, 500)


def _sor_real_screen_category_classifier():
    import ast
    from shim_spec_helpers import parse_shim_python

    ns = load_shim_functions("_vnf_categorize_action")
    constants = {
        "_VNF_SCREEN_CATEGORIES",
        "_VNF_NAV_ACTIONS",
        "_VNF_QUICK_FILE_ACTIONS",
        "_VNF_FILE_SLOT_SCREENS",
    }
    nodes = [
        node
        for node in parse_shim_python().body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id in constants for target in node.targets)
    ]
    assert len(nodes) == len(constants)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<real-screen-categories>", "exec"), ns)
    return ns["_vnf_categorize_action"]


@pytest.mark.parametrize(
    "screen",
    [
        "doubleimage",
        "doubleimage2",
        "tutorialtooltips",
        "characterstatus",
        "shopscreen",
        "my_shopscreen_widget",
        "achievements",
        "notifyimage",
        "mundanejob",
    ],
)
def test_sor_game_specific_screen_names_do_not_reclassify_unrelated_controls(screen: str) -> None:
    from vnflight.format import _categorize_button

    categorize = _sor_real_screen_category_classifier()
    assert categorize(dict(source="button", screen=screen, actions=["SetField"])) == "other"
    assert categorize(dict(source="button", screen=screen, actions=["Return"])) == "choice"
    if screen not in ("shopscreen", "my_shopscreen_widget"):
        assert _categorize_button(
            dict(label="Unlock gallery", screen=screen, actions=["Return"])
        ) not in (None, "info")


def test_sor_generic_screen_categories_and_adapter_overrides_remain_available() -> None:
    categorize = _sor_real_screen_category_classifier()
    assert categorize(dict(source="button", screen="hud", actions=["NullAction"])) == "info"
    assert (
        categorize(
            dict(
                source="button",
                screen="custom",
                actions=["SetField"],
                _interaction_type="shop",
            )
        )
        == "shop"
    )


def _sor_early_screen_build_fixture(failure: BaseException, control_cls: type[BaseException]):
    ui = NS(stack=["transient"], at_stack=[], imagemap_stack=[])
    ns = load_shim_functions(
        "_vnf_build_screen_early",
        namespace=dict(
            _VNF_CONTROL_EXCEPTIONS=(control_cls,),
            _vnf_is_sequence=lambda value: isinstance(value, list),
        ),
    )
    ns["renpy"].ui = ui

    class Screen:
        child = None

        def update(self) -> None:
            ui.stack.extend(["fixed", "vbox"])
            ui.at_stack.append("at")
            raise failure

    return ns, ui, Screen()


def test_sor_early_screen_build_restores_ui_stacks_propagates_jumps_and_owns_root_update() -> None:
    from shim_spec_helpers import SHIM

    class ControlFlow(BaseException):
        pass

    ns, ui, screen = _sor_early_screen_build_fixture(
        NameError("name 'missing' is not defined"), ControlFlow
    )
    ns["_vnf_build_screen_early"](screen)
    assert ui.stack == ["transient"] and ui.at_stack == [] and ui.imagemap_stack == []

    ns_jump, _, jump_screen = _sor_early_screen_build_fixture(ControlFlow(), ControlFlow)
    with pytest.raises(ControlFlow):
        ns_jump["_vnf_build_screen_early"](jump_screen)

    source = SHIM.read_text(encoding="utf-8")
    assert source.count("root.update()") == 1 and "scr.update()" not in source


def test_sor_nvl_delta_start_retains_head_trim_suffix_and_replays_ambiguous_turnover() -> None:
    delta = load_shim_functions("_vnf_nvl_delta_start")["_vnf_nvl_delta_start"]

    previous = [("E", "line %d" % i) for i in range(1, 11)]
    assert delta(previous, previous[1:] + [("E", "line 11")], len(previous)) == 9

    turnover_prev = [("E", "a"), ("E", "b"), ("E", "Yes.")]
    assert delta(turnover_prev, [("E", "Yes."), ("E", "new")], len(turnover_prev)) == 0

    append_prev = [("E", "a"), ("E", "b")]
    assert delta(append_prev, append_prev + [("E", "c")], 2) == 2

    cap_prev = [("E", "line 1"), ("E", "line 2")]
    assert delta(cap_prev, cap_prev[1:], 2) == 1

    rep_prev = [("E", "A"), ("E", "C"), ("E", "C"), ("E", "C")]
    assert delta(rep_prev, [("E", "C")] * 4, 4) == 0


# ---- Visual page-sampling hints, transform fades, and room-hold screenshot settling ----


@pytest.mark.parametrize("hint", ["readiness", "sample_ready"])
def test_sor_visual_delayed_content_and_hint_veto_validation(hint: str) -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    ns, rt, now, captures, visible, redraws = visual_capture_model()
    ready = [False]
    ns["_vnf_register_visual_screen"]("owned", kind="terminal", **{hint: lambda _row: ready[0]})
    visual_capture_observe(ns, "Owned sparse heading")
    for moment in (2, 10, 40):
        now[0] = moment
        visual_capture_observe(ns, "Owned sparse heading")
        assert not visual_capture_draw(ns)
    assert not redraws and not captures and rt.visual_candidate["sent"] == 0
    ready[0] = True
    visual_capture_observe(ns, "Owned populated content")
    assert redraws
    now[0] += 0.4
    visual_capture_observe(ns, "Owned populated content")
    visible["owned"].slow = True
    if hint == "sample_ready":
        assert not visual_capture_draw(ns)
        now[0] += 10
    assert visual_capture_draw(ns) and len(captures) == 1

    ns_v, rt_v, _, cap_v, _, _ = visual_capture_model()
    ns_v = load_shim_functions("_vnf_finish_visual_view", namespace=ns_v)
    iface_v = NS(surftree=object(), trans_pause=False)
    ns_v["renpy"].game = NS(interface=iface_v)
    ns_v["_vnf_register_visual_screen"]("owned", kind="terminal", readiness=lambda _r: False, sample_ready=lambda _r: True)
    visual_capture_observe(ns_v)
    ns_v["_vnf_visual_selected_after_draw"](iface_v)
    assert not ns_v["_vnf_finish_visual_view"]("owned") and not cap_v

    ns_b, rt_b, _, _, _, _ = visual_capture_model()
    ns_b["_vnf_register_visual_screen"]("owned", kind="terminal")
    visual_capture_observe(ns_b)
    ns_b["_vnf_register_visual_screen"]("owned", kind="terminal", sample_ready=lambda _r: "yes")
    with pytest.raises(ValueError):
        visual_capture_observe(ns_b)
    assert rt_b.visual_candidate is None


def test_sor_visual_sparse_short_page_closes_and_new_revision_gets_fresh_budget() -> None:
    from shim_spec_helpers import visual_capture_model, visual_capture_observe

    ns, rt, now, captures, _, _ = visual_capture_model()
    ns = load_shim_functions("_vnf_finish_visual_view", namespace=ns)
    interface = NS(surftree=object(), trans_pause=False)
    ns["renpy"].game = NS(interface=interface)
    ns["_vnf_capture_screenshot"] = lambda **kw: captures.append(kw) or True
    ns["_vnf_register_visual_screen"](
        "owned", kind="terminal", revision=lambda row: row["page"], sample_ready=lambda _row: False
    )
    visual_capture_observe(ns, "Owned brief page", page="one")
    now[0] = 40
    assert not ns["_vnf_visual_selected_after_draw"](interface)
    first_occ = rt.visual_view["occurrence"]
    assert ns["_vnf_finish_visual_view"]("owned") and not ns["_vnf_finish_visual_view"]("owned")
    visual_capture_observe(ns, "Owned next page", page="two")
    assert rt.visual_view["occurrence"] != first_occ
    assert not ns["_vnf_finish_visual_view"]("owned")
    interface.surftree = object()
    ns["_vnf_visual_selected_after_draw"](interface)
    assert ns["_vnf_finish_visual_view"]("owned") and len(captures) == 2
    assert captures[0]["view"]["occurrence"] != captures[1]["view"]["occurrence"]


def _sor_visual_transform(ns: dict[str, Any], alpha: float = 0.0) -> Any:
    node = NS(state=NS(alpha=alpha), slow=False, children=[])
    ns["_vnf_is_displayable"] = lambda n, kind: kind == "Transform" and hasattr(n, "state")
    ns["_vnf_displayable_children"] = lambda n: getattr(n, "children", [])
    return node


def _sor_visual_scene():
    from shim_spec_helpers import postrender_screenshot_environment

    ns, iface, _ = postrender_screenshot_environment()
    now, captures, screens = [0.0], [], {}
    ns["vnf_player"].see_visuals = True
    ns["_vnf_clock"] = lambda: now[0]
    ns["_vnf_client"] = NS(_visual_last_context=(1, 1))
    ns["renpy"].get_screen = screens.get
    ns["_vnf_visual_live_screens"] = lambda: list(screens.items())
    ns["_vnf_capture_screenshot"] = lambda **kw: captures.append(kw) or True
    ns["_vnf_request_screenshot"]("scene_change")
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [dict(triggers=["scene_change"])]
    return ns, iface, now, captures, screens


def test_sor_visual_terminal_scraper_intervals_typewriter_fade_and_map_timing() -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    ns, _, now, captures, _, _ = visual_capture_model()
    ns["_vnf_register_visual_screen"]("owned", kind="terminal", stages=2)
    for idx in range(9):
        now[0] = idx * 0.5
        visual_capture_observe(ns, "Owned growing signal " + str(idx))
        visual_capture_draw(ns)
        now[0] += 0.2
        visual_capture_draw(ns)
    assert len(captures) == 1 and captures[0]["view"]["stage"] == "sample"
    now[0] = 4.5
    visual_capture_observe(ns, "Owned growing signal 8")
    assert not visual_capture_draw(ns)
    now[0] = 5.1
    assert visual_capture_draw(ns) and [c["view"]["stage"] for c in captures] == ["sample", "settled"]
    for idx in range(20):
        now[0] += 1
        visual_capture_observe(ns, "Further text " + str(idx))
        assert not visual_capture_draw(ns)

    ns_tw, _, now_tw, cap_tw, vis_tw, _ = visual_capture_model()
    ns_tw["_vnf_register_visual_screen"]("owned", kind="terminal", stages=2)
    vis_tw["owned"].slow = True
    visual_capture_observe(ns_tw)
    now_tw[0] = 2.1
    visual_capture_observe(ns_tw)
    assert visual_capture_draw(ns_tw)
    now_tw[0] = 5
    assert not visual_capture_draw(ns_tw)
    vis_tw["owned"].slow = False
    assert visual_capture_draw(ns_tw) and cap_tw[-1]["view"]["stage"] == "settled"

    ns_fd, _, now_fd, cap_fd, vis_fd, _ = visual_capture_model()
    node_fd = vis_fd["owned"] = _sor_visual_transform(ns_fd)
    ns_fd["_vnf_register_visual_screen"]("owned", readiness=lambda _r: True)
    visual_capture_observe(ns_fd)
    assert not visual_capture_draw(ns_fd)
    for idx in range(1, 11):
        now_fd[0] = idx / 10
        node_fd.state.alpha = idx / 10
        assert not visual_capture_draw(ns_fd)
    now_fd[0] = 1.4
    assert visual_capture_draw(ns_fd) and len(cap_fd) == 1

    ns_mp, _, now_mp, cap_mp, _, _ = visual_capture_model()
    ns_mp["_vnf_register_visual_screen"]("owned", kind="map")
    visual_capture_observe(ns_mp)
    assert not visual_capture_draw(ns_mp)
    now_mp[0] = 0.2
    assert visual_capture_draw(ns_mp) and len(cap_mp) == 1


def test_sor_visual_looping_transform_bounded_samples_and_empty_shell_suppression() -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    for kind, stages, expected in (("terminal", 2, 2), ("map", 1, 1)):
        ns, rt, now, captures, visible, redraws = visual_capture_model()
        node = visible["owned"] = _sor_visual_transform(ns)
        ns["_vnf_register_visual_screen"]("owned", kind=kind, stages=stages)
        visual_capture_observe(ns)
        for idx in range(110):
            now[0] = idx / 10
            node.state.alpha = idx % 2
            visual_capture_draw(ns)
        count = len(redraws)
        assert len(captures) == expected and rt.visual_candidate["sent"] == stages
        assert all(c["view"]["stage"] == "sample" for c in captures)
        now[0] = 12
        visual_capture_draw(ns)
        assert len(redraws) == count

    ns_e, rt_e, now_e, cap_e, vis_e, _ = visual_capture_model()
    node_e = vis_e["owned"] = _sor_visual_transform(ns_e)
    ns_e["_vnf_register_visual_screen"]("owned", kind="terminal", stages=2)
    visual_capture_observe(ns_e, text="")
    for idx in range(110):
        now_e[0] = idx / 10
        node_e.state.alpha = idx % 2
        visual_capture_draw(ns_e)
    assert not cap_e and rt_e.visual_candidate["sent"] == 0


@pytest.mark.parametrize("end", ["unchanged", "timeline", "disabled", "loop"])
def test_sor_visual_scenery_faded_overlay_transparent_followup_and_timeline_bounds(end: str) -> None:
    if end == "unchanged":
        ns_f, iface_f, now_f, cap_f, scr_f = _sor_visual_scene()
        node_f = scr_f["owned_room"] = _sor_visual_transform(ns_f)
        for at, alpha in ((0.5, 0), (0.8, 0.3), (1.1, 0.6), (1.5, 1)):
            now_f[0] = at
            node_f.state.alpha = alpha
            ns_f["_vnf_request_screenshot"]("interaction")
            ns_f["_vnf_screenshot_after_draw"](iface_f)
            assert len([c for c in cap_f if c.get("triggers")]) == 1
        now_f[0] = 2.1
        ns_f["_vnf_screenshot_after_draw"](iface_f)
        assert cap_f[-1] == dict(triggers=["presentation_change"])
        for idx in range(3):
            now_f[0] += 1
            node_f.text = "Owned later dialogue " + str(idx)
            ns_f["_vnf_screenshot_after_draw"](iface_f)
        assert len([c for c in cap_f if c.get("triggers")]) == 2

        ns_t, iface_t, now_t, cap_t, scr_t = _sor_visual_scene()
        node_t = scr_t["owned_room"] = _sor_visual_transform(ns_t)
        ns_t["_vnf_capture_screenshot"] = lambda **_kw: None
        for at in (0.5, 1.1):
            now_t[0] = at
            ns_t["_vnf_screenshot_after_draw"](iface_t)
        assert ns_t["_vnf_runtime"].visual_scene_followup is not None
        node_t.state.alpha = 1
        now_t[0] = 2
        ns_t["_vnf_screenshot_after_draw"](iface_t)
        ns_t["_vnf_capture_screenshot"] = lambda **kw: cap_t.append(kw) or True
        now_t[0] = 2.6
        ns_t["_vnf_screenshot_after_draw"](iface_t)
        assert cap_t[-1] == dict(triggers=["presentation_change"]) and ns_t["_vnf_runtime"].visual_scene_followup is None

    ns, iface, now, captures, screens = _sor_visual_scene()
    if end != "unchanged":
        screens["owned_room"] = _sor_visual_transform(ns)
    if end == "timeline":
        ns["_vnf_runtime"].timeline_serial += 1
    if end == "disabled":
        ns["vnf_player"].screenshot_enabled = False
    for idx in range(1, 90):
        now[0] = idx / 10
        if end == "loop":
            screens["owned_room"].state.alpha = idx % 2
        ns["_vnf_screenshot_after_draw"](iface)
    expected = [dict(triggers=["scene_change"])] + ([dict(triggers=["presentation_change"])] if end == "loop" else [])
    assert captures == expected and ns["_vnf_runtime"].visual_scene_followup is None


class _SorOwnedTransition:
    pass


class _SorOwnedStillHold(_SorOwnedTransition):
    def __init__(self, new_widget: Any, old_widget: Any = None):
        self.new_widget, self.old_widget = new_widget, old_widget


def _sor_room_hold():
    ns, iface, now, captures, screens = _sor_visual_scene()
    captures[:] = []
    ns["renpy"].display.transition = NS(Transition=_SorOwnedTransition, NoTransition=_SorOwnedStillHold)
    ns["_vnf_displayable_children"] = lambda node: getattr(node, "children", [])
    ns["_vnf_slow_text_ids"] = lambda root: [1] if getattr(root, "slow", False) else []
    still = _SorOwnedStillHold(NS(children=[]), _SorOwnedTransition())
    root = NS(children=[still])
    ns["_vnf_runtime"].key_event_frame = (root, ns["renpy"].game.context(), 1)
    iface.trans_pause = True
    ns["_vnf_request_screenshot"]("scene_change")
    return ns, iface, now, captures, screens, still, root


@pytest.mark.parametrize("kind", ["fade", "nested_fade", "custom_hold", "stale_frame", "unknown", "oversize"])
def test_sor_visual_only_current_unblended_sdk_hold_can_capture_during_transition(kind: str) -> None:
    ns, iface, _now, captures, _screens, hold, root = _sor_room_hold()
    if kind == "fade":
        root.children = [_SorOwnedTransition()]
    elif kind == "nested_fade":
        hold.new_widget.children = [_SorOwnedTransition()]
    elif kind == "custom_hold":
        class CustomHold(_SorOwnedStillHold):
            pass
        root.children = [CustomHold(NS(children=[]))]
    elif kind == "stale_frame":
        ns["_vnf_runtime"].key_event_frame = (root, object(), 1)
    elif kind == "unknown":
        ns["renpy"].display.transition = NS()
    elif kind == "oversize":
        hold.new_widget.children = [NS(children=[]) for _ in range(520)]
    ns["_vnf_screenshot_after_draw"](iface)
    assert not any(c.get("triggers") for c in captures)
    assert ns["_vnf_runtime"]._vnf_screenshot_pending.get("scene_change")


def test_sor_visual_room_hold_nvl_terminal_readiness_and_scene_screen_modes() -> None:
    from shim_spec_helpers import visual_capture_draw, visual_capture_model, visual_capture_observe

    ns, iface, now, captures, screens, _, root = _sor_room_hold()
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [dict(triggers=["scene_change"])]
    iface.trans_pause = False
    now[0] = 0.4
    screens["nvl"] = NS(children=[], slow=False)
    ns["_vnf_screenshot_after_draw"](iface)
    now[0] = 1.0
    root.slow = True
    ns["_vnf_screenshot_after_draw"](iface)
    assert len(captures) == 1
    root.slow = False
    now[0] = 1.1
    ns["_vnf_screenshot_after_draw"](iface)
    assert captures == [dict(triggers=["scene_change"]), dict(triggers=["presentation_change"])]
    for idx in range(20):
        now[0] += 0.3
        screens["nvl"].text = "Owned changing text " + str(idx)
        ns["_vnf_screenshot_after_draw"](iface)
    assert len(captures) == 2

    ns_dis, iface_dis, _, cap_dis, _, _, _ = _sor_room_hold()
    ns_dis["vnf_player"].see_visuals = False
    ns_dis["_vnf_screenshot_after_draw"](iface_dis)
    assert not any(c.get("triggers") for c in cap_dis)

    for scraped in (False, True):
        ns_tr, iface_tr, _, cap_tr, scr_tr, _, _ = _sor_room_hold()
        ns_tr["_vnf_visual_screens"]["owned_terminal"] = ("terminal", 2, None, None, None)
        scr_tr["owned_terminal"] = NS(children=[])
        if scraped:
            ns_tr["_vnf_runtime"].visual_candidate = dict(ready=False)
        ns_tr["_vnf_screenshot_after_draw"](iface_tr)
        assert not any(c.get("triggers") for c in cap_tr) and ns_tr["_vnf_runtime"]._vnf_screenshot_pending.get("scene_change")

    ns_so, iface_so, _, cap_so, scr_so, _, _ = _sor_room_hold()
    ns_so["vnf_player"].visual_screens = False
    ns_so["_vnf_visual_screens"]["owned_terminal"] = ("terminal", 2, None, None, None)
    scr_so["owned_terminal"] = NS(children=[])
    ns_so["_vnf_runtime"].visual_candidate = dict(ready=False)
    ns_so["_vnf_screenshot_after_draw"](iface_so)
    assert cap_so == [dict(triggers=["scene_change"])] and ns_so["_vnf_runtime"].visual_scene_followup is None

    ns_sc, iface_sc, _, cap_sc, _ = _sor_visual_scene()
    ns_sc["vnf_player"].visual_scenes = False
    ns_sc["_vnf_client"]._visual_last_context = None
    cap_sc.clear()
    ns_sc["_vnf_request_screenshot"]("scene_change")
    ns_sc["_vnf_screenshot_after_draw"](iface_sc)
    assert cap_sc == [{}]
    ns_m, _, now_m, cap_m, _, _ = visual_capture_model()
    ns_m["vnf_player"].visual_scenes = False
    ns_m["_vnf_register_visual_screen"]("owned", kind="map")
    visual_capture_observe(ns_m)
    now_m[0] = 0.5
    visual_capture_draw(ns_m)
    assert [c["triggers"] for c in cap_m] == [["selected_view"]]


def test_duplicate_text_removal_keeps_parallel_metadata_arrays_aligned() -> None:
    from shim_spec_helpers import Container, Text, scrape, shim

    ns = load_shim_functions("_vnf_transform_drop_duplicate_texts", namespace=shim())
    shared = Text("Shared")
    tree = Container(
        Container(Text("STR"), Text("DEX")),
        shared,
        Container(shared),
        Container(Text("5"), Text("5")),
    )
    data = scrape(ns, tree)
    data["_tag"] = "stats"
    data["_text_sections"] = [f"sec-{idx}" for idx in range(len(data["texts"]))]
    orig_texts = list(data["texts"])
    orig_paths = list(data["_text_paths"])
    orig_sections = list(data["_text_sections"])
    orig_ids = list(data["_text_ids"])
    assert orig_texts == ["STR", "DEX", "Shared", "Shared", "5", "5"]

    screen, = ns["_vnf_transform_drop_duplicate_texts"]([data])
    kept = [0, 1, 2, 4, 5]
    assert screen["texts"] == [orig_texts[i] for i in kept]
    assert screen["_text_paths"] == [orig_paths[i] for i in kept]
    assert screen["_text_sections"] == [orig_sections[i] for i in kept]
    assert screen["_text_ids"] == [orig_ids[i] for i in kept]
    reshaped = dict(texts=["A", "A", "B"], _text_ids=[1, 2], _text_paths=[(0,), (1,), (2,)])
    screen_reshaped, = ns["_vnf_transform_drop_duplicate_texts"]([reshaped])
    assert screen_reshaped["texts"] == ["A", "B"] and screen_reshaped["_text_paths"] == [(0,), (2,)]


def test_inventory_stats_capture_is_value_copy_and_preserves_caller_unsupported_keys() -> None:
    inventory: list[dict[Any, Any]] = [{"name": "Sword"}]
    stats: dict[Any, Any] = {"skills": {"sword": 1}}
    ns = load_shim_functions(
        "_vnf_capture_inventory_stats",
        namespace={"_vnf_get_inventory_stats": lambda: (inventory, stats), "_VNF_CONTROL_EXCEPTIONS": ()},
    )
    before = ns["_vnf_capture_inventory_stats"]()
    inventory[0]["name"] = "Shield"
    stats["skills"]["sword"] = 2
    after = ns["_vnf_capture_inventory_stats"]()
    assert before == ([{"name": "Sword"}], {"skills": {"sword": 1}})
    assert after != before

    inv_unsup: list[dict[Any, Any]] = [{"name": "Sword", ("unsupported",): "ignored", "stats": {"damage": 4}}]
    stats_unsup: dict[Any, Any] = {"health": 12, ("unsupported",): 1, "skills": {"sword": 2, (1, 2): 3}}
    ns2 = load_shim_functions(
        "_vnf_capture_inventory_stats",
        namespace={"_vnf_get_inventory_stats": lambda: (inv_unsup, stats_unsup), "_VNF_CONTROL_EXCEPTIONS": ()},
    )
    result = ns2["_vnf_capture_inventory_stats"]()
    assert result == ([{"name": "Sword", "stats": {"damage": 4}}], {"health": 12, "skills": {"sword": 2}})
    assert ("unsupported",) in inv_unsup[0]
    stats_unsup["skills"]["sword"] = 99
    assert result[1]["skills"]["sword"] == 2


def test_label_callback_engine_control_flow_is_not_swallowed() -> None:
    class Jump(Exception):
        pass

    calls: list[Any] = []
    jump = Jump()

    def game(*_a: Any) -> None:
        raise jump

    config = NS(label_callback=game)
    ns = load_shim_functions(
        "_vnf_register_label_callback",
        namespace={
            "renpy": NS(config=config),
            "vnf_player": NS(enabled=True),
            "_vnf_runtime": NS(),
            "_VNF_NATIVE_LIST_TYPE": list,
            "_VNF_CONTROL_EXCEPTIONS": (Jump,),
            "_vnf_text": str,
            "_vnf_log": calls.append,
        },
    )
    ns["_vnf_register_label_callback"](lambda *_a: calls.append("mod"))
    with pytest.raises(Jump) as raised:
        config.label_callback("start", False)
    assert raised.value is jump and calls == ["mod"]


@pytest.mark.parametrize("with_blocker", [False, True])
def test_blocker_and_failure_after_delivered_step_may_have_applied(with_blocker: bool) -> None:
    from vnflight import handlers
    from vnflight.action_outcome import action_verdict

    published: list[dict[str, Any]] = []
    steps = [{"type": "click_button", "label": "Open map"}, {"type": "click_button", "label": "Pick herb"}]
    preresolve = NS(
        steps=steps,
        delivered=True,
        step_idx=1,
        button_only=False,
        in_flight=False,
        final_target=1,
        final_value_map={1: "b"},
        step_start=None,
        step_focus=False,
    )
    preresolve.reset = lambda: steps.__delitem__(slice(None))
    request = NS(
        action_nonce="n1",
        choice_attempt=None,
        obs_start=None,
        obs_target=None,
        received_action=None,
        focus_applied=False,
        scroll_correction=False,
        state=None,
        obs_deadline=None,
    )
    stubs: dict[str, Any] = {
        "_VNF_NATIVE_DICT_TYPE": dict,
        "_vnf_preresolve": preresolve,
        "_vnf_request": request,
        "_VNFRequestState": NS(POLLING="polling"),
        "_vnf_engine_entry": lambda fn, *a, **k: fn(*a, **k),
        "_vnf_release_choice_scroll": lambda: None,
        "_vnf_unblock_mouse": lambda: None,
        "_vnf_runtime": NS(action_binding_counts={}, active_menu_serial=1, timeline_serial=1),
        "_vnf_finish_choice_attempt": lambda attempt, success, error, resolution=None: error,
        "_vnf_publish_command_result": lambda nonce, event, deliver=None: published.append(event),
        "_vnf_client": NS(push_event=None),
        "vnf_player": NS(enabled=True, scrape_visible_list=()),
        "_vnf_current_menu_context": [{}],
        "_vnf_hidden_menu_indices": lambda m: set(),
        "_vnf_clock": lambda: 0.0,
        "_vnf_log": lambda *a: None,
        "_vnf_collect_reachable_buttons": lambda: [],
        "_vnf_match_step_button": lambda step, rows: rows[0] if rows else None,
        "_vnf_complete_pre_resolve_sequence": lambda: published.append({"completed": True}),
        "_VNF_CONTROL_EXCEPTIONS": (KeyboardInterrupt,),
        "_vnf_autoskip_request_blocker": (lambda: ("The selected choice is hidden.", "choice_hidden")) if with_blocker else (lambda: None),
    }
    ns = load_shim_functions(
        "_vnf_execute_pre_resolve_steps",
        "_vnf_fail_pre_resolve",
        "_vnf_report_pending_choice",
        "_vnf_receipt",
        namespace=dict(stubs),
    )
    ns.update(stubs)
    ns["_vnf_execute_pre_resolve_steps"]()
    receipt = published[0]
    assert receipt["execution_applied"] is True and receipt["mutation_may_have_applied"] is True
    assert receipt["retry_safe"] is False
    host_row = dict(receipt, delivery="sent", transaction_state="failed")
    assert action_verdict(host_row).kind == "unconfirmed"
    client = NS(_unconfirmed_act_mark=("n1", "req-1", "req-0"), _acted_request_id="req-1")
    handlers._release_unrun_act_mark(NS(client=client), dict(host_row, action_nonce="n1"))
    assert client._acted_request_id == "req-1"
    if not with_blocker:
        assert "Earlier setup steps already ran" in receipt["error"]


@pytest.mark.parametrize("depth,same_scope", [(0, True), (1, False)])
def test_command_runs_when_no_action_executes_or_in_child_interaction(depth: int, same_scope: bool) -> None:
    scope = object()
    started: list[Any] = []
    runtime = NS(
        agent_action_depth=depth,
        native_dismiss_scope=scope,
        agent_action_scope=scope if same_scope else object(),
        _vnf_back_pending=None,
    )
    box: list[Any] = [{"name": "load", "nonce": "load-1", "args": {}}]
    ns = load_shim_functions(
        "_vnf_execute_pending_command",
        namespace={
            "_vnf_runtime": runtime,
            "_vnf_pending_command_box": box,
            "vnf_player": NS(enabled=True),
            "_vnf_client": NS(has_pending_critical_events=lambda: False),
        },
    )
    ns["_vnf_reject_stale_polled_command"] = lambda cmd: started.append(cmd) or True
    ns["_vnf_execute_pending_command"]()
    assert started and box[0] is None


@pytest.mark.parametrize("applied", [False, True])
def test_choice_refusal_reports_setup_wording_and_does_not_leak_to_second_attempt(applied: bool) -> None:
    events: list[dict[str, Any]] = []
    ns = load_shim_functions(
        "_vnf_fail_pre_resolve",
        namespace={
            "_vnf_request": NS(action_nonce="owned", choice_attempt={"setup_applied": applied}),
            "_vnf_preresolve": NS(steps=[], reset=lambda: None),
            "_vnf_unblock_mouse": lambda: None,
            "_VNFRequestState": NS(POLLING="polling"),
            "_vnf_client": NS(push_event=events.append),
        },
    )
    ns["_vnf_fail_pre_resolve"]("Covered by a popup", reason="control_unavailable")
    assert len(events) == 1 and events[0]["success"] is False
    assert events[0]["reason"] == ("setup_applied_choice_unreachable" if applied else "control_unavailable")
    assert ("setup-button actions may have run" in events[0]["error"]) == applied
    ns["_vnf_request"].action_nonce = "second"
    ns["_vnf_fail_pre_resolve"]("Covered by a popup", reason="control_unavailable")
    assert events[-1]["reason"] == "control_unavailable"
    assert "setup" not in events[-1]["error"].lower()


def test_main_menu_save_load_shape_key_screen_mismatch_and_called_controls() -> None:
    from shim_spec_helpers import (
        advance_called_screen_refusal,
        prompt_frame,
        prompt_interact,
        prompt_pipeline,
        prompt_published,
        run_prompt_shape,
        screen_text_rows,
    )

    s = prompt_pipeline(None)
    s.p.contexts[-1]._menu = True
    s.ns["renpy"].exports.current_interact_type = lambda: "misc"
    prompt_interact(s)
    page = s.scrape("menu", text="Load", button=True)
    assert not screen_text_rows(page)
    assert prompt_published(s)["awaited_screens"] == ["menu"]

    frames = [
        prompt_frame(1, {"q": ["East or west?"]}, ["East or west?"], act=True),
        prompt_frame(2, {"menu": ["Save", "Page 1"]}, ctx="menu", stack=["main", "menu"], menu=True, drawn=1, settles=True),
        prompt_frame(2, {"menu": ["Load", "Page 1"]}, ctx="menu", stack=["main", "menu"], menu=True, drawn=2),
        prompt_frame(1, {"q": ["East or west?"]}, drawn=2),
    ]
    got = run_prompt_shape(frames)
    want = [(fr["rows"], fr["settles"] if fr["settles"] is not None else got[i][1]) for i, fr in enumerate(frames)]
    assert got == want

    ns_tags = load_shim_functions("_vnf_prompt_screen_tags", "_vnf_screen_awaits_return")
    ns_tags["_vnf_called_screen_owner"] = lambda: None
    ns_tags["renpy"] = NS(
        exports=NS(current_interact_type=lambda: "misc"),
        game=NS(interface=NS(trans_pause=False), context=lambda: NS(interacting=True), contexts=[]),
        display=NS(behavior=NS(), focus=NS(focus_list=[])),
    )
    ns_tags["_vnf_choice_action_facts"] = lambda action: [{"kind": "returning" if action == "return" else "nonreturning"}]
    ns_tags["_vnf_runtime"].key_actions = [{"screen": "hud", "label": "Key K_ESCAPE", "_action_obj": "return"}]
    assert ns_tags["_vnf_prompt_screen_tags"]([{"_tag": "map", "buttons": []}], []) == []

    use_msg = "A call_screen interaction is active; <use act()> on a visible control."
    wait_msg = "A called screen is waiting with no control to use yet; <wait()> if it may go on by itself, or <use rewind()>."
    assert advance_called_screen_refusal([{"screen": "door", "type": "key", "disabled": False}])["error"] == use_msg
    assert advance_called_screen_refusal([{"screen": "door", "type": "info", "disabled": False, "caption": True}])["error"] == wait_msg
    assert (
        advance_called_screen_refusal(
            [
                {"screen": "_focus_list", "type": "other", "disabled": False, "action_names": ["Rollback"]},
                {"screen": "_focus_list", "type": "other", "disabled": False, "action_names": ["ToggleField"]},
            ]
        )["error"]
        == wait_msg
    )

    owner = dict.fromkeys(
        ("error_screen", "main_menu", "game_menu", "menu_screen", "modal", "menu", "held", "choice_screen", "input_screen", "overlay"),
        False,
    )
    owner.update(called_screen="screen", request=None)
    ns_fb = load_shim_functions("_vnf_story_advance_block_reason")
    ns_fb.update(
        vnf_player=NS(enabled=True),
        _vnf_flow_command_refusal=lambda *a: None,
        _vnf_interaction_owner=lambda: owner,
        _vnf_refusal=lambda **kw: kw,
        _vnf_guidance=lambda s: s,
    )
    ns_fb["_vnf_runtime"]._vnf_current_interactions = [{"screen": "door", "type": "choice", "disabled": False}]
    assert ns_fb["_vnf_story_advance_block_reason"]()["error"] == use_msg


def test_ui_transient_text_is_one_story_row_per_showing_and_filters_non_story_contexts() -> None:
    pushed: list[dict[str, Any]] = []
    context = NS(interacting=True, scene_lists=NS(layers={}))
    state = NS(kind="misc", called=None, menu=False, drawn=0)
    renpy = NS(
        game=NS(context=lambda: context, interface=NS(trans_pause=False)),
        exports=NS(current_interact_type=lambda: state.kind),
        config=NS(transient_layers=["transient"]),
    )

    def walk(d: Any, data: dict[str, Any]) -> None:
        data["texts"].extend(getattr(d, "texts", ()))

    ns = load_shim_functions(
        "_vnf_transient_text",
        "_vnf_observe_transient_text",
        "_vnf_prompt_body_due_tags",
        namespace={"renpy": renpy, "_vnf_runtime": NS(), "_VNF_NATIVE_LIST_TYPE": list},
    )
    ns.update(
        {
            "_vnf_called_screen_owner": lambda binding=False: state.called,
            "_vnf_walk_screen": walk,
            "_vnf_prompt_drawn_action": lambda: state.drawn,
            "_vnf_prompt_context": lambda: (context, [context]),
            "_vnf_in_game_menu_context": lambda: state.menu,
            "_vnf_client": NS(push_event=lambda event: pushed.append(event)),
        }
    )

    def show(*entries: tuple[Any, list[str]], layer: str = "transient") -> None:
        context.scene_lists.layers = {
            layer: [NS(tag=tag, displayable=NS(texts=list(texts))) for tag, texts in entries]
        }

    observe = ns["_vnf_observe_transient_text"]
    show((None, ["A question?"]), (None, []))
    observe()
    observe()
    assert pushed == [{"type": "screen_text", "texts": ["A question?"], "screens": ["_transient"]}]
    show((None, ["A question?"]))
    observe()
    assert len(pushed) == 1  # redrawn by a loop: nothing new to read
    show()
    observe()
    show((None, ["A question?"]))
    observe()
    assert len(pushed) == 2  # asked again after another frame
    state.drawn = 1
    show((None, ["A question?"]))
    observe()
    assert len(pushed) == 3  # asked again after an action

    pushed.clear()
    show(("hud", ["Day 3"]))
    observe()
    show((None, ["Gold: 5"]), layer="overlay")
    observe()
    for kind in ("say", "menu", "input"):
        state.kind = kind
        show((None, ["Line"]))
        observe()
    state.kind, state.called = "misc", "map"
    observe()
    state.called, state.menu = None, True
    observe()
    assert pushed == []
    assert ns["_vnf_transient_text"]() is not None


def test_a_ui_loop_redrawn_by_a_timer_tells_only_its_new_lines() -> None:
    pushed: list[list[str]] = []
    context = NS(interacting=True, scene_lists=NS(layers={}))
    ns = load_shim_functions(
        "_vnf_transient_text", "_vnf_observe_transient_text", "_vnf_prompt_body_due_tags",
        namespace={"renpy": NS(game=NS(context=lambda: context, interface=NS(trans_pause=False)),
                               exports=NS(current_interact_type=lambda: "misc"),
                               config=NS(transient_layers=["transient"])),
                   "_vnf_runtime": NS(), "_VNF_NATIVE_LIST_TYPE": list})
    action = [0]
    ns.update(_vnf_called_screen_owner=lambda binding=False: None,
              _vnf_walk_screen=lambda d, data: data["texts"].extend(d.texts),
              _vnf_prompt_drawn_action=lambda: action[0], _vnf_prompt_context=lambda: (context, [context]),
              _vnf_in_game_menu_context=lambda: False,
              _vnf_client=NS(push_event=lambda event: pushed.append(event["texts"])))

    def frame(*texts: str) -> None:
        context.scene_lists.layers = {"transient": [NS(tag=None, displayable=NS(texts=list(texts)))]}
        ns["_vnf_observe_transient_text"]()
        ns["_vnf_observe_transient_text"]()

    for left in (11, 10, 9, 8):
        frame("Where will you go?", "Time: %d" % left)
    assert pushed == [["Where will you go?", "Time: 11"]]
    frame("Where will you go?", "Time: 7", "A bell rings.")
    assert pushed[1:] == [["A bell rings."]]
    action[0] = 1
    frame("Where will you go?", "Time: 6")
    assert pushed[2:] == [["Where will you go?", "Time: 6"]]
    # Cards that replace each other are all told, whatever differs.
    for card in ("1998", "2003", "Years later"):
        frame(card)
    assert pushed[3:] == [["1998"], ["2003"], ["Years later"]]


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("base,between", [
    ("Stop.", []),
    ("Stop.{nw}{fast}", []),
    ("Stop.{nw}", [(None, "choose")]),
])
def test_fast_line_after_a_wait_or_menu_is_new_even_with_a_sprite_change(version, base, between):
    rows = _sor_say_sequence([("e", base)] + between + [(None, "show sprite"), ("e", "Stop.{fast}")], version)
    lines = [row for row in rows if row["type"] == "dialogue"]
    assert [row["text"] for row in lines] == ["Stop.", "Stop."]
    assert "extends" not in lines[1]


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_one_sprite_change_suppresses_only_one_identical_fast_redraw(version):
    events = _sor_say_sequence([("e", "Hi.{nw}"), (None, "show sprite"),
                                ("e", "Hi.{fast}"), ("e", "Hi.{fast}")], version)
    assert [row["text"] for row in events if row["type"] == "dialogue"] == ["Hi.", "Hi."]
