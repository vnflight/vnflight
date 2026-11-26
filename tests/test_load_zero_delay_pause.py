"""A pause the engine ends after one frame is not the restored surface.

6.99.12 renpy.pause sets delay = 0 after a rollback or load with no
roll-forward value (renpy/exports.py:1262), a bare pause included, so after a
load onto an untimed pause the engine draws one frame and ends it. The load
reply certified that frame ("held for decision controls") and the next line
arrived milliseconds later (native prompt_body hud_pause). 7.x/8.x zero only a
timed pause's delay there; their bare pause keeps waiting.
"""
import ast
import functools
import types

import pytest

from test_held_line_evidence import PAUSE, _shim
from test_shim_static import load_shim_functions, parse_shim_python


def _timed(record):
    ns = load_shim_functions('_vnf_pause_is_timed', '_vnf_pause_ends_by_itself')
    return ns['_vnf_pause_is_timed'](record), ns['_vnf_pause_ends_by_itself'](record)


def test_engine_zero_delay_ends_a_bare_pause_by_itself():
    # 6.99.12 after a load: the engine's own ui.pausebehavior(0).
    assert _timed(dict(PAUSE, resolved_delay=0, engine_delay=0)) == (True, True)
    # 7.x/8.x after a load, and any live bare pause: no engine timer.
    assert _timed(dict(PAUSE)) == (False, False)
    # A timed pause is timed either way.
    assert _timed(dict(PAUSE, source='script', resolved_delay=2.0, engine_delay=2.0)) == (True, True)


def test_a_restored_6_99_pause_is_not_a_line_awaiting_a_click():
    ns, _ = _shim(interact_type='pause', pause=dict(PAUSE, resolved_delay=0, engine_delay=0))
    assert ns['_vnf_line_awaits_click']() is False
    ns, _ = _shim(interact_type='pause', pause=dict(PAUSE))  # 7.x/8.x restored bare pause
    assert ns['_vnf_line_awaits_click']() is True


def test_only_the_engines_pausebehavior_records_its_delay():
    context = object()
    record = dict(PAUSE, context=context)
    ns = load_shim_functions('_vnf_observe_pausebehavior', '_vnf_current_pause', namespace=dict(
        renpy=types.SimpleNamespace(game=types.SimpleNamespace(context=lambda: context)),
        _vnf_runtime=types.SimpleNamespace(pause_scopes=[record])))
    ns['_vnf_observe_pausebehavior'](0, False)
    assert record['engine_delay'] == 0 and record['resolved_delay'] == 0
    # The shim's own paced timer is not the engine's delay.
    wrap = next(node for node in ast.walk(parse_shim_python())
                if isinstance(node, ast.FunctionDef) and node.name == '_vnf_wrap_interact_rewind_hold')
    source = ast.unparse(wrap)
    assert 'building_paced' in source
    record['building_paced'] = True
    ns['_vnf_observe_pausebehavior'](5.0, True)
    assert record['engine_delay'] == 0 and record['resolved_delay'] == 5.0


def _ready(pause):
    context = object()
    scopes = [dict(pause, context=context)] if pause else []
    ns = load_shim_functions('_vnf_restore_capture_ready', '_vnf_current_pause', namespace=dict(
        renpy=types.SimpleNamespace(game=types.SimpleNamespace(context=lambda: context)),
        _vnf_runtime=types.SimpleNamespace(pause_scopes=scopes),
        _vnf_deferred_choice=[None], _vnf_request=types.SimpleNamespace(request_id=None)))
    snapshot = dict(game_state=dict(interactions=[]))
    return ns['_vnf_restore_capture_ready'](dict(pending_request=None), snapshot)


def test_restore_readiness_waits_past_a_frame_the_engine_is_leaving():
    assert _ready(dict(PAUSE, resolved_delay=0, engine_delay=0)) is None
    assert _ready(dict(PAUSE)) == dict(pending_request=None)  # 7.x/8.x: the pause is the surface
    assert _ready(None) == dict(pending_request=None)


