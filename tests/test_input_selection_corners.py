"""Engine input and selection rules remain intact at older and unusual UI edges."""
import json
from pathlib import Path
import re
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from test_selected_alias_followup import Action, SelectedIf, ENGINES


@pytest.mark.parametrize('engine', ENGINES, ids=lambda value: value['version'])
@pytest.mark.parametrize('override', [None, False, True])
def test_old_button_without_method_uses_native_action_selection(engine, override):
    r = NS(ui=NS(Action=Action), store=NS(SelectedIf=SelectedIf))
    engine_ns = {'renpy': r}
    exec('\n'.join(engine['action_source']), engine_ns)
    r.display = NS(behavior=NS(is_selected=engine_ns['is_selected']))
    ns = load_shim_functions('_vnf_button_is_selected', '_vnf_selection_drawn', '_vnf_style_selection_differs', '_vnf_selection_values_differ', '_vnf_prefix_image_name', '_vnf_prefix_resolution', '_vnf_drawn_selected_prefix', '_vnf_atl_handler_maps', '_vnf_engine_role_state', '_vnf_selection_atl_maps', '_vnf_atl_draws_selection', namespace={'renpy': r})
    for action, expected in [(Action(True), True), (Action(False), False),
                             ([SelectedIf(False), Action(True)], False),
                             ([SelectedIf(True), Action(False)], True)]:
        widget = NS(action=action)
        if override is not None:
            widget.is_selected = lambda: override
        assert ns['_vnf_button_is_selected'](widget) is (expected if override is None else override)


@pytest.mark.parametrize('multiline', [False, True])
@pytest.mark.parametrize('mapping', [False, True])
def test_input_cannot_insert_controls_but_multiline_keeps_newline(multiline, mapping):
    fields = dict(multiline=multiline, allow=None, exclude=None, length=None)
    widget = fields if mapping else NS(**fields)
    ns = load_shim_functions('_vnf_constrain_input_text')
    typed = 'A' + ''.join(chr(i) for i in range(32)) + 'ğ日😀B'
    assert ns['_vnf_constrain_input_text'](typed, widget) == ('A\nğ日😀B' if multiline else 'Ağ日😀B')
    # Native allow/exclude/length still constrain multiline input, after the
    # engine's control filter; rejected controls never consume a character.
    fields.update(allow=re.compile(r'[A-Z\n]'), exclude='B', length=3)
    widget = fields if mapping else NS(**fields)
    assert ns['_vnf_constrain_input_text']('A\0\nB\tCD', widget) == ('A\nC' if multiline else 'ACD')


