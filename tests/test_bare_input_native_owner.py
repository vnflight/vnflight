"""A bare SDK input owns its constructor result, not any marked-event receiver."""
from types import SimpleNamespace as NS
import sys

import pytest

from test_legacy_input_event import fixture, Ignore
from test_legacy_transport_workers import add_production
from test_legacy_transport_workers import fixture as worker_fixture
from test_end_to_end_regressions import _Input


def setup():
    ns, request, _, events, calls, _, End = fixture(synthetic=False)
    add_production(ns, '_vnf_call_native_input', '_vnf_find_input_widget')
    ns['_vnf_is_renpy6'] = True
    ns['_vnf_sys_mod'] = sys
    context = NS(current=object())
    r = ns['renpy']
    r.game = NS(context=lambda: context)
    r.display.focus = NS(focus_list=[])
    r.display.screen = NS(get_displayable=lambda *a: None, get_widget=lambda *a: None)
    class Input(_Input): pass
    class Wrapper:
        function = Input
        def __call__(self, *args, **kwargs): return self.function(*args, **kwargs)
    ui_input = Wrapper()
    ns['_vnf_runtime'].bare_input_wrapper_code = Wrapper.__call__.__code__
    r.ui = NS(Wrapper=Wrapper, input=ui_input)
    r.display.behavior = NS(Input=Input)
    request.input_delivery.update(screen='input', screenless=True)
    scope = NS(request_id=request.request_id, input_delivery=request.input_delivery,
               poll_context=context, poll_location=context.current, finished=False,
               input_timeline=ns['_vnf_runtime'].timeline_serial)
    ns['_vnf_runtime'].native_input_scope = scope
    request.poll_scope = scope
    event = NS(_vnf_input_nonce='once', _vnf_request_token=request.poll_token)
    return NS(ns=ns, r=r, request=request, scope=scope, event=event,
              events=events, calls=calls, End=End, Input=Input, wrapper=ui_input)


@pytest.mark.parametrize('modal', [False, True])
def test_empty_focus_list_bare_input_resolves_only_its_scope_and_after_modal(modal):
    p = setup()
    received = []
    def original(*args, **kwargs):
        received.append((args, kwargs))
        widget = p.r.ui.input(length=4)
        assert p.wrapper.function is p.Input  # Already restored before events.
        assert p.ns['_vnf_find_input_widget']() is widget
        assert p.r.display.focus.focus_list == []
        unrelated = p.Input()
        assert p.ns['_vnf_6x_input_event'](unrelated, p.event, 0, 0, 0) is None
        assert not p.calls
        if modal:
            p.ns['_vnf_has_modal_overlay'] = lambda *a: 'cover'
            with pytest.raises(Ignore): p.ns['_vnf_6x_input_event'](widget, p.event, 0, 0, 0)
            assert not p.calls and not p.request.input_delivery.get('submitted')
            assert p.events[-1]['type'] == 'input_blocked'
            p.ns['_vnf_has_modal_overlay'] = lambda *a: None
        try:
            p.ns['_vnf_6x_input_event'](widget, p.event, 0, 0, 0)
        except p.End as result:
            return result.args[0]
        raise AssertionError('Native return never happened')
    p.ns['_vnf_original_input'] = original
    p.ns['_vnf_runtime'].bare_input_function = original
    p.ns['_vnf_runtime'].bare_input_code = original.__code__
    assert p.ns['_vnf_call_native_input'](p.scope, ('Prompt',), {'length': 4}) == 'Alex'
    assert received == [(('Prompt',), {'length': 4})]
    assert p.calls == ['Alex'] and p.request.input_delivery['submitted']
    assert p.wrapper.function is p.Input