# Python 2 (6.99/7.x): an .rpy string literal is unicode; a function's
# __name__ refuses it. No wrapper may fall back to a literal name.

def test_no_wrapper_name_falls_back_to_a_literal():
    offending = []
    for node in ast.walk(parse_shim_python()):
        if not (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Attribute) and t.attr == '__name__' for t in node.targets)):
            continue
        value = node.value
        literal = isinstance(value, ast.Constant) or (
            isinstance(value, ast.Call) and getattr(value.func, 'id', None) == 'getattr'
            and len(value.args) == 3 and isinstance(value.args[2], ast.Constant))
        if literal:
            offending.append(node.lineno)
    assert offending == []


def test_a_nameless_callback_keeps_the_wrappers_own_name():
    ns = load_shim_functions('_vnf_guard_hook')
    assert ns['_vnf_guard_hook'](len).__name__ == 'len'
    assert ns['_vnf_guard_hook'](functools.partial(len)).__name__ == '_vnf_guarded'


# The engine zero delay is a one-frame fact.

def _engine_zero(frame_before):
    return dict(PAUSE, resolved_delay=0, engine_delay=0, engine_delay_prior_frame=frame_before)


def _zero_ns(record, frame, clock=None):
    context = object()
    record['context'] = context
    runtime = types.SimpleNamespace(pause_scopes=[record], key_event_frame=frame)
    clock = clock if clock is not None else [0.0]
    ns = load_shim_functions('_vnf_restore_capture_ready', '_vnf_current_pause', '_vnf_pause_is_timed',
                             '_vnf_pause_awaited_kinds', namespace=dict(
        renpy=types.SimpleNamespace(game=types.SimpleNamespace(context=lambda: context)),
        _vnf_runtime=runtime, _vnf_deferred_choice=[None], _vnf_request=types.SimpleNamespace(request_id=None)))
    ns['_vnf_clock'] = lambda: clock[0]
    return ns, runtime


def _capture(ns):
    return ns['_vnf_restore_capture_ready'](dict(pending_request=None), dict(game_state=dict(interactions=[])))


def test_a_modal_held_zero_delay_pause_certifies_on_a_still_frame():
    # 6.99.12: a modal HUD blocks the transient layer's zero-delay timer
    # (screen.py IgnoreLayers); 7.x/8.x: config.modal_blocks_pause. Nothing
    # schedules another draw, so the periodic scrapes see one frame only.
    before, first = ('frame', 0), ('frame', 1)
    clock = [10.0]
    record = _engine_zero(before)
    ns, runtime = _zero_ns(record, before, clock)
    assert ns['_vnf_pause_is_timed'](record)  # not drawn yet
    runtime.key_event_frame = first
    assert _capture(ns) is None  # the frame the engine may be leaving
    clock[0] += 0.05
    assert _capture(ns) is None and ns['_vnf_pause_is_timed'](record)  # an event-loop pass later
    clock[0] += 0.1
    assert _capture(ns) == dict(pending_request=None)  # still current: held
    assert not ns['_vnf_pause_is_timed'](record)
    assert record['engine_delay_held'] is True
    assert ns['_vnf_pause_awaited_kinds']() != ()  # an ordinary bare pause again


def test_a_later_drawn_frame_also_proves_the_hold():
    before, first, second = ('frame', 0), ('frame', 1), ('frame', 2)
    record = _engine_zero(before)
    ns, runtime = _zero_ns(record, first)
    assert _capture(ns) is None
    runtime.key_event_frame = second
    assert _capture(ns) == dict(pending_request=None)
    assert record['engine_delay_held'] is True


def test_the_first_frame_is_not_counted_twice():
    first = ('frame', 1)
    record = _engine_zero(None)
    ns, runtime = _zero_ns(record, first)
    assert _capture(ns) is None and _capture(ns) is None  # same frame, re-scraped


