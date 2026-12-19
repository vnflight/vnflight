"""Automatic advance never ends a pause the shim promises to keep.

Engines build every pause with ``saybehavior(afm=" ")``, and that AFM timeout
ignores the dismiss mapping; the shim's afm_callback vetoes it while the
agent's automation owns AFM. The periodic auto-advance also holds a pause that
shows usable decision controls, like the paced pause timer.
"""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


def afm_callback(record, auto_advance=True, fast_forward=False):
    stand_ins = dict(
        vnf_player=NS(enabled=True, auto_advance=auto_advance, fast_forward=fast_forward),
        _vnf_engine_entry=lambda f, *a: f(*a), _vnf_dialogue_links_waiting=lambda: False,
        _vnf_current_pause=lambda: record, renpy=NS(store=NS(_dismiss_pause=True)))
    ns = load_shim_functions("_vnf_wrap_hyperlink_afm", "_vnf_afm_pause_protected",
                             "_vnf_pause_dismiss_reason", "_vnf_pause_is_timed",
                             namespace=dict(stand_ins))
    ns.update(stand_ins)
    return ns["_vnf_wrap_hyperlink_afm"](None)


def pause(source="bare", hard=False, dismiss_pause=True, resolved_delay=None, predict=False):
    return dict(context=None, source=source, hard=hard, dismiss_pause=dismiss_pause,
                resolved_delay=resolved_delay, predict=predict)


@pytest.mark.parametrize("record", [pause(hard=True), pause(dismiss_pause=False),
                                    pause(source="script", resolved_delay=3.0), pause(predict=True)],
                         ids=["hard", "dismiss_pause_false", "timed", "predicting"])
def test_agent_afm_cannot_end_a_protected_pause(record):
    assert afm_callback(record)() is False


def test_agent_afm_still_ends_an_ordinary_bare_pause_and_dialogue():
    assert afm_callback(pause())() is True
    assert afm_callback(None)() is True


@pytest.mark.parametrize("decision", [True, None])
def test_agent_afm_cannot_end_a_pause_showing_decision_controls(decision):
    callback = afm_callback(pause())
    callback.__globals__["_vnf_pause_has_decision"] = lambda: decision  # None: unknown, holds too
    assert callback() is False
    callback.__globals__["_vnf_pause_has_decision"] = lambda: False
    assert callback() is True


def test_the_players_own_afm_keeps_native_behaviour():
    assert afm_callback(pause(hard=True), auto_advance=False)() is True
    assert afm_callback(pause(hard=True), fast_forward=True)() is True


def text_harness(mode, decision, predict=False):
    now, ended, kind = [100.0], [], ["pause"]
    context = object()
    renpy = NS(game=NS(context=lambda: context, interface=NS(trans_pause=False)),
               store=NS(_last_say_what=None, _dismiss_pause=True),
               config=NS(say_allow_dismiss=None),
               exports=NS(current_interact_type=lambda: kind[0], end_interaction=ended.append))
    ns = load_shim_functions("_vnf_periodic_auto_advance", "_vnf_current_pause",
        "_vnf_pause_dismiss_reason", "_vnf_pause_is_timed", "_vnf_presented_say",
        namespace=dict(
            vnf_player=NS(enabled=True, auto_advance=True, reading_cps=32, text_cps=45,
                          auto_advance_delay=0.3, post_reveal_hold=1.0),
            _vnf_time_module=NS(time=lambda: now[0]), _vnf_time=NS(time=lambda: now[0]),
            _vnf_elapsed_time=lambda: now[0], _vnf_clock=lambda: now[0],
            _vnf_effective_dialogue_advance_mode=lambda: mode,
            _vnf_dialogue_links_waiting=lambda: False,
            _vnf_engine_entry=lambda f, *a: f(*a),
            # The only on-screen thing is a NON-modal map screen with "Go to town" /
            # "Go to forest" Jump buttons, shown before a bare `pause`.
            _vnf_refresh_transform_pause_reasons=lambda *a, **k: False,
            _vnf_note_shim_advance=lambda *a: None, renpy=renpy,
            _vnf_pause_has_decision=lambda: decision[0]))
    ns["_vnf_runtime"]._vnf_auto_advance_active = True
    ns["_vnf_runtime"]._vnf_auto_advance_last_what = None
    ns["_vnf_runtime"].rewind_hold = None
    ns["_vnf_runtime"].say_owner = None
    ns["_vnf_runtime"].pause_scopes = [dict(context=context, source="shim_limit", hard=False,
        dismiss_pause=True, resolved_delay=5.0, paced_delay=5.0)]
    if predict:
        # A predicting bare pause is never paced: prediction ends it.
        ns["_vnf_runtime"].pause_scopes[0].update(source="bare", resolved_delay=None,
                                                   paced_delay=None, predict=True)
    ns["_vnf_interaction_owner"] = lambda: dict(modal=False, called_screen=False, menu=False,
                                                overlay=None, held=False, request=None)
    ns["_vnf_pref_sync_auto_advance"] = lambda: None
    return ns, now, ended



@pytest.mark.parametrize("mode", ["text", "external"])
@pytest.mark.parametrize("decision", [False, True])
def test_periodic_auto_advance_holds_a_pause_with_decision_controls(mode, decision):
    ns, now, ended = text_harness(mode, [decision])
    ns["_vnf_periodic_auto_advance"]()          # first tick seeds the start time
    now[0] += 1.3 if mode == "text" else 0.05
    ns["_vnf_periodic_auto_advance"]()
    assert ended == ([] if decision else [True])


@pytest.mark.parametrize("mode", ["text", "external"])
def test_periodic_auto_advance_leaves_a_predicting_pause_to_the_engine(mode):
    ns, now, ended = text_harness(mode, [False], predict=True)
    ns["_vnf_periodic_auto_advance"]()
    now[0] += 30.0
    ns["_vnf_periodic_auto_advance"]()
    assert ended == []