@pytest.mark.parametrize('boundary', ['context', 'finished', 'request', 'not_input', 'renderer', 'scope', 'nonce', 'token'])
def test_captured_widget_cannot_resolve_replacement_or_stale_event(boundary):
    p = setup()
    def original(): return p.r.ui.input(length=4)
    p.ns['_vnf_original_input'] = original
    p.ns['_vnf_runtime'].bare_input_function = original
    p.ns['_vnf_runtime'].bare_input_code = original.__code__
    widget = p.ns['_vnf_call_native_input'](p.scope, (), {})
    if boundary == 'context': p.r.game.context = lambda: object()
    elif boundary == 'finished': p.scope.finished = True
    elif boundary == 'request': p.request.request_id = 'new'
    elif boundary == 'not_input': p.request.is_input = False
    elif boundary == 'renderer': p.request.input_delivery['screenless'] = False
    elif boundary == 'scope': p.request.poll_scope = NS()
    elif boundary == 'nonce': p.event._vnf_input_nonce = 'old'
    elif boundary == 'token': p.event._vnf_request_token = object()
    try:
        assert p.ns['_vnf_6x_input_event'](widget, p.event, 0, 0, 0) is None
    except Ignore:
        pass
    assert not p.calls and not p.events
    assert not p.request.input_delivery.get('submitted')


@pytest.mark.parametrize('path', ['unused', 'exception', 'constructor_exception', 'replacement'])
def test_constructor_hook_is_restored_without_clobbering_a_foreign_replacement(path):
    p = setup()
    replacement = lambda **kw: p.Input(**kw)
    def original():
        if path == 'exception': raise ValueError('before construction')
        if path == 'constructor_exception': return p.r.ui.input(unknown_argument=True)
        if path == 'replacement': p.wrapper.function = replacement
        return 'unchanged return'
    p.ns['_vnf_original_input'] = original
    p.ns['_vnf_runtime'].bare_input_function = original
    p.ns['_vnf_runtime'].bare_input_code = original.__code__
    if path.endswith('exception'):
        with pytest.raises((ValueError, TypeError)): p.ns['_vnf_call_native_input'](p.scope, (), {})
    else:
        assert p.ns['_vnf_call_native_input'](p.scope, (), {}) == 'unchanged return'
    assert p.wrapper.function is (replacement if path == 'replacement' else p.Input)


@pytest.mark.parametrize('renderer', ['named', 'custom_wrapper', 'custom_constructor'])
def test_other_renderers_are_exact_passthrough_without_capture(renderer):
    p = setup()
    if renderer == 'named': p.scope.input_delivery['screenless'] = False
    elif renderer == 'custom_wrapper': p.r.ui.input = lambda: None
    else: p.wrapper.function = lambda: None
    original_function = getattr(p.r.ui.input, 'function', None)
    def original(*args, **kwargs):
        assert args == ('Prompt',) and kwargs == {'default': 'Ada'}
        assert getattr(p.r.ui.input, 'function', None) is original_function
        return 'original'
    p.ns['_vnf_original_input'] = original
    p.ns['_vnf_runtime'].bare_input_function = original
    p.ns['_vnf_runtime'].bare_input_code = original.__code__
    assert p.ns['_vnf_call_native_input'](p.scope, ('Prompt',), {'default': 'Ada'}) == 'original'
    assert not hasattr(p.scope, 'bare_input_widget')


def test_custom_original_cannot_authorize_an_unrelated_first_widget():
    p = setup()
    built = []
    def sdk_input():
        built.append(p.r.ui.input(length=4))
        return 'SDK result'
    def custom_input():
        built.append(p.r.ui.input(length=20))
        return sdk_input()
    p.ns['_vnf_runtime'].bare_input_function = sdk_input
    p.ns['_vnf_runtime'].bare_input_code = sdk_input.__code__
    p.ns['_vnf_original_input'] = custom_input
    assert p.ns['_vnf_call_native_input'](p.scope, (), {}) == 'SDK result'
    assert len(built) == 2
    assert not hasattr(p.scope, 'bare_input_widget')
    assert p.ns['_vnf_find_input_widget']() is None
    for widget in built:
        assert p.ns['_vnf_6x_input_event'](widget, p.event, 0, 0, 0) is None
    assert not p.calls and not p.events


