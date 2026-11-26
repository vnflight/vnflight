"""Resolve numbers parsed from public handler text, not private projections."""
import copy
import re

import pytest

from vnflight import handlers
from test_handlers import MockClient, MockWaitResult


def menu_state(compact=False, partial=False, reverse=False, category_source='game_state'):
    labels = ['Go left', 'Go right']
    buttons = [
        dict(id='hud:ada', label='Talk to Ada', index=3, screen='hud',
             actions=['Function'], _category='people'),
        dict(id='hud:sword', label='Sword', index=4, screen='hud',
             actions=['Function'], _category='equipment'),
    ]
    if partial:
        buttons = [dict(b, id='hud:' + label.lower(), label=label, _category='topics')
                   for b, label in zip(buttons, ['Journal', 'Map'])]
    elif reverse:
        buttons = [dict(b, _category='topics') for b in buttons]
    interactions = [dict(source='choice', type='choice', id='choice:%s' % i,
                         index=i, display_label=label)
                    for i, label in enumerate(labels, 1)]
    extras = [dict(source='button', type='other', category=b['_category'],
                   id=b['id'], index=b['index'], display_label=b['label'],
                   screen='hud', action_names=['Function']) for b in buttons]
    if partial:
        extras = extras[:1]
    if reverse:
        extras.reverse()
    raw = dict(status='waiting_for_input',
               pending_request=dict(type='choice_request', id='menu', choices=labels),
               game_state=dict(choices=labels, interactions=interactions + extras,
                               screen_buttons=buttons), screen={})
    raw[category_source]['button_categories'] = {
        'equipment': {'header': 'Equipment', 'compact': compact},
        'people': {'header': 'People'}, 'topics': {'header': 'Topics'},
    }
    return raw


def read_menu(raw, verbose, reader):
    client = MockClient()
    client._state = copy.deepcopy(raw)
    client._pending = client._state['pending_request']
    client._game_state = client._state['game_state']
    client._screen = client._state['screen']
    client._wait_result = MockWaitResult(pending=client._pending)
    ctx = handlers.HandlerContext(client)
    if reader == 'wait':
        rendered = handlers.handle_wait(ctx, {'timeout': 0, 'verbose': verbose})
    else:
        rendered = handlers.handle_state(ctx, {'brief': not verbose})
    return ctx, rendered


@pytest.mark.parametrize('verbose', [False, True])
@pytest.mark.parametrize('reader', ['state', 'wait'])
@pytest.mark.parametrize('compact,partial,reverse', [
    (False, False, False), (True, False, False),
    (False, True, False), (False, False, True),
])
@pytest.mark.parametrize('category_source', ['game_state', 'screen', 'pending_request'])
def test_displayed_button_numbers_never_dispatch_a_different_control(
        verbose, reader, compact, partial, reverse, category_source):
    raw = menu_state(compact, partial, reverse, category_source)
    _, rendered = read_menu(raw, verbose, reader)
    text = handlers.render_tool_result_text(rendered)
    numbered = [(int(n), label) for n, label in re.findall(r'^\s*(\d+): (.+)$', text, re.M)]
    assert numbered, rendered
    assert len({n for n, _ in numbered}) == len(numbered), text
    expected = {b['label']: b['id'] for b in raw['game_state']['screen_buttons']}
    if compact:
        assert not any(label == 'Sword' for _, label in numbered), text
    assert any(label in expected for _, label in numbered), text
    if partial and verbose and reader == 'state':
        assert (4, 'Map') in numbered, text
    for number, label in numbered:
        if label not in expected:
            continue
        ctx, _ = read_menu(raw, verbose, reader)
        result = handlers.handle_act(ctx, {'target': str(number), 'wait': False})
        if partial and label == 'Map':
            # A legacy screen-only row can outlive canonical interactions.
            # Its number must stay 4 and fail closed, never select Journal.
            assert not result.get('ok'), result
            assert not [call for call in ctx.client.action_calls if call[0] == 'act']
            continue
        assert result.get('ok'), result
        assert [call for call in ctx.client.action_calls if call[0] == 'act'] == [
            ('act', expected[label])], (text, result, ctx.client.action_calls)


