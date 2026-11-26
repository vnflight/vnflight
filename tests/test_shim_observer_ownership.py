"""Observers must respect the same owners as execution without changing it."""
import ast
from collections import deque
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions, parse_shim_python, function_node


def test_log_works_before_player_configuration_exists():
    tree = parse_shim_python()
    node = function_node(tree, '_vnf_log')
    ns = {'_vnf_log_ring': deque(maxlen=200), '_vnf_text': str,
          '_vnf_time_module': NS(strftime=lambda pattern: '00:00:00')}
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<shim>', 'exec'), ns)
    ns['_vnf_log']('Invalid VNFLIGHT_GAME_ID')
    assert list(ns['_vnf_log_ring']) == ['[00:00:00] Invalid VNFLIGHT_GAME_ID']
    config = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == 'VNFPlayerConfig')
    assert node.lineno < config.lineno


def test_highlight_never_uses_a_label_to_adopt_another_widget():
    target, other = object(), object()
    highlights = []
    focus = NS(widget=other, x=10, y=10, w=100, h=20)
    ns = load_shim_functions('_vnf_highlight_button', namespace={
        'renpy': NS(display=NS(focus=NS(focus_list=[focus]))),
        '_vnf_apply_visual_highlight': lambda *args: highlights.append(args) or True})
    assert ns['_vnf_highlight_button'](target, 'Rest') is False
    assert not highlights
    focus.widget = target
    assert ns['_vnf_highlight_button'](target, 'Rest') is True


def test_choice_highlight_uses_planned_widget_and_published_index():
    target, other = object(), object()
    menu = {'choices': [{'index': 2, 'label': 'Rest'}]}
    highlights, indices = [], []
    focus = NS(widget=target, x=10)
    def plan(owner, index):
        assert owner is menu
        indices.append(index)
        return {'verdict': 'reachable', 'widget': target, 'label': 'Rest'}
    ns = load_shim_functions('_vnf_highlight_choice', namespace={
        'renpy': NS(display=NS(focus=NS(focus_list=[NS(widget=other, x=1), focus]))),
        '_vnf_current_menu_context': [menu], '_vnf_menu_is_current': lambda owner: True,
        '_vnf_plan_choice': plan,
        '_vnf_apply_visual_highlight': lambda *args: highlights.append(args) or True})
    # This unit tests projection of an executor plan, not the planner itself.
    ns['_vnf_plan_choice'] = plan
    from test_shim_static import install_fixture_menu_owner
    install_fixture_menu_owner(ns)
    assert ns['_vnf_highlight_choice'](2)
    assert indices == [2] and highlights[0][0] is focus
    assert highlights[0][1] == 'Rest'


def test_clipped_choice_highlight_requests_scroll_without_adopting_another_focus():
    target, unrelated = object(), NS(widget=object(), x=10)
    menu = {'choices': [{'index': 1, 'label': 'Ask'}, {'index': 2, 'label': 'Rest'}]}
    scrolls, highlights = [], []
    ns = load_shim_functions('_vnf_highlight_choice', namespace={
        'renpy': NS(display=NS(focus=NS(focus_list=[unrelated]))),
        '_vnf_current_menu_context': [menu], '_vnf_menu_is_current': lambda owner: True,
        '_vnf_apply_visual_highlight': lambda *args: highlights.append(args)})
    from test_shim_static import install_fixture_menu_owner
    install_fixture_menu_owner(ns)
    ns['_vnf_plan_choice'] = lambda owner, index: {
        'verdict': 'clipped', 'widget': target, 'label': 'Rest'}
    ns['_vnf_prescroll_to_choice'] = lambda *args: scrolls.append(args)
    assert ns['_vnf_highlight_choice'](2) is False
    assert scrolls == [(2, 2, [unrelated])] and not highlights


