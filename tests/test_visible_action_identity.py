"""Printed numbers are checked against independent row identities, not another projection."""
import re
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st
from vnflight import format as fmt, handlers as h


def resolve(data, output, number):
    call = h._ActCall(params={}, target=number, act_deadline=1e18)
    call.is_numeric, call.idx, call.target_str = True, number, str(number)
    call.pre_data, call.pre_state_result = data, output
    call.table.controls = fmt.presented_controls(data, output)
    error = h._resolve_act_target(NS(client=NS(instance_id=None)), call)
    return error, call


def surface(rows, raw=False, main_menu=False):
    buttons, interactions, ordinal = [], [], 0
    for position, (label, category, disabled, screen, identity) in enumerate(rows, 1):
        ordinal += not disabled
        button = dict(label=label, screen=screen, actions=['SetField'],
                      is_disabled=disabled, index=position if raw else ordinal,
                      category=category)
        if not raw:
            button['id'] = identity
        buttons.append(button)
        interactions.append(dict(id=identity, display_label=label, source='button',
                                 type='other', screen=screen, disabled=disabled,
                                 index=None if disabled else ordinal, category=category))
    gs = dict(screen_buttons=buttons, interactions=interactions)
    screen = dict(buttons=buttons, interactions=interactions, main_menu=main_menu)
    return dict(status='running', pending_request=None, screen=screen if raw else {},
                game_state=({} if not main_menu else dict(interactions=interactions)) if raw else gs,
                context=dict(context='in_game'))


@settings(max_examples=80, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(['topics', 'shop', 'custom_a', 'custom_b']),
                         st.booleans(), st.sampled_from(['hud', 'panel'])),
                min_size=1, max_size=12), st.booleans(), st.booleans())
def test_every_printed_number_resolves_to_its_printed_row(specs, raw, main_menu):
    rows = [('Target_%d' % i, category, disabled, screen, 'row-%d' % i)
            for i, (category, disabled, screen) in enumerate(specs)]
    expected = {label: (identity, screen) for label, _, disabled, screen, identity in rows if not disabled}
    data = fmt.build_state_data(surface(rows, raw, main_menu))
    seen = []
    for verbose in (False, True):
        output = fmt.format_state_text(data, verbose=verbose)
        output['_data'] = data
        # Parse only the user-facing text. The row oracle comes from generated
        # source identities; presented_controls is exercised, never trusted.
        text = output.get('buttons') or ''
        if isinstance(text, list): text = '\n'.join(text)
        printed = re.findall(r'(\d+):\s*(Target_\d+)\b', text)
        assert {label for _, label in printed} == set(expected)
        selected = {}
        for number, label in printed:
            error, call = resolve(data, output, int(number))
            assert error is None
            assert call.target_is_interaction_id
            assert call.target_str == expected[label][0]
            assert call.expected_interaction['screen'] == expected[label][1]
            selected[int(number)] = call.target_str
        seen.append(selected)
    assert seen[0] == seen[1]


@pytest.mark.parametrize('explicit_id', [False, True])
def test_same_screen_duplicate_labels_need_identity_not_position(explicit_id):
    rows = [('Same', 'topics', False, 'hud', 'first'),
            ('Same', 'topics', False, 'hud', 'second')]
    data = fmt.build_state_data(surface(rows, raw=not explicit_id))
    output = fmt.format_state_text(data, verbose=True)
    output['_data'] = data
    for number in (1, 2):
        error, call = resolve(data, output, number)
        if explicit_id:
            assert error is None and call.target_str == rows[number-1][4]
        else:
            assert error and error.get('_unmapped_numbered_button')


def test_equal_labels_on_different_screens_keep_their_ids():
    rows = [('Same', 'topics', False, 'left', 'first'),
            ('Same', 'topics', False, 'right', 'second')]
    data = fmt.build_state_data(surface(rows, raw=True))
    output = fmt.format_state_text(data, verbose=True)
    output['_data'] = data
    for number in (1, 2):
        error, call = resolve(data, output, number)
        assert error is None and call.target_str == rows[number-1][4]


def test_raw_explicit_ids_and_promoted_map_buttons_keep_their_targets():
    rows = [('Same', 'topics', False, 'hud', 'first'),
            ('Same', 'topics', False, 'hud', 'second')]
    state = surface(rows, raw=True, main_menu=True)
    for button, row in zip(state['screen']['buttons'], rows):
        button['id'] = row[4]
    for interaction in state['game_state']['interactions']:
        interaction['type'] = 'choice'  # Map buttons promoted by an adapter.
    data = fmt.build_state_data(state)
    output = fmt.format_state_text(data, verbose=False)
    output['_data'] = data
    for number in (1, 2):
        error, call = resolve(data, output, number)
        assert error is None and call.target_str == rows[number-1][4]