def test_projecting_indices_does_not_reenable_a_disabled_interaction():
    raw = menu_state()
    raw['game_state']['interactions'][-1]['disabled'] = True
    _, rendered = read_menu(raw, True, 'state')
    text = handlers.render_tool_result_text(rendered)
    assert not re.search(r'^\s*\d+: Sword', text, re.M), text
    assert 'Sword' in text and 'disabled' in text, text


def test_pending_category_metadata_is_shared_with_button_rendering():
    from vnflight.format import format_wait_text, format_state_text
    data = {'pending': {'type': 'choice', 'choices': [{'label': 'Locked', 'disabled': True}],
                        '_button_categories': {'custom': {'header': 'Custom', 'compact': True}}},
            'buttons': [dict(id='a', label='Alpha', category='custom'), dict(id='b', label='Beta', category='other')]}
    for result in (format_wait_text(data), format_state_text(data, verbose=True)):
        text = handlers.render_tool_result_text(result)
        assert re.findall(r'^\s*(\d+): (.+)$', text, re.M) == [('1', 'Beta')], text
        assert [(r['number'], r['id']) for r in result['controls']] == [(1, 'b')]


def test_numeric_choice_refuses_an_id_belonging_to_a_different_displayed_label():
    raw = menu_state()
    raw['pending_request']['choices'] = [
        {'id': 'choice:2', 'label': 'Go left'},
        {'id': 'choice:1', 'label': 'Go right'},
    ]
    raw['pending_request']['full_items'] = [
        {'label': label, 'is_caption': False, 'is_disabled': False}
        for label in ('Go left', 'Go right')
    ]
    raw['game_state']['choices'] = raw['pending_request']['choices']
    ctx, rendered = read_menu(raw, True, 'state')
    assert '1: Go left' in handlers.render_tool_result_text(rendered)
    result = handlers.handle_act(ctx, {'target': '1', 'wait': False})
    assert not result.get('ok') and result.get('reason') == 'numbered_identity_mismatch'
    assert not [call for call in ctx.client.action_calls if call[0] == 'act']


@pytest.mark.parametrize('reader', ['state', 'wait'])
@pytest.mark.parametrize('enabled', [False, True])
def test_promoted_actions_share_the_presented_numbering(reader, enabled):
    """A label-only Help must not steal Map's number in the act table."""
    from vnflight.format import build_state_data, format_state_text, format_wait_text
    raw = menu_state()
    choice = dict(source='choice', type='choice', id='choice:talk',
                  display_label='Talk', disabled=not enabled)
    buttons = [dict(id='hud:' + name.lower(), label=name, screen='hud',
                    actions=['Function']) for name in ('Help', 'Map', 'Journal', 'Rest')]
    interactions = [choice] + [dict(source='button', type='other', id=b['id'],
        display_label=b['label'], promoted=b['label'] == 'Help') for b in buttons[:3]]
    raw['pending_request'].update(choices=[choice], interactions=interactions)
    raw['game_state'].update(choices=[choice], interactions=interactions, screen_buttons=buttons)
    ctx, rendered = read_menu(raw, True, reader)
    text = handlers.render_tool_result_text(rendered)
    displayed = [(int(n), label) for n, label in re.findall(r'^\s*(\d+): (.+)$', text, re.M)]
    rows = rendered['controls']
    assert [(r['number'], r['label']) for r in rows] == displayed, (text, rows)
    assert len(set(n for n, _ in displayed)) == len(displayed)
    assert (1 + enabled, 'Map') in displayed
    result = handlers.handle_act(ctx, {'target': str(1 + enabled), 'wait': False})
    assert result.get('ok'), result
    assert [call for call in ctx.client.action_calls if call[0] == 'act'] == [('act', 'hud:map')]
    data = build_state_data(raw)
    json_result = (format_state_text(data, verbose=True, fmt='json') if reader == 'state'
                   else format_wait_text(data, fmt='json'))
    projected = {r['number']: r['id'] for r in json_result['controls']}
    assert projected[1 + enabled] == 'hud:map'
    for row in json_result['pending']['actions']:
        if row.get('index') is not None:
            assert projected[row['index']] == row['id']
