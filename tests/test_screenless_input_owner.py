"""Native input renderer evidence separates bare UI from lost screen owners."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_legacy_input_event import fixture as event_fixture, native_screens, NativeScreen, Ignore
from test_legacy_transport_workers import fixture as worker_fixture, add_production
from test_modal_reachability import engine

SDK = json.loads((Path(__file__).parent / 'fixtures/engine_input_exports.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('version', list(SDK))
@pytest.mark.parametrize('foreign', [False, True])
def test_actual_sdk_export_and_wrapper_bare_input_resumes_only_after_foreign_modal(version, foreign):
    ns, request, widget, events, calls, _, End = event_fixture(synthetic=False)
    widget.__class__ = type('Input', (type(widget),), {})
    add_production(ns, '_vnf_input_wrapper', '_vnf_has_modal_overlay', '_vnf_find_input_widget')
    r = ns['renpy']
    screens = [('foreign', NativeScreen(modal=True))] if foreign else []
    native_screens(r, screens)
    r.display.core = NS(IgnoreEvent=Ignore)
    r.display.focus = NS(focus_list=[NS(widget=widget)])
    r.display.screen.get_displayable = lambda *args: None
    r.display.screen.get_widget = lambda *args: None
    r.exports.get_screen = lambda name, **kwargs: None
    r.exports.has_screen = lambda name: False
    r.exports.mode = lambda kind: None
    r.exports.roll_forward_info = lambda: None
    r.exports.shown_window = lambda: None
    r.exports.checkpoint = lambda value: None
    r.exports.in_fixed_rollback = lambda: False
    r.config.disable_input, r.config.autosave_on_input = False, False
    r.config.implicit_with_none, r.config.web_input = False, False
    r.game = NS(after_rollback=True)
    r.emscripten = False
    r.easy = NS(split_properties=lambda kwargs, *args: ({}, kwargs))
    r.text = NS(extras=NS(filter_text_tags=lambda text, **kwargs: text))
    built, renderer_markers = [], []
    def bare_input(default, **kwargs):
        built.append(kwargs)
        # The separate native-constructor suite proves this exact capture.
        # This fixture replaces ui.Wrapper with a function, so supply its
        # constructor result explicitly instead of relying on focus fallback.
        ns['_vnf_runtime'].native_input_scope.bare_input_widget = widget
        return widget
    def interact(**kwargs):
        assert kwargs['type'] == 'input'
        draw('Name?')
        assert request.input_delivery['screen'] == 'input'
        renderer_markers.append(request.input_delivery.get('screenless'))
        request.input_delivery.update(accepted=True, input_nonce='once', text='Alexandra')
        event = NS(_vnf_input_nonce='once', _vnf_request_token=request.poll_token)
        if foreign:
            with pytest.raises(Ignore):
                ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
            assert events[-1]['type'] == 'input_blocked'
            assert events[-1]['modal'] == 'foreign'
            assert not calls and not request.input_delivery.get('submitted')
            screens.clear()
        try:
            ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
        except End as result:
            return result.args[0]
        raise AssertionError('Bare input did not return')
    r.ui = NS(window=lambda **kw: None, vbox=lambda: None, text=lambda *a, **kw: None,
        input=bare_input, close=lambda: None, interact=interact)
    sdk = SDK[version]
    assert hashlib.sha256(sdk['source'].encode()).hexdigest() == sdk['source_sha256']
    namespace = dict(renpy=r, basestring=str, has_screen=r.exports.has_screen,
        in_fixed_rollback=lambda: False)
    exec(compile(sdk['source'], sdk['path'], 'exec'), namespace)
    ns['_vnf_original_input'] = namespace['input']
    ns['_vnf_transform_input_prompt'] = lambda prompt, default, screen: prompt
    ns['vnf_player'].debug = False
    ns['_vnf_client'].push_request = lambda *args, **kwargs: 'native-request'
    ns['_vnf_client'].cancel_request_retry = lambda request_id: None
    def activate(request_id, scope=None):
        request.request_id, request.poll_scope = request_id, scope
        request.input_delivery = {}
    ns['_vnf_set_active_input_request'] = activate
    from native_input_helpers import install_prompt_draw
    draw = install_prompt_draw(ns)
    r.display.behavior.Input = type(widget)
    r.exports.has_screen = lambda name: False
    request.request_id = None
    assert ns['_vnf_input_wrapper']('Name?', length=4) == 'Alex'
    assert renderer_markers == [True]
    assert len(built) == 1 and calls == ['Alex']
    outcomes = [event for event in events if event['type'] == 'input_resolved']
    assert len(outcomes) == 1 and outcomes[0]['success'] is True
    assert outcomes[0]['resolved_by'] == 'external' and outcomes[0]['input_nonce'] == 'once'
    assert request.request_id is None


@pytest.mark.parametrize('query', ['defined', 'unknown', 'custom_missing'])
def test_only_confirmed_default_bare_renderer_gets_screenless_authority(query):
    ns, activate, clock, events, *_ = worker_fixture('input')
    add_production(ns, '_vnf_input_wrapper', '_vnf_has_modal_overlay')
    ns['renpy'].text = NS(extras=NS(filter_text_tags=lambda text, **kwargs: text))
    ns['_vnf_transform_input_prompt'] = lambda prompt, default, screen: prompt
    ns['_vnf_client'].push_request = lambda *args, **kwargs: 'native-request'
    ns['_vnf_client'].push_event_sync = events.append
    def has_screen(name):
        if query == 'unknown':
            raise RuntimeError('definition query unavailable')
        return query == 'defined'
    ns['renpy'].exports.has_screen = has_screen
    ns['renpy'].exports.get_screen = lambda *args, **kwargs: None
    ns['renpy'].config = NS(layers=['screens'], top_layers=[])
    ns['renpy'].exports.scene_lists = lambda: NS(layers={'screens': []})
    screen = 'custom' if query == 'custom_missing' else 'input'
    def native(*args, **kwargs):
        assert kwargs == {'screen': screen, 'show__layer': 'overlay'}
        delivery = ns['_vnf_runtime'].native_input_scope.input_delivery
        assert delivery['screen_layer'] == 'overlay'
        assert 'screenless' not in delivery
        assert ns['_vnf_has_modal_overlay'](input_screen=screen, strict=True) == '<input screen unavailable>'
        return None
    ns['_vnf_original_input'] = native
    assert ns['_vnf_input_wrapper']('Name?', screen=screen, show__layer='overlay') is None
    assert not [e for e in events if e['type'] == 'input_resolved']
    assert ns['_vnf_runtime'].native_input_scope is None


@pytest.mark.parametrize('base', [Exception, BaseException])
def test_renderer_query_control_unwind_keeps_native_request_cleanup(base):
    ns, activate, clock, events, *_ = worker_fixture('input')
    add_production(ns, '_vnf_input_wrapper')
    class EngineControl(base):
        pass
    ns['_VNF_CONTROL_EXCEPTIONS'] = (EngineControl,)
    ns['renpy'].text = NS(extras=NS(filter_text_tags=lambda text, **kwargs: text))
    ns['_vnf_transform_input_prompt'] = lambda prompt, default, screen: prompt
    ns['_vnf_client'].push_request = lambda *args, **kwargs: 'native-request'
    ns['_vnf_client'].push_event_sync = events.append
    ns['renpy'].exports.has_screen = lambda name: (_ for _ in ()).throw(EngineControl())
    ns['_vnf_original_input'] = lambda *a, **kw: pytest.fail('native input should not start')
    with pytest.raises(EngineControl):
        ns['_vnf_input_wrapper']('Name?')
    outcomes = [event for event in events if event['type'] == 'input_resolved']
    assert outcomes == []  # No request existed before native prompt rendering.
    assert ns['_vnf_request'].request_id is None
    assert ns['_vnf_runtime'].native_input_scope is None


@pytest.mark.parametrize('boundary', ['same_scope', 'successor'])
def test_renderer_evidence_survives_only_same_native_scope_rearm(boundary):
    ns, activate, clock, events, *_ = worker_fixture('input')
    scope, _ = activate('same')
    request = ns['_vnf_request']
    request.input_delivery.update(screen='input', screenless=True, screen_layer='overlay')
    scope.input_delivery = request.input_delivery
    if boundary == 'same_scope':
        saved = ns['_vnf_capture_request_poll_boundary']()
        ns['_vnf_runtime'].timeline_serial += 1
        ns['_vnf_runtime'].command_poll_epoch = object()
        ns['_vnf_rearm_request_poll_boundary'](saved)
        assert request.input_delivery == {'screen': 'input', 'screenless': True, 'screen_layer': 'overlay'}
    else:
        activate('same')
        assert request.input_delivery == {}


@pytest.mark.parametrize('wrapped', [False, True])
def test_named_input_uses_explicit_layer_and_native_snapshot_root(wrapped):
    e = engine()
    e.add('background', modal=True)
    own = e.add('alias', layer='overlay', modal=True)
    own.screen_name = ('custom_input',)
    # Real get_screen returns a ScreenDisplayable; scene lists may wrap it.
    if wrapped:
        e.layers['overlay'][0].displayable = NS(child=own)
    calls = []
    def get_screen(name, layer=None):
        calls.append((name, layer))
        return own if layer == 'overlay' else None
    e.ns['renpy'].exports.get_screen = get_screen
    request = e.ns['_vnf_request']
    request.is_input = True
    request.input_delivery = {'screen': 'custom_input', 'screen_layer': 'overlay'}
    assert e.ns['_vnf_has_modal_overlay'](input_screen='custom_input', strict=True) is None
    assert calls[-1] == ('custom_input', 'overlay')
    # Snapshot name evidence still finds its exact root if declared-name lookup misses.
    e.ns['renpy'].exports.get_screen = lambda *args, **kwargs: None
    assert e.ns['_vnf_has_modal_overlay'](input_screen='custom_input', strict=True) is None
    e.add('foreign', layer='top', modal=True)
    assert e.ns['_vnf_has_modal_overlay'](input_screen='custom_input', strict=True) == 'foreign'
    e.layers['top'].clear()
    e.layers['overlay'].clear()
    assert e.ns['_vnf_has_modal_overlay'](input_screen='custom_input', strict=True) == '<input screen unavailable>'


def test_same_named_screen_elsewhere_or_ambiguous_owner_is_not_a_fallback():
    e = engine()
    own = e.add('alias', layer='overlay')
    own.screen_name = ('input',)
    request = e.ns['_vnf_request']
    request.is_input = True
    request.input_delivery = {'screen': 'input'}
    e.ns['renpy'].exports.get_screen = lambda *args, **kwargs: None
    assert e.ns['_vnf_has_modal_overlay'](input_screen='input', strict=True) == '<input screen unavailable>'
    request.input_delivery['screen_layer'] = 'overlay'
    assert e.ns['_vnf_has_modal_overlay'](input_screen='input', strict=True) is None
    other = e.add('other_alias', layer='overlay')
    other.screen_name = ('input',)
    assert e.ns['_vnf_has_modal_overlay'](input_screen='input', strict=True) == '<input screen unavailable>'


@settings(max_examples=30, deadline=None)
@given(st.lists(st.booleans(), max_size=5), st.booleans(), st.booleans())
def test_screenless_permission_does_not_exempt_modals_or_leak_to_other_requests(modals, bare, synthetic):
    e = engine()
    for i, modal in enumerate(modals):
        e.add('panel' + str(i), modal=modal)
    request = e.ns['_vnf_request']
    request.is_input = True
    request.input_delivery = {'screen': 'input', 'screenless': bare}
    e.ns['_vnf_runtime']._vnf_synthetic_input_req = 'synthetic' if synthetic else None
    expected = next(('panel' + str(i) for i in range(len(modals)-1, -1, -1) if modals[i]), None)
    if not bare or synthetic:
        expected = '<input screen unavailable>'
    assert e.ns['_vnf_has_modal_overlay'](input_screen='input', strict=True) == expected
    # Evidence for default input cannot authorize another missing named screen.
    assert e.ns['_vnf_has_modal_overlay'](input_screen='other', strict=True) == '<input screen unavailable>'
