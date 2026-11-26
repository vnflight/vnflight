"""Disabled-only menus keep each live HUD control once, with its binding."""
import copy

import pytest

from test_autoskip_handover import pipeline, Container, Button, ChoiceReturn
from test_handlers import MockClient, MockWaitResult
from vnflight.handlers import handle_tool, HandlerContext
from vnflight.format import format_wait_text, format_state_text, _buttons_not_in_pending_actions


@pytest.mark.parametrize('quiet', [False, True])
def test_real_disabled_menu_wait_lists_each_hud_control_once(quiet):
    p = pipeline()
    p.ns['vnf_player'].auto_skip_single_choice = False
    SetField = type('SetField', (), {})

    def native(items):
        tree = Container(Button('Rest', SetField()), Button('Map', SetField()))
        tree.modal = False
        p.screens['hud'] = tree
        data = dict(texts=[], choices=[], value_map={}, buttons=[])
        p.ns['_vnf_walk_screen'](tree, data)
        for button in data['buttons']:
            button['screen'] = 'hud'
        p.ns['_vnf_push_game_state'](data, [], [], inventory_stats=([], {}, 10.0))
        raw = p.bridge.get_state()
        client = MockClient()
        client._state = raw
        client._pending = raw.get('pending_request')
        client._game_state = raw.get('game_state')
        client._screen = raw.get('screen')
        client.cursor = raw.get('event_counter', 0)
        client._wait_result = MockWaitResult(
            events=[dict(type='narration', text='Owned story.', _seq=1)],
            pending=client._pending, screen=client._screen)
        output = handle_tool(HandlerContext(client), 'wait',
                             {'timeout': .1, 'quiet': quiet})
        visible = '\n'.join(str(output.get(key, '')) for key in ('text', 'pending', 'buttons'))
        assert visible.count('1: Rest') == 1
        assert visible.count('2: Map') == 1
        assert 'Too tired' in output['pending']
        assert [(c['number'], c['label'], c['id'])
                for c in client.presented_decision['controls']] == [
                    (1, 'Rest', 'hud:Rest'), (2, 'Map', 'hud:Map')]
        return 0

    tired = ChoiceReturn(0)
    tired.get_sensitive = lambda: False  # The engine disables the only option.
    p.ns['renpy'].exports.is_sensitive = lambda action: getattr(action, 'get_sensitive', lambda: True)()
    p.ns['_vnf_make_menu_wrapper'](native)([('Too tired (disabled)', tired)])


@pytest.mark.parametrize('overlay', [False, True])
@pytest.mark.parametrize('renderer', [format_wait_text, format_state_text])
def test_unlisted_and_overlay_buttons_remain_visible(overlay, renderer):
    # A retained pending block lists one HUD action. The other remains in
    # the separate block, using its already-published index. If a panel
    # covers pending, all current panel controls must remain visible.
    data = {
        'story': [], '_overlay_active': overlay,
        'pending': {'type': 'choice', 'choices': [
            {'label': 'Locked', 'disabled': True, 'index': None}],
            'actions': [{'label': 'Rest', 'id': 'rest', 'index': 1, 'category': 'other'}]},
        'buttons': [
            {'label': 'Rest', 'id': 'rest', 'index': 1, 'category': 'other'},
            {'label': 'Map', 'id': 'map', 'index': 2, 'category': 'other'}],
    }
    original = copy.deepcopy(data)
    output = renderer(data)
    assert '2: Map' in output['buttons']
    assert ('1: Rest' in output['buttons']) == overlay
    assert data == original


def test_equal_labels_with_distinct_explicit_ids_are_not_duplicates():
    pending = {'actions': [{'label': 'Rest', 'id': 'rest-action'}]}
    buttons = [
        {'label': 'Rest', 'id': 'rest-action'},
        {'label': 'Rest', 'id': 'rest-status', 'category': 'info'},
        {'label': 'Rest', 'id': 'second-action'},
    ]
    assert _buttons_not_in_pending_actions(buttons, pending) == buttons[1:]
    assert _buttons_not_in_pending_actions([{'label': 'Rest'}], pending) == []
    assert _buttons_not_in_pending_actions(buttons, {'actions': [{'label': 'Rest'}]}) == []


def test_informational_same_label_row_survives_wait_projection():
    data = {
        'story': [],
        'pending': {'type': 'choice', 'choices': [], 'actions': [
            {'label': 'Rest', 'id': 'rest-action', 'index': 1, 'category': 'other'}]},
        'buttons': [
            {'label': 'Rest', 'id': 'rest-action', 'category': 'other'},
            {'label': 'Rest', 'id': 'rest-status', 'category': 'info'}],
    }
    output = format_wait_text(data)
    assert '1: Rest' in output['pending']
    assert 'Rest' in output['buttons']
    assert '1: Rest' not in output['buttons']