@pytest.mark.parametrize('kind', ['clear', 'hide', 'show'])
def test_nvl_observer_failure_preserves_original_native_call(kind):
    called = []
    error = RuntimeError('observer failed')
    def observer(*args):
        raise error
    ns = load_shim_functions('_vnf_nvl_' + kind + '_wrapper', namespace={
        'vnf_player': NS(enabled=True),
        '_vnf_observe_nvl_boundary': observer,
        '_vnf_original_nvl_' + kind: lambda *a, **kw: called.append((a, kw)) or 'native',
        '_vnf_log': lambda message: None})
    assert ns['_vnf_nvl_' + kind + '_wrapper']() == 'native'
    assert called == [((), {})]


@pytest.mark.parametrize('kind', ['clear', 'hide'])
@pytest.mark.parametrize('fault', ['rollback', 'flush', 'publish'])
@pytest.mark.parametrize('control', [False, True])
def test_nvl_phases_cleanup_after_observer_errors_but_propagate_control(kind, fault, control):
    calls, occurrences = [], ['old page']
    class Control(Exception): pass
    def phase(name):
        def execute(*args):
            calls.append(name)
            if name == fault:
                raise Control() if control else ValueError('observer failed')
            if name == 'reset':
                occurrences[:] = []
            return 'native result'
        return execute
    ns = load_shim_functions('_vnf_observe_nvl_boundary', '_vnf_nvl_' + kind + '_wrapper', namespace={
        'vnf_player': NS(enabled=True), '_VNF_CONTROL_EXCEPTIONS': (Control,),
        '_vnf_log': lambda message: None, '_vnf_nvl_callback_occurrences': occurrences,
        '_vnf_observe_rollback_resume': phase('rollback'), '_vnf_flush_nvl_entries': phase('flush'),
        '_vnf_reset_nvl_capture_state': phase('reset'), '_vnf_client': NS(push_event=phase('publish')),
        '_vnf_original_nvl_' + kind: phase('native')})
    if control:
        with pytest.raises(Control):
            ns['_vnf_nvl_' + kind + '_wrapper']()
        assert calls[-1] == fault and 'native' not in calls
    else:
        assert ns['_vnf_nvl_' + kind + '_wrapper']() == 'native result'
        assert occurrences == []
        assert calls == ['rollback', 'flush'] + (['reset'] if kind == 'clear' else []) + ['publish', 'native']


def test_external_timeout_keeps_its_request_claim_until_explicit_handoff(monkeypatch):
    import sys
    from test_legacy_transport_workers import fixture, add_production
    from test_autoskip_mouse_ownership import MouseEvents
    ns, activate, clock, events, *_ = fixture()
    mouse = MouseEvents((False, False, False))
    monkeypatch.setitem(sys.modules, 'pygame_sdl2', NS(event=mouse,
        MOUSEMOTION=0, MOUSEBUTTONDOWN=1, MOUSEBUTTONUP=2))
    add_production(ns, '_vnf_block_mouse', '_vnf_unblock_mouse',
        '_vnf_claim_mouse_events', '_vnf_release_mouse_claim')
    activate('external-choice')
    assert mouse.blocked[1] and mouse.blocked[2]
    # Observation cleanup alone must leave the external request's claim intact.
    ns['_vnf_unblock_mouse']()
    assert mouse.blocked[1] and mouse.blocked[2]
    clock[0] = 104.0
    ns['_vnf_collect_request_poll']()
    assert ns['_vnf_request'].external_mode
    assert mouse.blocked[1] and mouse.blocked[2]
    assert any(e['type'] == 'external_timeout' for e in events)
    ns['_vnf_clear_active_request']()
    assert not mouse.blocked[1] and not mouse.blocked[2]


