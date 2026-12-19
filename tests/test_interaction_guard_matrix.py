"""Run the REAL advance/back/auto-advance guards of one tree over engine-shaped states.

Adapted from an independent guard-matrix probe; expected outcomes pin
advance, back and auto-advance for each engine family.
Engine facts used for the stubs (Ren'Py 7.5.2 / 8.5.2 source):
  * character.show_display_say shows the say screen with _transient=True and
    _tag=<screen name> or "block{n}_multiple{m}_<screen>" (multiple=).
  * character SlowDone shows "_ctc" with _transient=True when ctc_position="fixed"
    and the game has no "ctc" screen.
  * display/error.py shows the exception screen ("_exception") with _transient=True
    and calls ui.interact(type="screen") in a context without rollback.
  * exports.input shows "input" with _transient=True; menus show "choice" transient.
  * `call screen X` shows X with _transient=True and interact type "screen".
"""
import json, os, sys, time, types

from test_shim_static import load_shim_functions, parse_shim_python, function_node  # noqa

NS = types.SimpleNamespace


class Return(object):
    def __init__(self, value=None): self.value = value
    def __repr__(self): return "Return(%r)" % (self.value,)


class Hide(object):
    def __init__(self, tag, _layer=None): self.tag = tag
    def __repr__(self): return "Hide(%r)" % (self.tag,)


class EndInteraction(Exception):
    pass


def scr(transient=False, modal=False):
    return NS(transient=transient, modal=modal)


SAY = ("say", scr(True))
SCENARIOS = {
    # name: dict(screens=[(tag, disp)], itype, main_menu, menu_ctx, request, menu, held, what)
    "plain_dialogue": dict(screens=[SAY], itype="say"),
    "nvl_page": dict(screens=[("nvl", scr(True))], itype="say"),
    "ctc_pause_ctc_screen": dict(screens=[SAY, ("ctc", scr(True))], itype="say"),
    "ctc_fixed__ctc": dict(screens=[SAY, ("_ctc", scr(True))], itype="say"),
    "custom_say_screen": dict(screens=[("say_window2", scr(True))], itype="say"),
    "multiple_dialogue": dict(screens=[("block1_multiple2_say", scr(True)),
                                       ("block2_multiple2_say", scr(True))], itype="say"),
    "speech_bubble": dict(screens=[("bubble", scr(True))], itype="say"),
    "pause_no_say": dict(screens=[], itype="pause", what=None, in_pause=True),
    "call_screen_nonmodal": dict(screens=[("map", scr(True))], itype="screen"),
    "call_screen_modal": dict(screens=[("map", scr(True, True))], itype="screen"),
    "modal_overlay_panel": dict(screens=[SAY, ("evidence_screen", scr(False, True))], itype="say",
                                overlays={"evidence_screen"}),
    "panel_over_call_screen": dict(screens=[("map", scr(True)), ("evidence_screen", scr(False, True))],
                                   itype="screen", overlays={"evidence_screen"}),
    "nonmodal_blocking_overlay": dict(screens=[SAY, ("inventory", scr(False))], itype="say",
                                      overlays={"inventory"}),
    "passive_overlay": dict(screens=[SAY, ("echo_terminal_live", scr(False))], itype="say",
                            overlays={"echo_terminal_live"}, passive={"echo_terminal_live"}),
    "exception_screen": dict(screens=[("_exception", scr(True))], itype="screen"),
    "main_menu": dict(screens=[("main_menu", scr(False))], itype="misc", main_menu=True, menu_ctx=True),
    "game_menu_save": dict(screens=[("save", scr(False))], itype="misc", menu_ctx=True,
                           extra_get={"save"}),
    "confirm_over_game_menu": dict(screens=[("save", scr(False)), ("confirm", scr(True, True))],
                                  itype="screen", menu_ctx=True, extra_get={"save"}),
    "game_menu_untagged": dict(screens=[("journal_page", scr(False))], itype="misc", menu_ctx=True),
    "choice_request": dict(screens=[("choice", scr(True))], itype="menu", request="choice",
                           menu=True),
    "menu_pacing_window": dict(screens=[SAY], itype="say", menu=True),
    "timed_menu": dict(screens=[("choice", scr(True)), ("timer_bar", scr(False))], itype="menu",
                       menu=True, request="choice"),
    "autoskip_held_single_choice": dict(screens=[SAY], itype="say", held=True),
    "input_request": dict(screens=[("input", scr(True))], itype="input", request="input"),
    "input_screen_no_request": dict(screens=[("input", scr(True))], itype="input"),
}