@pytest.mark.parametrize('boundary', ['rearm_same_scope', 'successor_scope'])
def test_bare_widget_ownership_follows_native_scope_not_reused_wire_id(boundary):
    ns, activate, clock, events, *_ = worker_fixture('input')
    add_production(ns, '_vnf_find_input_widget')
    ns['_vnf_runtime']._vnf_synthetic_input_req = None
    scope, owner = activate('same-id')
    ns['_vnf_runtime'].native_input_scope = scope
    scope.input_timeline = ns['_vnf_runtime'].timeline_serial
    ns['renpy'].exports.current_interact_type = lambda: 'input'
    widget = object()
    scope.bare_input_widget = widget
    ns['_vnf_request'].input_delivery.update(screen='input', screenless=True)
    scope.input_delivery = ns['_vnf_request'].input_delivery
    assert ns['_vnf_find_input_widget']() is widget
    if boundary == 'rearm_same_scope':
        saved = ns['_vnf_capture_request_poll_boundary']()
        ns['_vnf_runtime'].timeline_serial += 1
        ns['_vnf_runtime'].command_poll_epoch = object()
        ns['_vnf_rearm_request_poll_boundary'](saved)
        assert ns['_vnf_find_input_widget']() is widget
    else:
        activate('same-id')
        assert ns['_vnf_find_input_widget']() is None


def test_disabled_public_input_never_installs_constructor_capture():
    p = setup()
    add_production(p.ns, '_vnf_input_wrapper')
    p.ns['vnf_player'].enabled = False
    def original(*args, **kwargs):
        assert p.wrapper.function is p.Input
        assert args == ('Name?',) and kwargs == {'default': 'Ada'}
        return 'native'
    p.ns['_vnf_original_input'] = original
    p.ns['_vnf_runtime'].bare_input_function = original
    p.ns['_vnf_runtime'].bare_input_code = original.__code__
    assert p.ns['_vnf_input_wrapper']('Name?', default='Ada') == 'native'
    assert not hasattr(p.scope, 'bare_input_widget')


def test_sdk_mode_callback_field_is_not_the_native_input_owner():
    p = setup()
    built = []
    def mode_callback():
        built.append(p.r.ui.input(length=20))
        assert not hasattr(p.scope, 'bare_input_widget')
    def original():
        mode_callback()
        built.append(p.r.ui.input(length=4))
        return 'native'
    p.ns['_vnf_original_input'] = original
    p.ns['_vnf_runtime'].bare_input_function = original
    p.ns['_vnf_runtime'].bare_input_code = original.__code__
    assert p.ns['_vnf_call_native_input'](p.scope, (), {}) == 'native'
    assert p.scope.bare_input_widget is built[1]
    assert p.ns['_vnf_find_input_widget']() is built[1]
    assert p.ns['_vnf_6x_input_event'](built[0], p.event, 0, 0, 0) is None
    assert p.wrapper.function is p.Input
    assert not p.calls


def test_mode_callback_replacement_is_not_clobbered_or_authorized():
    p = setup()
    replacement = lambda **kw: p.Input(**kw)
    def mode_callback():
        p.wrapper.function = replacement
    def original():
        mode_callback()
        return p.r.ui.input(length=4)
    p.ns['_vnf_original_input'] = original
    p.ns['_vnf_runtime'].bare_input_function = original
    p.ns['_vnf_runtime'].bare_input_code = original.__code__
    widget = p.ns['_vnf_call_native_input'](p.scope, (), {})
    assert isinstance(widget, p.Input)
    assert not hasattr(p.scope, 'bare_input_widget')
    assert p.wrapper.function is replacement


def test_replaced_wrapper_call_cannot_confer_native_widget_authority():
    p = setup()
    def replaced_call(self, *args, **kwargs):
        return self.function(*args, **kwargs)
    type(p.wrapper).__call__ = replaced_call
    def original():
        return p.r.ui.input(length=4)
    p.ns['_vnf_original_input'] = original
    p.ns['_vnf_runtime'].bare_input_function = original
    p.ns['_vnf_runtime'].bare_input_code = original.__code__
    widget = p.ns['_vnf_call_native_input'](p.scope, (), {})
    assert isinstance(widget, p.Input)
    assert not hasattr(p.scope, 'bare_input_widget')
    assert p.wrapper.function is p.Input