def test_call_screen_records_exact_input_owner_even_behind_a_legacy_hud():
    from test_custom_input_screen import _field_environment, _field
    ns, request, requests, _, _ = _field_environment()
    context = object()
    ns['renpy'].game = NS(context=lambda: context)
    ns['renpy'].exports.current_interact_type = lambda: 'screen'
    ns['_vnf_current_menu_context'] = [None]
    ns['_vnf_autoskip'] = NS(resolve_menu=None)
    ns['_vnf_screen_binding'] = lambda name, layer, tag: dict(screen=tag or name, layer=layer or 'screens')
    ns['_VNFPublicCallable'] = lambda fn, *args: fn
    def native(name):
        assert ns['_vnf_called_screen_owner']() == 'form'
        assert ns['_vnf_refresh_screen_inputs']([
            dict(_tag='form', _layer='overlay', modal=False, texts=['Notes'], _input_widgets=[((0,), _field())]),
            dict(_tag='form', _layer='screens', modal=False, texts=['Name'], _input_widgets=[((0,), _field())])])
        assert requests[-1]['prompt'] == 'Name'
        assert request.input_delivery['screen_layer'] == 'screens'
        return 'done'
    wrapper = ns['_vnf_wrap_menu_call_screen'](native, 'renpy.call_screen')
    assert wrapper('form') == 'done'
    assert requests and request.request_id
    assert ns['_vnf_called_screen_owner']() is None


def _scraped_input_screens(model):
    """Run the actual scrape producer so layer attribution is not test data."""
    ns = model.ns
    ns.update(per_screen=[], _input_controls=[], _key_scan={}, _snapshot_available=True,
              _vnf_screen_section_depths={}, _vnf_overlay_screens=set())
    ns['_input_snapshot'] = ns['_vnf_screen_input_snapshot']()
    ns['showing'] = ns['_vnf_get_showing_screens'](input_snapshot=ns['_input_snapshot'])
    function = function_node(parse_shim_python(), '_vnf_scrape_visible_screens')
    # The scrape's own per-screen facts and its call of the shared walk.
    facts = next(node for node in function.body if isinstance(node, ast.FunctionDef)
                 and node.name == '_vnf_scrape_screen_facts')
    walk = next(node for node in function.body if isinstance(node, ast.If)
                and '_vnf_walk_action_screens' in ast.unparse(node))
    exec(compile(ast.Module(body=[facts, walk], type_ignores=[]), '<native scrape>', 'exec'), ns)
    assert ns['_snapshot_available']
    return ns['per_screen']


@pytest.mark.parametrize('layer', ['screens', 'overlay'])
def test_scraped_inputs_keep_the_called_layer_with_identical_tags(layer):
    from test_modal_reachability import engine, Container
    from test_visible_action_scrape import Text
    from test_custom_input_screen import _field_environment, _field, _NativeField
    model = engine()
    class Input(_NativeField):
        pass
    inputs = {}
    for location in ('screens', 'overlay'):
        screen = model.add('shared', layer=location)
        inputs[location] = Input(**vars(_field(location)))
        screen.child = Container(Text(location), inputs[location])
        screen.children = [screen.child]
    field_ns, request, requests, _, _ = _field_environment()
    field_ns['renpy'] = model.ns['renpy']
    field_ns['renpy'].exports.current_interact_type = lambda: 'screen'
    field_ns['_vnf_current_menu_context'] = [None]
    field_ns['_vnf_autoskip'] = NS(resolve_menu=None)
    field_ns['_vnf_runtime'].called_screen_owner = (
        field_ns['renpy'].game.context(), dict(screen='shared', layer=layer))
    assert field_ns['_vnf_refresh_screen_inputs'](_scraped_input_screens(model))
    assert field_ns['_vnf_screen_input_widget'][0] is inputs[layer]
    assert requests[-1]['prompt'] == layer
    assert request.input_delivery['screen_layer'] == layer


