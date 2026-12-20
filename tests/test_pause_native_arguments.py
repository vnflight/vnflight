"""The pause wrapper reads its arguments by the running engine's own pause.

Each SDK's actual pause body runs under the shim's pause and interact wrappers.
"""
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


ENGINES = json.loads((Path(__file__).parent / 'fixtures/engine_pause.json').read_text(encoding='utf-8'))
# Optional real SDK files: 6.99.12 is not in the transcribed fixture.
SDK_FILES = {}
if os.environ.get('VNFLIGHT_SDK69912'):
    SDK_FILES['6.99.12'] = Path(os.environ['VNFLIGHT_SDK69912']) / 'exports.py'


def native_source(version):
    if version in ENGINES:
        return ENGINES[version]['source']
    text = SDK_FILES[version].read_text(encoding='utf-8')
    start = text.index('\ndef pause(') + 1
    end = text.index('\ndef ', start)
    return text[start:end]


def setup(version, pause_timeout=None, ending='timer'):
    """The shim's pause and interact wrappers over one SDK's native pause."""
    timers, interactions, predicted = [], [], []
    context = object()
    class Jump(Exception): pass
    class Call(Exception): pass
    interface = NS(trans_pause=False, do_with=lambda *a: None, force_prediction=False)
    engine = NS(config=NS(skipping=None, pause_after_rollback=False, implicit_with_none=False),
        store=NS(_dismiss_pause=True),
        game=NS(context=lambda: context, after_rollback=False, CallException=Call, JumpException=Jump,
                interface=interface),
        exports=NS(roll_forward_info=lambda: None, mode=lambda mode: None,
                   checkpoint=lambda *a, **kw: None, current_interact_type=lambda: 'pause'),
        audio=NS(music=NS(get_delay=lambda value: None)),
        display=NS(interface=interface, behavior=NS(PredictPauseBehavior=lambda: 'predict')),
        ui=NS(saybehavior=lambda **kw: None, add=predicted.append,
              pausebehavior=lambda delay, value, **kw: timers.append((delay, value)) or (delay, value)))
    ns = load_shim_functions('_vnf_pause_wrapper', '_vnf_wrap_interact_rewind_hold',
                             '_vnf_line_awaits_click', '_vnf_current_pause', '_vnf_pause_ends_by_itself',
                             '_vnf_pause_is_timed', '_vnf_pause_dismiss_reason', namespace={
        'renpy': engine, '_vnf_is_renpy6': version.startswith('6.'),
        'vnf_player': NS(enabled=True, fast_forward=False, allow_user_override=True,
                         pause_timeout=pause_timeout, reading_cps=0),
        '_vnf_log': lambda message: None, '_vnf_client': NS(push_event=lambda event: None),
        '_vnf_observe_rollback_resume': lambda: None,
        '_vnf_claim_interact_rewind_hold': lambda: None,
        '_vnf_release_rewind_hold': lambda hold: None,
        '_vnf_presented_say': lambda: None, '_vnf_drawn_game_timer': lambda: False,
        '_VNFPublicCallable': lambda fn, *args: fn,
    })
    native = {'renpy': engine}
    exec(native_source(version), native)
    ns['_vnf_original_pause'] = native['pause']

    def interact(**kwargs):
        # What the shim reports while the pause is shown, then how it ends.
        interactions.append(ns['_vnf_line_awaits_click']())
        if ending == 'prediction':
            # Prediction finishes at 6 s: a paced timer under that fires first
            # with its click result; native prediction ends the pause with False.
            assert interface.force_prediction and predicted
            return timers[-1][1] if timers and timers[-1][0] < 6 else False
        return timers[-1][1] if timers else False
    engine.ui.interact = ns['_vnf_wrap_interact_rewind_hold'](interact)
    return ns, native['pause'], timers, interactions


VERSIONS = sorted(set(ENGINES) | set(SDK_FILES))


@pytest.mark.parametrize('version', VERSIONS)
def test_fifth_positional_argument_is_read_by_the_native_signature(version):
    ns, native, timers, interactions = setup(version)
    fifth = native.__code__.co_varnames[4]
    assert fifth in ('checkpoint', 'predict')
    # renpy.pause(None, None, False, False, True): checkpoint on 6.99 to 7.4,
    # predict from 7.5. Only a predicting pause ends without a click.
    ns['_vnf_pause_wrapper'](None, None, False, False, True)
    assert interactions == [fifth == 'checkpoint']
    assert timers == []


@pytest.mark.parametrize('version', [v for v in VERSIONS if 'predict' in ENGINES.get(v, {}).get('source', '')
                                     .split('\n', 1)[0]])
@pytest.mark.parametrize('style', ['keyword', 'positional'])
def test_predicting_bare_pause_is_never_capped_by_pacing(version, style):
    ns, native, timers, interactions = setup(version, pause_timeout=5.0, ending='prediction')
    args, kwargs = ((None, None, None, False, True), {}) if style == 'positional' else ((), {'predict': True})
    # Native returns False once prediction completes; pacing must not turn
    # that into a click result before prediction is done.
    assert ns['_vnf_pause_wrapper'](*args, **kwargs) is False
    assert timers == []
    assert interactions == [False]  # Ends by itself: not awaiting a click.
    assert ns['_vnf_runtime'].pause_scopes == []


@pytest.mark.parametrize('version', VERSIONS)
def test_bare_pause_without_prediction_is_still_capped(version):
    ns, native, timers, interactions = setup(version, pause_timeout=5.0)
    assert ns['_vnf_pause_wrapper']() is True
    assert timers == [(5.0, True)]
    assert interactions == [False]


def test_passive_panel_pause_charges_new_lines_after_append_and_scroll():
    ns, _, timers, _ = setup("8.5.2", pause_timeout=1.0)
    ns["vnf_player"].reading_cps = 10
    lines = ["h" * 20, "a" * 60, "b" * 30]
    ns["_vnf_passive_overlay_screens"] = {"history"}
    ns["_vnf_get_showing_screens"] = lambda: [("history", lines)]
    ns["_vnf_walk_screen"] = lambda panel, data: data.update(texts=panel)
    pause = ns["_vnf_pause_wrapper"]
    pause()
    lines.append("c" * 40)
    pause()
    del lines[1]
    lines.append("d" * 20)
    pause()
    ns["_vnf_passive_overlay_screens"].clear()
    pause()
    assert [t for t, _ in timers] == [11, 4, 2, 11]


def test_last_terminal_row_before_a_menu_does_not_buy_another_silence_window():
    ns, _, timers, _ = setup("8.5.2", pause_timeout=1.0)
    ns["vnf_player"].reading_cps = 20
    lines = ["history" * 10] * 8
    ns["_vnf_passive_overlay_screens"] = {"history"}
    ns["_vnf_get_showing_screens"] = lambda: [("history", lines)]
    ns["_vnf_walk_screen"] = lambda panel, data: data.update(texts=panel)
    pause = ns["_vnf_pause_wrapper"]
    pause()
    lines.append("final " * 10)
    pause()
    assert timers[0][0] > 20 and 2.9 <= timers[1][0] <= 3
