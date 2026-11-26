"""Choices read from a screen's buttons keep the screen's other buttons (an Echoes map).

A native menu lists the live buttons beside it under their own header. A
`call screen` map whose room buttons are categorised "choices" is synthesized
into a menu by vnflight; it hid those buttons (KIT, LOG) in the compact view
although they are still live. It now lists them the same way.
"""
from vnflight.format import build_state_data, build_wait_data, format_state_text, format_wait_text
from vnflight import handlers

ROOMS = ['HABITAT', 'STORAGE', 'LAB (current)']


def _room(n, label):
    return {'id': 'observatory_map:' + label, 'source': 'button', 'type': 'choice', 'display_label': label,
            'screen': 'observatory_map', 'category': 'choices', 'index': n, 'disabled': False,
            'action_strs': ['SetVariable', 'Return']}


def _hud(n, label):
    return {'id': 'observatory_hud:' + label, 'source': 'button', 'type': 'other', 'display_label': label,
            'screen': 'observatory_hud', 'index': n, 'disabled': False, 'action_strs': ['ToggleScreen']}


def _map_state():
    interactions = [_hud(1, 'KIT'), _hud(2, 'LOG')] + [_room(n, label) for n, label in enumerate(ROOMS, 3)]
    buttons = [dict(label=row['display_label'], id=row['id'], screen=row['screen'], index=row['index'],
                    category=row.get('category'), action_strs=row['action_strs']) for row in interactions]
    return {'type': 'game_state', 'choice_request_id': None, 'interactions': interactions,
            'screen_buttons': buttons}


def _text(out):
    return handlers.render_tool_result_text(out)


def test_the_map_lists_its_hud_buttons_apart_from_the_rooms():
    data = build_state_data({'game_state': _map_state(), 'pending_request': None, 'status': 'playing'})
    text = _text(format_state_text(data))
    assert '--- CHOICE REQUIRED ---\n  1: HABITAT\n  2: STORAGE\n  3: LAB (current)' in text
    assert '--- OTHER ---\n  4: KIT\n  5: LOG' in text


def test_a_wait_ending_on_the_map_lists_them_too():
    state = build_state_data({'game_state': _map_state(), 'pending_request': None, 'status': 'playing'})
    data = build_wait_data([{'type': 'narration', 'text': 'She steps into the corridor.', '_seq': 5}])
    handlers._merge_decision_data(data, state, replace_pending=True)
    text = _text(format_wait_text(data))
    assert '3: LAB (current)' in text
    assert '--- OTHER ---\n  4: KIT\n  5: LOG' in text


def test_a_native_menu_lists_its_hud_buttons_as_before():
    request = {'type': 'choice_request', 'id': 'menu-1', 'choices': [{'id': '1', 'label': 'Stay'},
                                                                     {'id': '2', 'label': 'Go'}],
               'interactions': [{'id': '1', 'source': 'choice', 'type': 'choice', 'display_label': 'Stay',
                                 'index': 1}, {'id': '2', 'source': 'choice', 'type': 'choice',
                                 'display_label': 'Go', 'index': 2}]}
    game = {'type': 'game_state', 'choice_request_id': 'menu-1',
            'interactions': request['interactions'] + [_hud(3, 'Settings')],
            'screen_buttons': [dict(label='Settings', id='observatory_hud:Settings', screen='observatory_hud',
                                    index=3, action_strs=['ToggleScreen'])]}
    data = build_state_data({'game_state': game, 'pending_request': request, 'status': 'playing'})
    text = _text(format_state_text(data))
    assert '1: Stay' in text and '2: Go' in text
    assert '--- OTHER ---\n  3: Settings' in text
