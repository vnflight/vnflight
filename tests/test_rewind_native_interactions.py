"""Native entry-point semantics with real SDK methods and shim ownership."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_shim_static import load_shim_functions


ENGINES = json.loads((Path(__file__).parent / 'fixtures/engine_rewind_callbacks.json').read_text())['engines']


def engine_method(engine, name, renpy, **globals):
    namespace = dict(renpy=renpy, **globals)
    exec('from __future__ import annotations\n' + '\n'.join(engine['methods'][name]['code']), namespace)
    return namespace[name]


def session():
    context = NS(info=NS())
    game = NS(context=lambda: context, after_rollback=False,
              log=NS(rolled_forward=False), interface=NS(suppress_transition=False))
    renpy = NS(game=game, config=NS(skipping=None), exports=NS(in_fixed_rollback=lambda: False))
    events = []
    ns = load_shim_functions('_vnf_wrap_interact_rewind_hold', '_vnf_wrap_roll_forward_core',
        '_vnf_rollback_wrapper', '_vnf_observe_rollback_resume', '_vnf_finish_rollback_resume',
        namespace={'renpy': renpy, 'vnf_player': NS(enabled=True), '_vnf_is_renpy6': False,
                   '_vnf_sys_mod': NS(modules={}, _vnf_rollback_pending=[False]),
                   '_vnf_rollback_resume_seen': [False], '_vnf_time': NS(time=lambda: 1),
                   '_vnf_mouse': NS(sync=lambda: None),
                   '_vnf_client': NS(push_event_sync=events.append),
                   '_vnf_commit_pending_menu_caption': lambda: None,
                   '_vnf_baseline_nvl_capture_state': lambda: None,
                   '_vnf_reset_overlay_instance_generations': lambda: None})
    ns['_vnf_pref_sync_auto_advance'] = lambda: None
    ns['_vnf_cancel_unexecuted_native_actions'] = lambda reason: events.append({'cancel': reason})
    ns['_vnf_reset_timeline_state'] = lambda reason: None
    return ns, renpy, context, events


@pytest.mark.parametrize('engine', ENGINES, ids=lambda e: e['version'])
@settings(max_examples=30, deadline=None)
@given(kind=st.sampled_from(['screen', 'pause']), late=st.booleans(),
       outcome=st.sampled_from(['return', 'jump', 'failed']), replace=st.booleans(),
       value=st.one_of(st.none(), st.booleans(), st.integers(-3, 3)))
def test_real_interact_returns_release_only_its_hold(engine, kind, late, outcome, replace, value):
    ns, renpy, context, events = session()
    rt = ns['_vnf_runtime']
    original_hold = dict(context=context, claimed=False)
    rt.rewind_hold = None if late else original_hold
    replacement = dict(context=context, claimed=True)
    class Jump(BaseException):
        pass

    def interface_interact(**kwargs):
        nonlocal original_hold
        if late:
            # Engine interaction callback/watcher discovers the rollback here.
            ns['_vnf_finish_rollback_resume']()
            original_hold = rt.rewind_hold
        assert rt.rewind_hold is original_hold and original_hold['claimed']
        # An unrelated HUD side effect or a failed click leaves the native
        # interaction running and must not release its pacing hold.
        ns['_vnf_claim_interact_rewind_hold']()
        assert rt.rewind_hold is original_hold
        if replace:
            rt.rewind_hold = replacement
        if outcome == 'jump':
            raise Jump()
        if outcome == 'failed':
            raise ValueError('interaction failed')
        return value

    renpy.game.interface.interact = interface_interact
    real_interact = engine_method(engine, 'interact', renpy, stack=[None], at_stack=[])
    wrapped = ns['_vnf_wrap_interact_rewind_hold'](real_interact)
    if outcome == 'return':
        assert wrapped(type=kind, mouse='default') == value
    else:
        with pytest.raises(Jump if outcome == 'jump' else ValueError):
            wrapped(type=kind, mouse='default')
    assert rt.rewind_interact_scope is None
    if replace:
        assert rt.rewind_hold is replacement and replacement['claimed']
    elif outcome == 'return':
        assert rt.rewind_hold is None
    else:
        assert rt.rewind_hold is original_hold and not original_hold['claimed']


@pytest.mark.parametrize('engine', ENGINES, ids=lambda e: e['version'])
@pytest.mark.parametrize('value', [None, False, 0, True, 'choice'])
def test_real_native_rollforward_does_not_create_rollback_boundary(engine, value):
    ns, renpy, context, events = session()
    rt = ns['_vnf_runtime']
    original = engine_method(engine, 'roll_forward_core', renpy, roll_forward_info=lambda: value)
    wrapped = ns['_vnf_wrap_roll_forward_core'](original)
    assert wrapped() == value
    assert rt.rollforward_resume_pending is (value is not None)
    # RollbackLog.begin clears this before the next statement's wrapper;
    # after_rollback remains true until that interaction is assembled.
    renpy.game.log.rolled_forward = False
    ns['_vnf_observe_rollback_resume']()
    ns['_vnf_observe_rollback_resume']()
    assert events == []
    assert not rt.rollforward_resume_pending
    renpy.game.after_rollback = False
    ns['_vnf_observe_rollback_resume']()
    renpy.game.RestartContext = type('RestartContext', (BaseException,), {})
    def rollback():
        renpy.game.after_rollback = True
        raise renpy.game.RestartContext()
    ns['_vnf_original_rollback'] = rollback
    with pytest.raises(renpy.game.RestartContext):
        ns['_vnf_rollback_wrapper']()
    ns['_vnf_observe_rollback_resume']()
    ns['_vnf_observe_rollback_resume']()
    assert len([e for e in events if e.get('reason') == 'rollback']) == 1


@pytest.mark.parametrize('outcome', ['none', 'exception'])
def test_failed_native_forward_cannot_leave_intent(outcome):
    ns, renpy, context, events = session()
    ns['_vnf_runtime'].rollforward_resume_pending = True
    def original(*args, **kwargs):
        if outcome == 'exception':
            raise ValueError('no forward')
    wrapped = ns['_vnf_wrap_roll_forward_core'](original)
    if outcome == 'exception':
        with pytest.raises(ValueError):
            wrapped()
    else:
        assert wrapped() is None
    assert not ns['_vnf_runtime'].rollforward_resume_pending


def test_real_rollback_supersedes_unconsumed_forward_marker():
    ns, renpy, context, events = session()
    ns['_vnf_runtime'].rollforward_resume_pending = True
    def rollback():
        renpy.game.after_rollback = True
        raise renpy.game.RestartContext()
    renpy.game.RestartContext = type('RestartContext', (BaseException,), {})
    ns['_vnf_original_rollback'] = rollback
    with pytest.raises(BaseException):
        ns['_vnf_rollback_wrapper']()
    assert not ns['_vnf_runtime'].rollforward_resume_pending
    ns['_vnf_observe_rollback_resume']()
    assert [e for e in events if e.get('reason') == 'rollback']


def test_sdk_rollback_request_clears_forward_intent_before_engine_sets_resume_flag():
    ns, renpy, context, events = session()
    record = json.loads((Path(__file__).parent / 'fixtures/engine_rollback_exception.json').read_text())
    engine = {'renpy': renpy}
    exec('from __future__ import annotations\n' + '\n'.join(record['code']), engine)
    native_type = engine['RollbackException']
    requested = native_type(1)
    ns['_vnf_sys_mod'] = NS(modules={'renpy.rollback': NS(RollbackException=native_type)},
                          _vnf_rollback_pending=[False])
    ns['_vnf_runtime'].rollforward_resume_pending = True

    def rollback():
        raise requested

    ns['_vnf_original_rollback'] = rollback
    with pytest.raises(native_type) as caught:
        ns['_vnf_rollback_wrapper']()
    assert caught.value is requested
    assert not renpy.game.after_rollback
    assert not ns['_vnf_runtime'].rollforward_resume_pending
    assert not events  # Only the engine's actual resume may publish the marker.

    def rollback_core(*args, **kwargs):
        renpy.game.after_rollback = kwargs['abnormal']

    renpy.game.log.rollback_core = rollback_core
    requested.perform_rollback()
    ns['_vnf_observe_rollback_resume']()
    assert len([e for e in events if e.get('reason') == 'rollback']) == 1


def test_game_exception_with_rollback_name_does_not_claim_native_rollback():
    ns, renpy, context, events = session()
    native_type = type('RollbackException', (BaseException,), {})
    game_error = type('RollbackException', (Exception,), {})()
    ns['_vnf_sys_mod'] = NS(modules={'renpy.rollback': NS(RollbackException=native_type)})
    ns['_vnf_runtime'].rollforward_resume_pending = True

    def rollback():
        raise game_error

    ns['_vnf_original_rollback'] = rollback
    with pytest.raises(type(game_error)) as caught:
        ns['_vnf_rollback_wrapper']()
    assert caught.value is game_error
    assert ns['_vnf_runtime'].rollforward_resume_pending
    assert not events


@pytest.mark.parametrize('name', ['_vnf_wrap_interact_rewind_hold', '_vnf_wrap_roll_forward_core'])
def test_disabled_wrappers_preserve_arguments_and_all_runtime_state(name):
    ns, renpy, context, events = session()
    ns['vnf_player'].enabled = False
    rt = ns['_vnf_runtime']
    hold = rt.rewind_hold = dict(context=context, claimed=False)
    owner = rt.rewind_interact_scope = object()
    rt.rollforward_resume_pending = True
    calls = []
    def original(*args, **kwargs):
        calls.append((args, kwargs))
        return 'native'
    assert ns[name](original)(False, 'extra', type='screen', value=0) == 'native'
    assert calls == [((False, 'extra'), {'type': 'screen', 'value': 0})]
    assert rt.rewind_hold is hold and rt.rewind_interact_scope is owner
    assert rt.rollforward_resume_pending is True and not events


def test_nested_context_and_nonstory_interact_cannot_claim_parent_hold():
    ns, renpy, context, events = session()
    rt = ns['_vnf_runtime']
    hold = rt.rewind_hold = dict(context=context, claimed=False)
    wrapped = ns['_vnf_wrap_interact_rewind_hold'](lambda *a, **kw: True)
    wrapped(type='transition')
    assert rt.rewind_hold is hold and not hold['claimed']
    renpy.game.context = lambda: object()
    wrapped(type='screen')
    assert rt.rewind_hold is hold and not hold['claimed']
