"""Transcript edit markers and JSON sections follow the existing public surface."""
from types import SimpleNamespace
import time

import pytest

from vnflight import format as fmt
from vnflight import handlers
from vnflight.bridge import GameState
from test_handlers import MockClient, MockWaitResult


@pytest.mark.parametrize('kind', ['dialogue', 'narration'])
@pytest.mark.parametrize('proven', [False, True])
def test_transcript_and_wait_agree_on_native_edit_marker(kind, proven):
    state = GameState()
    speaker = {'character': 'Ada'} if kind == 'dialogue' else {}
    state.push_event(dict(type=kind, story_id='first', text='The door was red.', **speaker))
    change = dict(type=kind, story_id='second', extends='first',
                  text='The door was blue.', **speaker)
    if proven:
        change.update(text='The door was red. It opened.', append_text=' It opened.')
    state.push_event(change)
    events = state.get_transcript()
    client = SimpleNamespace(transcript=lambda last=20: events[-last:])
    history = handlers.handle_transcript(handlers.HandlerContext(client), {'last': 20})
    wait = fmt.format_wait_text(fmt.build_wait_data(events))
    assert ('[revised]' in history['text']) is (not proven)
    assert ('[revised]' in wait['text']) is (not proven)
    assert len(handlers._rendered_transcript_entries(events)) == 2
    assert [e['_seq'] for e in events] == [1, 2]
    assert 'The door was red.' in history['text']
    assert ('The door was blue.' if not proven else ' It opened.') in history['text']


@pytest.mark.parametrize('kind', ['dialogue', 'narration'])
@pytest.mark.parametrize('colour', [False, True])
def test_edit_marker_preserves_user_and_speaker_prefixes(kind, colour):
    event = dict(type=kind, character='Ada', user_initiated=True, text='Updated.', extends='old')
    rendered = fmt.format_event(event, colour=colour)
    assert '[user]' in rendered and '[revised] Updated.' in rendered
    if kind == 'dialogue':
        assert '[Ada]' in rendered
    event.update(append_text='New words')
    rendered = fmt.format_event(event, colour=colour)
    assert 'New words' in rendered and '[revised]' not in rendered


def test_actual_wait_json_omits_duplicate_action_and_keeps_numeric_binding():
    choice = dict(source='choice', type='choice', id='go', index=1,
                  display_label='Go', label='Go', disabled=False)
    button = dict(source='button', type='button', id='rest', index=17,
                  display_label='Rest', label='Rest', category='other', action_names=['Return'])
    raw = dict(type='choice_request', id='menu', choices=[dict(label='Go', id='go')],
               interactions=[choice, button])
    client = MockClient()
    client._pending = raw
    client._game_state = dict(screen_buttons=[button], interactions=[choice, button], choices=['Go'])
    client._state = dict(status='waiting_for_input', pending_request=raw, game_state=client._game_state)
    client._wait_result = MockWaitResult(pending=raw)
    ctx = handlers.HandlerContext(client, output_format='json')
    result = handlers.handle_wait(ctx, {'timeout': 0, 'format': 'json'})
    assert 'buttons' not in result
    assert result['pending']['actions'][0]['index'] == 2
    assert [(row['number'], row['label']) for row in result['controls']] == [(1, 'Go'), (2, 'Rest')]
    assert result['controls'][1]['id'] == 'rest'
    client._act_result = dict(ok=True, resolved_as='button', matched='Rest', interaction_id='rest')
    handlers.handle_act(ctx, dict(target='2', wait=False, _result_deadline=time.monotonic()+1))
    assert [target for name, target in client.action_calls if name == 'act'] == ['rest']


def test_json_button_sections_keep_distinct_same_labels_and_disabled_info():
    data = dict(story=[], pending=dict(type='choice', choices=[], actions=[
        dict(id='first', label='Same', category='other', index=1)]), buttons=[
            dict(id='first', label='Same', _category='other', index=7),
            dict(id='second', label='Same', _category='other', index=8),
            dict(id='disabled', label='Unavailable', _category='other', disabled=True),
            dict(id='information', label='Day 1', _category='info')])
    text = fmt.format_wait_text(data)
    result = fmt.format_wait_text(data, fmt='json')
    assert result['buttons']['other'] == ['Same', 'Unavailable (disabled)']
    assert result['buttons']['info'] == ['Day 1']
    assert result['controls'] == text['controls']
    assert [(row['number'], row['id']) for row in result['controls']] == [(1, 'first'), (2, 'second')]


def test_json_obeys_the_same_covered_surface_sections_as_text():
    data = dict(story=[], _overlay_active=True,
                pending=dict(type='choice', choices=[dict(label='Hidden')]),
                buttons=[dict(id='close', label='Close', _category='other')])
    text = fmt.format_wait_text(data)
    result = fmt.format_wait_text(data, fmt='json')
    assert 'pending' not in result
    assert result['buttons'] == {'other': ['Close']}
    assert result['controls'] == text['controls']


def test_live_menu_json_keeps_native_information_without_repeating_actions():
    from test_autoskip_handover import pipeline, Container, Button, ChoiceReturn

    p = pipeline()
    p.ns['vnf_player'].auto_skip_single_choice = False
    NullAction = type('NullAction', (), {})
    SetField = type('SetField', (), {})
    observed = []

    def native(items):
        tree = Container(Button('Day 2', NullAction()), Button('Rest', SetField()))
        tree.modal = False
        p.screens['hud'] = tree
        scraped = dict(texts=[], choices=[], value_map={}, buttons=[])
        p.ns['_vnf_walk_screen'](tree, scraped)
        for button in scraped['buttons']:
            button['screen'] = 'hud'
        p.ns['_vnf_push_game_state'](scraped, [], [], inventory_stats=([], {}, 10.0))
        raw = p.bridge.get_state()
        assert any(row['type'] == 'info' and row.get('display_label') == 'Day 2'
                   for row in raw['game_state']['interactions'])
        client = MockClient()
        client._state = raw
        client._pending = raw['pending_request']
        client._game_state = raw['game_state']
        client._screen = raw.get('screen')
        client._wait_result = MockWaitResult(pending=client._pending, screen=client._screen)
        result = handlers.handle_wait(handlers.HandlerContext(client, output_format='json'),
                                      {'timeout': 0, 'format': 'json'})
        summaries = [label for labels in result['buttons'].values() for label in labels]
        assert any(label.startswith('Day 2') for label in summaries)
        assert not any(label.startswith('Rest') for label in summaries)
        assert [(row['number'], row['label']) for row in result['controls']] == [
            (1, 'Continue'), (2, 'Rest')]
        observed.append(result)
        return 0

    # This fixture models the SDK renderer; the missing widget is clipped.
    p.ns['_vnf_sdk_display_menu'] = p.ns['_vnf_original_display_menu'] = native
    p.ns['_vnf_make_menu_wrapper'](native)([('Continue', ChoiceReturn(0))])
    assert len(observed) == 1