@pytest.mark.parametrize('first_layer', ['screens', 'overlay'])
def test_completed_form_does_not_hide_another_layer_with_the_same_tag(first_layer):
    from test_modal_reachability import engine, Container
    from test_visible_action_scrape import Text
    from test_custom_input_screen import _field_environment, _field, _NativeField
    model = engine()
    class Input(_NativeField):
        pass
    class EndInteraction(Exception):
        pass
    def form(layer, modal=False):
        screen = model.add('shared', layer=layer, modal=modal)
        widget = Input(**vars(_field('player_name')))
        widget.value.enter = lambda: None
        screen.child = Container(Text(layer), widget)
        screen.children = [screen.child]
        return screen, widget
    screen, widget = form(first_layer)
    ns, request, requests, events, _ = _field_environment()
    ns['renpy'] = model.ns['renpy']
    ns['renpy'].exports.current_interact_type = lambda: 'screen'
    ns['renpy'].exports.restart_interaction = lambda: None
    ns.update(_vnf_current_menu_context=[None], _vnf_autoskip=NS(resolve_menu=None),
        _vnf_choice_scroll_guard=lambda: True, _vnf_release_choice_scroll=lambda: None,
        _vnf_has_modal_overlay=lambda *args: None, _vnf_move_mouse=lambda *args: None,
        _vnf_unblock_mouse=lambda: None, _vnf_shim_resolved_flag=[False],
        _vnf_find_input_widget=lambda: ns['_vnf_screen_input_widget'][0],
        _vnf_constrain_input_text=lambda text, widget, **kwargs: text,
        _vnf_finish_choice_attempt=lambda *args: None,
        _VNFRequestState=NS(RESOLVING='resolving'), _vnf_EndInteraction=EndInteraction)
    ns['_vnf_runtime'].called_screen_owner = (
        ns['renpy'].game.context(), dict(screen='shared', layer=first_layer))
    from test_shim_static import shown_input_helpers
    names = ('_vnf_show_input_text', '_vnf_input_callback', '_vnf_finish_observation')
    nodes = [function_node(parse_shim_python(), name)
             for name in names + tuple(shown_input_helpers(names, ns))]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<native input completion>', 'exec'), ns)
    assert ns['_vnf_refresh_screen_inputs'](_scraped_input_screens(model))
    assert ns['_vnf_screen_input_owner'][0] is screen
    request.is_input, request.value_map, request.action_nonce = True, None, None
    request.obs_target = widget.content = 'Alex'
    ns['_vnf_finish_observation']()
    assert events[-1]['type'] == 'input_resolved' and events[-1]['success']
    assert events[-1]['screen_open'] and request.request_id is None
    assert ns['_vnf_filled_input_screen'][0][first_layer, 'shared'][0] is screen
    # Show another instance during the original call_screen, just as native
    # Show(..., _layer=...) does. Its InputValue declaration is identical.
    second_layer = 'overlay' if first_layer == 'screens' else 'screens'
    second_screen, second_widget = form(second_layer, modal=True)
    assert ns['_vnf_refresh_screen_inputs'](_scraped_input_screens(model))
    assert len(requests) == 2 and request.request_id is not None
    assert ns['_vnf_screen_input_owner'][0] is second_screen
    assert ns['_vnf_screen_input_widget'][0] is second_widget
    assert request.input_delivery['screen_layer'] == second_layer


@pytest.mark.parametrize('supports_save', [False, True])
def test_quit_uses_supported_native_keywords(supports_save):
    class Quit(Exception):
        pass
    calls = []
    if supports_save:
        def native(relaunch=False, status=0, save=False):
            calls.append(save)
            raise Quit()
    else:
        def native(relaunch=False, status=0):
            calls.append('legacy')
            raise Quit()
    ns = load_shim_functions('_vnf_cmd_quit', namespace={
        'renpy': NS(quit=native, game=NS(QuitException=Quit)),
        '_vnf_runtime': NS(), '_vnf_client': NS(push_event_sync=lambda row: None),
        '_vnf_log': lambda message: None, '_VNF_CONTROL_EXCEPTIONS': (Quit,)})
    ns['_vnf_receipt'] = lambda **row: row
    with pytest.raises(Quit):
        ns['_vnf_cmd_quit']('quit', dict(nonce='owned'))
    assert calls == ([True] if supports_save else ['legacy'])