SDK_INPUT = json.loads((Path(__file__).parent / 'fixtures/engine_input_exports.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('version', list(SDK_INPUT))
def test_fixed_rollback_runs_engine_input_without_request_or_user_receipt(version):
    calls = []
    recorded = 'Previous answer'
    r = NS(exports=NS(in_fixed_rollback=lambda: True, mode=lambda value: None,
        roll_forward_info=lambda: recorded, shown_window=lambda: None,
        checkpoint=lambda value: calls.append(('checkpoint', value))),
        config=NS(disable_input=False, autosave_on_input=False, implicit_with_none=False, web_input=False),
        game=NS(after_rollback=True), emscripten=False,
        easy=NS(split_properties=lambda kwargs, *args: ({}, kwargs)))
    r.ui = NS(window=lambda **kwargs: None, vbox=lambda: None,
        text=lambda *args, **kwargs: None, close=lambda: None, saybehavior=lambda: None,
        input=lambda *args, **kwargs: NS(disable=lambda: None),
        interact=lambda **kwargs: recorded)
    r.exports.has_screen = lambda *args: False
    native = dict(renpy=r, basestring=str, has_screen=r.exports.has_screen,
                  in_fixed_rollback=r.exports.in_fixed_rollback)
    exec(SDK_INPUT[version]['source'], native)
    ns = load_shim_functions('_vnf_input_wrapper', namespace={
        'renpy': r, 'vnf_player': NS(enabled=True),
        '_vnf_original_input': native['input'],
        '_vnf_observe_rollback_resume': lambda: calls.append(('resumed',)),
        '_vnf_client': NS(push_request=lambda *args, **kwargs: pytest.fail('fixed rollback is not editable'),
                          push_event_sync=lambda *args: pytest.fail('not a new user answer')),
    })
    assert ns['_vnf_input_wrapper']('Name?', default='different') == recorded
    assert calls == [('resumed',), ('checkpoint', recorded)]


@pytest.mark.parametrize('positional', [False, True])
def test_multiline_constraint_survives_without_a_discovered_widget(positional):
    request = NS(request_id=None, input_delivery={}, poll_scope=None)
    def activate(request_id, scope=None):
        request.request_id = request_id
        request.poll_scope = scope
        request.input_delivery = {}
    def clear():
        request.request_id = None
        request.poll_scope = None
    def original(*args, **kwargs):
        draw(args[0])
        constraints = request.input_delivery['constraints']
        assert constraints['multiline'] is True
        return ns['_vnf_constrain_input_text']('One\nTwo\t', constraints)
    ns = load_shim_functions('_vnf_input_wrapper', '_vnf_constrain_input_text', namespace={
        'renpy': NS(exports=NS(in_fixed_rollback=lambda: False),
                    text=NS(extras=NS(filter_text_tags=lambda text, **kwargs: text))),
        'vnf_player': NS(enabled=True, debug=False), '_vnf_request': request,
        '_vnf_time': NS(time=lambda: 10),
        '_vnf_original_input': original,
        '_vnf_set_active_input_request': activate,
        '_vnf_clear_active_request': clear,
        '_vnf_transform_input_prompt': lambda prompt, default, screen: prompt,
        '_vnf_client': NS(push_request=lambda *args, **kwargs: 'fresh-input',
            cancel_request_retry=lambda *args: None, push_event_sync=lambda *args: None),
    })
    args = ('Lines?', '', None, '{}', None, None, None, 'input', None, True, True) if positional else ('Lines?',)
    kwargs = {} if positional else {'multiline': True}
    from native_input_helpers import install_prompt_draw
    draw = install_prompt_draw(ns)
    assert ns['_vnf_input_wrapper'](*args, **kwargs) == 'One\nTwo'


@pytest.mark.parametrize('timeout,expected', [(1, 30), (30, 30), (45, 45), (120, 90), (86400, 90)])
def test_long_button_delay_executes_at_the_shared_observation_deadline(timeout, expected):
    queued, receipts = [], []
    now = [10.0]
    player = NS(enabled=True, action_timeout=timeout, click_delay_speed=3600, click_delay_offset=3600)
    ns = load_shim_functions('_vnf_execute_button_observation', namespace={
        'vnf_player': player, '_vnf_time_module': NS(time=lambda: now[0]),
        '_vnf_elapsed_time': lambda: now[0],
        '_vnf_unblock_mouse': lambda: None,
        '_vnf_client': NS(push_event=receipts.append),
        'renpy': NS(restart_interaction=lambda: None),
    })
    # Observe when the timer hands off to the native click owner. Its locator,
    # reachability and execution rules are exercised by queued_click_producers.
    ns['_vnf_queue_native_click'] = lambda *args, **kwargs: queued.append((args, kwargs))
    rt = ns['_vnf_runtime']
    rt._vnf_button_observation_start = now[0]
    rt._vnf_button_observation_focus_applied = True
    rt._vnf_button_observation_target = (object(), object(), 'Long label' * 3000, 'panel', None, 'owned', None)
    now[0] += expected - 0.01
    ns['_vnf_execute_button_observation']()
    assert queued == receipts == []
    now[0] = 10.0 + expected
    ns['_vnf_execute_button_observation']()
    assert len(queued) == len(receipts) == 1
    assert queued[0][1]['nonce'] == receipts[0]['nonce'] == 'owned'
    assert rt._vnf_button_observation_target is None


def test_normal_button_highlight_keeps_configured_short_delay():
    ns = load_shim_functions('_vnf_button_observation_delay', namespace={
        'vnf_player': NS(action_timeout=120, click_delay_speed=0.02, click_delay_offset=0.3)})
    assert ns['_vnf_button_observation_delay']('Hello') == pytest.approx(0.4)
