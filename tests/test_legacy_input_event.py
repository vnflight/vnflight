"""Ren'Py 6 input resolves in the event loop, before its request is retired."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from test_end_to_end_regressions import _Input
from native_screen_context import install_native_screen_context


class NativeScreen(NS):
    """SDK6 ScreenDisplayable fields used by actual input reachability."""

    def __init__(self, **fields):
        # SDK6 ScreenDisplayable.screen is a Screen definition; only the
        # definition's optional sensitive feature is absent on this engine.
        fields.setdefault('screen', NS())
        super().__init__(**fields)


def native_screens(renpy, screens):
    renpy.config = NS(layers=['screens'], top_layers=[])
    renpy.display = getattr(renpy, 'display', NS())
    renpy.display.screen = NS(ScreenDisplayable=NativeScreen, OLD=4, HIDE=3)
    install_native_screen_context({'renpy': renpy}, version='6.99.12')
    for tag, screen in screens:
        screen.tag, screen.layer, screen.phase = tag, 'screens', 1
    renpy.exports.scene_lists = lambda: NS(layers={'screens': [
        NS(tag=tag, displayable=screen) for tag, screen in screens]})


class Ignore(Exception):
    pass


def fixture(changed=False, synthetic=True):
    events, calls, store = [], [], {}
    widget = _Input(length=4, changed=(lambda value: store.update(name=value)) if changed else None)
    request = NS(request_id='name', is_input=True, action_nonce=None, value_map=None,
                 poll_token=object(), input_delivery={'accepted': True, 'submitted': False,
                     'input_nonce': 'once', 'text': 'Alexandra'})
    class End(Exception):
        def __init__(self, value):
            self.value = value
            super().__init__(value)
    def end(value):
        calls.append(value)
        raise End(value)
    def clear():
        request.request_id = None
        request.is_input = False
    screen = NativeScreen(modal=False, child=widget)
    ns = load_shim_functions('_vnf_6x_input_event', '_vnf_finish_observation',
        '_vnf_constrain_input_text', '_vnf_show_input_text', namespace={
        '_vnf_request': request, '_vnf_synthetic_input_req': 'name' if synthetic else None,
        'vnf_player': NS(enabled=True),
        '_vnf_find_input_widget': lambda: widget, '_vnf_clear_active_request': clear,
        '_vnf_original_6x_input_event': lambda *args: calls.append('ordinary'),
        '_VNFRequestState': NS(RESOLVING='resolving'), '_vnf_has_modal_overlay': lambda *args: None,
        '_vnf_move_mouse': lambda *args: None, '_vnf_unblock_mouse': lambda: None,
        '_vnf_shim_resolved_flag': [False], '_vnf_EndInteraction': End, '_VNF_CONTROL_EXCEPTIONS': (),
        '_vnf_time': NS(time=lambda: 1), '_vnf_client': NS(push_event_sync=events.append, push_event=events.append),
        '_vnf_screen_input_tag': ['name_input'], '_vnf_filled_input_screen': [None],
        '_vnf_screen_input_key': [('input',)],
        'renpy': NS(display=NS(core=NS(IgnoreEvent=Ignore)),
                   exports=NS(end_interaction=end, restart_interaction=lambda: None,
                              current_interact_type=lambda: 'pause',
                              get_screen=lambda tag, layer=None: screen)),
    })
    ns['renpy'].display.screen = getattr(ns['renpy'].display, 'screen', NS(ScreenDisplayable=NativeScreen))
    install_native_screen_context(ns, version='6.99.12')
    ns['_vnf_screen_input_context'][0] = ns['renpy'].game.context()
    ns['_vnf_screen_input_owner'][0] = screen
    if not synthetic:
        context = NS(current=object())
        ns['renpy'].game.context = lambda: context
        ns['renpy'].game.contexts = [context]
        scope = NS(request_id=request.request_id, finished=False,
            poll_context=context, poll_location=context.current,
            input_timeline=ns['_vnf_runtime'].timeline_serial,
            input_screen_owner=screen, logical_id=request.request_id)
        request.poll_scope = ns['_vnf_runtime'].native_input_scope = scope
        ns['renpy'].exports.current_interact_type = lambda: 'input'
    return ns, request, widget, events, calls, store, End


@pytest.mark.parametrize('changed', [False, True])
def test_synthetic_input_has_one_confirmed_outcome_before_request_is_cleared(changed):
    ns, request, widget, events, calls, store, End = fixture(changed)
    event = NS(_vnf_input_nonce='once', _vnf_request_token=request.poll_token)
    if changed:
        with pytest.raises(Ignore):
            ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
        assert store == {'name': 'Alex'}
        assert events[0]['screen_open'] is True
    else:
        with pytest.raises(End, match='Alex'):
            ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
        assert calls == ['Alex']
    assert events[0].items() >= dict(type='input_resolved', request_id='name',
        input_nonce='once', success=True, value='Alex', resolved_by='external').items()
    assert request.request_id is None
    with pytest.raises(Ignore):
        ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
    assert len(events) == 1


def test_native_input_keeps_request_for_renpy_input_wrapper_to_confirm():
    ns, request, widget, events, calls, _, End = fixture(synthetic=False)
    with pytest.raises(End):
        ns['_vnf_6x_input_event'](widget, NS(_vnf_input_nonce='once', _vnf_request_token=request.poll_token), 0, 0, 0)
    assert request.request_id == 'name'
    assert request.input_delivery['submitted'] is True
    assert request.input_delivery['text'] == 'Alexandra'
    assert request.input_delivery['entered_text'] == 'Alex'
    assert not events  # the native input wrapper owns this outcome


def test_screenless_modern_input_uses_owned_native_widget_constraints():
    ns, request, widget, events, calls, _, End = fixture(synthetic=False)
    ns['_vnf_is_renpy6'] = False
    request.obs_target = 'a1x2345'
    widget.allow, widget.exclude, widget.length = '12345x', 'x', 3
    request.input_delivery['text'] = 'a1x2345'
    request.input_delivery['screenless'] = True
    request.poll_scope.bare_input_widget = widget
    with pytest.raises(End):
        ns['_vnf_finish_observation']()
    assert calls == ['123']
    assert request.input_delivery['text'] == 'a1x2345'
    assert request.input_delivery['entered_text'] == '123'
    assert not events  # the native input wrapper owns this outcome


def test_stale_injected_event_cannot_become_return_for_another_prompt():
    ns, request, widget, events, calls, _, _ = fixture()
    with pytest.raises(Ignore):
        ns['_vnf_6x_input_event'](widget, NS(_vnf_input_nonce='old'), 0, 0, 0)
    assert ns['_vnf_6x_input_event'](object(), NS(_vnf_input_nonce='once', _vnf_request_token=request.poll_token), 0, 0, 0) is None
    assert not calls and not events and request.request_id == 'name'
    ns['_vnf_6x_input_event'](widget, NS(), 0, 0, 0)
    assert calls == ['ordinary']


def test_disabling_shim_discards_even_a_matching_injected_input_event():
    ns, request, widget, events, calls, _, _ = fixture()
    ns['vnf_player'].enabled = False
    with pytest.raises(Ignore):
        ns['_vnf_6x_input_event'](widget, NS(_vnf_input_nonce='once', _vnf_request_token=request.poll_token), 0, 0, 0)
    assert not calls and not events
    assert request.request_id == 'name'
    ns['_vnf_6x_input_event'](widget, NS(), 0, 0, 0)
    assert calls == ['ordinary']


def test_modal_input_screen_does_not_block_itself_but_another_modal_does():
    screens = [('name_input', NativeScreen(modal=True)), ('log', NativeScreen(modal=True))]
    renpy = NS(exports=NS(get_screen=lambda tag: dict(screens).get(tag)))
    native_screens(renpy, screens)
    ns = load_shim_functions('_vnf_has_modal_overlay', namespace={
        '_vnf_is_renpy6': True, 'renpy': renpy,
    })
    assert ns['_vnf_has_modal_overlay']('name_input') == 'log'
    screens.pop()
    assert ns['_vnf_has_modal_overlay']('name_input') is None
    assert ns['_vnf_has_modal_overlay']() == 'name_input'


def test_legacy_screen_definition_is_required_but_sensitive_feature_is_optional():
    own = NativeScreen(modal=True)
    screens = [('name_input', own)]
    renpy = NS(exports=NS(get_screen=lambda tag: dict(screens).get(tag)))
    native_screens(renpy, screens)
    ns = load_shim_functions('_vnf_has_modal_overlay', namespace={
        '_vnf_is_renpy6': True, 'renpy': renpy,
    })
    assert not hasattr(own.screen, 'sensitive')
    assert ns['_vnf_has_modal_overlay']('name_input', strict=True) is None
    definition = own.screen
    del own.screen
    with pytest.raises(AttributeError, match='screen'):
        ns['_vnf_has_modal_overlay']('name_input', strict=True)
    assert ns['_vnf_has_modal_overlay']('name_input') == '<native discovery unavailable>'
    own.screen = definition
    assert ns['_vnf_has_modal_overlay']('name_input', strict=True) is None


def test_legacy_dispatch_never_fetches_or_starves_pending_commands():
    executed, workers = [], []
    ns = load_shim_functions('_vnf_6x_poll_and_execute', namespace={
        'vnf_player': NS(enabled=True),
        '_vnf_client': NS(slot_id=1, _closed=False,
                          has_pending_critical_events=lambda: False),
        '_vnf_urllib_request': NS(urlopen=lambda *args, **kw: pytest.fail('main-thread I/O')),
        '_vnf_execute_pending_command': lambda: executed.append(True),
    })
    ns.update(_vnf_command_poll_stop=False, _vnf_start_poll_worker=workers.append)
    ns['_vnf_6x_poll_and_execute']()
    ns['_vnf_6x_poll_and_execute']()
    assert executed == [True, True]
    assert workers == ['command', 'command']


@pytest.mark.parametrize('blocking_overlay,changed_question', [(False, False), (True, False), (False, True)])
def test_native_wrapper_tracks_its_modal_screen_until_confirmed(blocking_overlay, changed_question):
    ns, request, widget, events, calls, _, End = fixture(synthetic=False)
    own_screen = NativeScreen(modal=True, tag='native_input_tag')
    screens = [('native_input_tag', own_screen)]
    if blocking_overlay:
        screens.append(('log', NativeScreen(modal=True)))
    ns['renpy'].exports.get_screen = lambda name: own_screen if name == 'custom_input' else None
    ns['renpy'].text = NS(extras=NS(filter_text_tags=lambda text, **kw: text))
    native_screens(ns['renpy'], screens)
    ns['_vnf_has_modal_overlay'] = load_shim_functions('_vnf_has_modal_overlay', namespace={
        '_vnf_is_renpy6': True, 'renpy': ns['renpy'],
    })['_vnf_has_modal_overlay']

    def activate(request_id, scope=None):
        request.request_id, request.poll_scope = request_id, scope
        request.input_delivery = {}

    def original_input(prompt, **kwargs):
        assert kwargs['screen'] == 'custom_input'
        draw(prompt, owner=own_screen)
        assert request.input_delivery['screen'] == 'custom_input'
        assert not request.input_delivery.get('submitted')
        request.input_delivery.update(accepted=True, input_nonce='once', text='Alexandra')
        event = NS(_vnf_input_nonce='once', _vnf_request_token=request.poll_token)
        if blocking_overlay:
            with pytest.raises(Ignore):
                ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
            assert events[-1]['type'] == 'input_blocked'
            assert events[-1]['modal'] == 'log'
            assert not calls and not request.input_delivery.get('submitted')
            screens.pop()  # the same accepted input resumes when the overlay leaves
        if changed_question:
            draw(prompt, 'Password?', owner=own_screen, observe=False)
            with pytest.raises(Ignore):
                ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
            assert events[-1]['success'] is False and 'prompt changed' in events[-1]['reason']
            assert not calls and not request.input_delivery.get('submitted')
            return 'refused'
        try:
            ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
        except End as result:
            return result.args[0]
        raise AssertionError('Native input never finished')

    ns['_vnf_client'].push_request = lambda *args, **kw: 'native-request'
    ns['_vnf_client'].cancel_request_retry = lambda request_id: None
    ns.update(vnf_player=NS(enabled=True, debug=False), _vnf_original_input=original_input,
        _vnf_set_active_input_request=activate, _vnf_is_legacy=True,
        _vnf_stringify=str, _vnf_log=lambda *args: None,
        _vnf_transform_input_prompt=lambda prompt, default, screen: prompt)
    wrapper = load_shim_functions('_vnf_input_wrapper', namespace=ns)['_vnf_input_wrapper']
    from native_input_helpers import install_prompt_draw
    draw = install_prompt_draw(wrapper.__globals__)
    # This older fixture models native screens with SimpleNamespace; real
    # ScreenDisplayable exposes the audited object __dict__ descriptor.
    # The event handler reads the same fixture screen to recheck its question.
    for function in (wrapper, ns['_vnf_6x_input_event']):
        function.__globals__['_vnf_binding_instance_dict'] = vars
    request.request_id = None
    if changed_question:
        assert wrapper('Name?', screen='custom_input') == 'refused'
        return
    assert wrapper('Name?', screen='custom_input') == 'Alex'
    outcomes = [event for event in events if event['type'] == 'input_resolved']
    assert len(outcomes) == 1
    assert outcomes[0].items() >= dict(request_id='native-request', input_nonce='once',
        success=True, value='Alex', resolved_by='external').items()
    assert request.request_id is None


@pytest.mark.parametrize('api', ['get_widget', 'get_displayable'])
def test_native_input_widget_lookup_works_without_a_focus_entry(api):
    widget, calls = object(), []
    def get(screen, name, layer=None):
        calls.append((screen, name))
        return widget
    ns = load_shim_functions('_vnf_find_input_widget', namespace={
        '_vnf_request': NS(input_delivery={'screen': 'custom_input'}),
        '_vnf_synthetic_input_req': None,
        'renpy': NS(display=NS(screen=NS(**dict({'get_displayable': lambda *args, **kw: None},
                                              **{api: get})), focus=NS(focus_list=[]))),
    })
    ns['_vnf_input_observation_current'] = lambda: True
    assert ns['_vnf_find_input_widget']() is widget
    assert calls == [('custom_input', 'input')]


def test_legacy_input_install_survives_reload_with_cleared_store():
    import ast
    from shim_loader import parse_shim_python

    input_type = NS(event=lambda *args: 'native')
    ns = load_shim_functions('_vnf_6x_input_event', '_vnf_reload_delegate', namespace=dict(
        renpy=NS(display=NS(behavior=NS(Input=input_type)))))
    ns['_vnf_original_6x_input_event'] = input_type.event
    install, = [node for node in ast.walk(parse_shim_python()) if isinstance(node, ast.Assign)
                and ast.unparse(node.targets[0]) == 'renpy.display.behavior.Input.event']
    exec(compile(ast.Module(body=[install], type_ignores=[]), '<install>', 'exec'), ns)
    ns.clear()
    assert input_type.event(object(), NS(), 0, 0, 0) == 'native'