def run(name, sc, engine, back_args=None):
    class ScreenDisplayable(NS):
        pass
    showing = []
    for tag, original in sc.get("screens", []):
        screen = ScreenDisplayable(modal=original.modal, tag=tag, layer='screens', phase=1,
                                   scope={}, screen=NS(sensitive=True))
        if engine != '6.99':
            screen.transient = original.transient
        showing.append((tag, screen))
    by_tag = dict(showing)
    for t in sc.get("extra_get", ()):
        by_tag.setdefault(t, scr())
    # get_screen returns hidden-from-scrape tags too (say/choice/ctc are skipped by the scraper)
    def get_screen(tag, layer=None):
        return by_tag.get(tag)

    class SL(object):
        def __init__(self):
            self.layers = {'screens': [NS(tag=tag, displayable=screen) for tag, screen in showing]}

    what = sc.get("what", "Hello there.")
    renpy = NS(
        config=NS(layers=['screens'], top_layers=[]),
        display=NS(screen=NS(ScreenDisplayable=ScreenDisplayable, OLD=4, HIDE=3)),
        python=NS(py_eval=lambda expression, **kwargs: expression),
        store=NS(main_menu=sc.get("main_menu", False), _last_say_what=what),
        exports=NS(get_screen=get_screen, current_interact_type=lambda: sc.get("itype", "say"),
                   scene_lists=lambda: SL(), end_interaction=None, restart_interaction=lambda: None),
        context=lambda: NS(_menu=sc.get("menu_ctx", False)),
        game=NS(),
    )
    story_context = NS(label_name="day1", current="x")
    renpy.game.context = lambda: story_context
    renpy.game.contexts = [story_context]
    ended = []
    def end_interaction(v):
        ended.append(v)
    renpy.exports.end_interaction = end_interaction
    runtime = NS(timeline_serial=0, active_menu_serial=1, _vnf_active_call_screen_name=None,
                 pause_scopes=([dict(context=story_context, source='bare', hard=False,
                    dismiss_pause=True, resolved_delay=None)] if sc.get('in_pause') else []), native_command_pending=None,
                 _vnf_native_action_queue=None, _vnf_auto_advance_active=True,
                 _vnf_auto_advance_last_what=what if what else "__pause__",
                 _vnf_auto_advance_say_time=0.0, _vnf_last_shim_action_time=None,
                 # The called map's own visible control (its Close button).
                 _vnf_current_interactions=[dict(screen='map', disabled=False)])
    runtime.say_owner = dict(serial=1, context=story_context, text=what, interactive=True,
                             shown=True, shown_serial=1, started=0)
    events, back_actions = [], []
    req = sc.get("request")
    ns = dict(
        _vnf_is_renpy6=engine == '6.99',
        renpy=renpy, vnf_player=NS(enabled=True, debug=False, auto_advance=True,
                                   auto_advance_delay=0, reading_cps=0, text_cps=0,
                                   post_reveal_hold=0),
        _vnf_runtime=runtime,
        _vnf_request=NS(request_id=("r1" if req else None), is_input=(req == "input")),
        _vnf_current_menu_context=[dict(req_id="r1", native_input=(1, 0, story_context, 1, (), None))
                                   if sc.get("menu") else None],
        _vnf_autoskip=NS(pause_reasons=(["hold"] if sc.get("held") else []), resolve_native_input=None),
        _vnf_overlay_screens=set(sc.get("overlays", ())),
        _vnf_passive_overlay_screens=set(sc.get("passive", ())),
        _VNF_VISIBLE_SCRAPE_SKIP={"say", "choice", "ctc", "notify", "skip_indicator", "_",
                                  "quick_menu", "text_input"},
        _vnf_tb_module=__import__("traceback"),
        _VNF_NATIVE_DICT_TYPE=dict, Return=Return, Hide=Hide,
        _vnf_client=NS(push_event=events.append),
        _vnf_receipt=lambda **kw: dict(type="command_result", **kw),
        _vnf_text=str,
        _vnf_queue_back_action=lambda action, args, **kw: back_actions.append((repr(action), kw)),
        _vnf_effective_dialogue_advance_mode=lambda: "external",
        _vnf_pref_sync_auto_advance=lambda: None,
        _vnf_refresh_transform_pause_reasons=lambda: False,
        _vnf_auto_advanced_flag=[False],
        _vnf_EndInteraction=EndInteraction, _VNF_CONTROL_EXCEPTIONS=(),
        _vnf_time=time, _vnf_time_module=time,
    )
    names = ["_vnf_story_advance_block_reason", "_vnf_has_transient_custom_screen",
             "_vnf_has_modal_overlay", "_vnf_is_generic_game_menu_showing",
             "_vnf_get_showing_screens", "_vnf_cmd_back", "_vnf_periodic_auto_advance",
             "_vnf_game_allows_rewind"]
    module = parse_shim_python()
    try:
        function_node(module, "_vnf_interaction_owner")
        names.extend(("_vnf_title_showing", "_vnf_interaction_owner"))
    except Exception:
        pass
    if sc.get("legacy_menu"):
        runtime.rewind_interact_scope = dict(legacy_menu=True)
    f = load_shim_functions(*names, namespace=ns)
    for k in ("_vnf_pref_sync_auto_advance", "_vnf_refresh_transform_pause_reasons", "_vnf_effective_dialogue_advance_mode", "_vnf_queue_back_action"):
        f[k] = ns[k]
    out = {}
    out["advance"] = (f["_vnf_story_advance_block_reason"]() or {}).get("error")
    f["_vnf_cmd_back"]("back", back_args or {"nonce": "b1"})
    if back_actions:
        out["back"] = "queued %s %s" % back_actions[0]
    else:
        ev = events[-1]
        out["back"] = ("refused%s: %s" % (" [nothing_to_close]" if ev.get("nothing_to_close") else "",
                                          ev.get("error")))
    f["_vnf_periodic_auto_advance"]()
    out["auto"] = "fired end_interaction(%r)" % ended[0] if ended else "held"
    return out