def test_a_held_bare_pause_is_unchanged():
    ns, runtime = _zero_ns(dict(PAUSE), ('frame', 1))
    assert _capture(ns) == dict(pending_request=None)
    assert not ns['_vnf_pause_is_timed'](runtime.pause_scopes[0])


def test_7x_8x_interact_pause_keyword_records_the_engine_delay():
    # 7.4.11-8.5.2 renpy.pause passes pause=delay to ui.interact; core builds
    # the PauseBehavior itself (core.py), so no ui.pausebehavior call is seen.
    # With config.pause_after_rollback a timed pause after a load gets 0.
    runtime, records = types.SimpleNamespace(key_event_frame=('frame', 0)), []
    ns = load_shim_functions('_vnf_pause_wrapper', '_vnf_wrap_interact_rewind_hold',
        '_vnf_observe_pausebehavior', '_vnf_pause_is_timed', '_vnf_restore_capture_ready', namespace={
        '_vnf_runtime': runtime, '_vnf_is_renpy6': False,
        'renpy': types.SimpleNamespace(store=types.SimpleNamespace(_dismiss_pause=True),
                                       game=types.SimpleNamespace(context=lambda: None)),
        'vnf_player': types.SimpleNamespace(enabled=True, fast_forward=False,
                                            allow_user_override=True, pause_timeout=None),
        '_vnf_log': lambda message: None, '_vnf_client': types.SimpleNamespace(push_event=lambda event: None),
        '_vnf_observe_rollback_resume': lambda: None, '_vnf_claim_interact_rewind_hold': lambda: None,
        '_vnf_release_rewind_hold': lambda hold: None, '_VNFPublicCallable': lambda callback, *args: callback,
        '_vnf_deferred_choice': [None], '_vnf_request': types.SimpleNamespace(request_id=None)})

    def interact(**kwargs):
        record = ns['_vnf_current_pause']()
        records.append(dict(record))
        runtime.key_event_frame = ('frame', 1)  # its first drawn frame
        records.append(_capture(ns))
        return False
    native_interact = ns['_vnf_wrap_interact_rewind_hold'](interact)
    ns['_vnf_original_pause'] = lambda delay=None, music=None: native_interact(type='pause', pause=0)
    assert ns['_vnf_pause_wrapper'](2.0) is False
    assert records[0]['engine_delay'] == 0 and records[0]['resolved_delay'] == 0
    assert records[1] is None  # the frame it leaves is not the restored surface


# On 6.99.12 a load zeroes a scripted or music-timed hard pause too
# (exports.py:1262). Once a modal is seen holding it, the observed hold
# outranks the original timer kind: advance points at the screen controls.

@pytest.mark.parametrize("source", ["bare", "script", "music"])
def test_advance_points_to_controls_when_a_modal_keeps_the_restored_pause_open(source):
    before, first, second = object(), object(), object()
    record = dict(_engine_zero(before), source=source, hard=True)
    ns, runtime = _zero_ns(record, first)
    assert _capture(ns) is None
    runtime.key_event_frame = second
    assert _capture(ns) == {"pending_request": None}
    assert record["engine_delay_held"]
    assert not ns["_vnf_pause_is_timed"](record)

    ns["renpy"].store = types.SimpleNamespace(_dismiss_pause=True)
    flow = load_shim_functions(
        "_vnf_flow_command_refusal", "_vnf_pause_dismiss_reason",
        namespace=dict(ns, _vnf_flow_rules={"advance": ("dismiss_pause",)}, _vnf_refusal=dict),
    )
    result = flow["_vnf_flow_command_refusal"]("advance", {})
    assert result["reason"] == "hard_pause"
    assert "use one of them" in result["error"], result["error"]


def test_an_ordinary_timed_pause_keeps_its_timer_kind():
    ns, _ = _zero_ns(dict(PAUSE, source='script', resolved_delay=2.0, engine_delay=2.0), ('frame', 1))
    assert ns['_vnf_pause_is_timed'](ns['_vnf_current_pause']())