import pytest
from pathlib import Path
EXPECTED = json.loads(Path(__file__).with_name('interaction_guard_matrix.json').read_text(encoding='utf-8'))

@pytest.mark.parametrize('engine', ['6.99', '7.5', '8.5'])
@pytest.mark.parametrize('name', list(SCENARIOS))
def test_engine_interaction_guard_matrix(engine, name):
    expected = dict(EXPECTED[name])
    if engine == '6.99' and name == 'panel_over_call_screen':
        # R6 has no transient bit to prove the panel is independently hideable.
        expected['back'] = EXPECTED['call_screen_nonmodal']['back']
    assert run(name, SCENARIOS[name], engine) == expected


@pytest.mark.parametrize('engine', ['6.99', '7.5', '8.5'])
def test_modal_engine_error_has_its_own_advance_reason(engine):
    scenario = dict(screens=[('_exception', scr(True, True))], itype='screen')
    assert run('modal_error', scenario, engine)['advance'] == EXPECTED['exception_screen']['advance']


def test_exception_context_rewind_names_native_controls_not_the_rewind_command():
    ns = load_shim_functions("_vnf_rewind_refusal_reason", namespace={
        "renpy": NS(config=NS(rollback_enabled=True), store=NS(_rollback=True),
                    game=NS(context=lambda: NS(rollback=False)),
                    exports=NS(get_screen=lambda name: object() if name == "_exception" else None,
                               can_rollback=lambda: True)),
    })
    refusal = ns["_vnf_rewind_refusal_reason"]()
    reason, message = refusal["reason"], refusal["error"]
    assert refusal["execution_applied"] is False
    assert reason == "exception_screen"
    assert "state()" in message and "act()" in message
    assert "Rollback" in message
    assert "rewind() command cannot" in message


@pytest.mark.parametrize("screens,legacy", [([], False), ([], True), ([("journal", scr())], True)])
def test_back_never_answers_a_classic_confirmation(screens, legacy):
    for engine in ("6.99", "7.5", "8.5"):
        result = run("classic", dict(screens=screens, itype="misc", menu_ctx=True, legacy_menu=legacy), engine)
        assert result["back"].startswith("refused") and "confirmation" in result["back"]
