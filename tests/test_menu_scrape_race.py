"""A menu shown before its screen scrape stays actable by number after it (seen in Slay the Princess).

The bridge publishes a choice request ({id, label} rows plus interactions)
before the shim's game_state scrape of the same menu, which lists plain labels.
A wait that returns in that gap shows the menu from the request; the agent's
act(N) arrives after the scrape. Nothing the agent saw changed.
"""
import os

from test_handlers import ScriptedBridgeClient
from vnflight import handlers
from vnflight.presentation import copy_presentation, set_presentation

LABELS = ['Ask about the door', 'Ask about the key', 'Ask about the lamp', 'Open the door', 'Leave']
REQUEST_ID = 'menu-race'


def _request(labels=LABELS):
    return {'type': 'choice_request', 'id': REQUEST_ID, 'interaction_owner': '1:3', 'timeline_serial': 1,
            'choices': [{'id': str(n), 'label': label} for n, label in enumerate(labels, 1)],
            'interactions': [_choice(n, label) for n, label in enumerate(labels, 1)]}


def _choice(number, label):
    return {'id': str(number), 'source': 'choice', 'type': 'choice', 'display_label': label,
            'index': number, 'choice_index': number, 'screen': '', 'disabled': False, 'caption': False}


_AUTO = {'id': '_focus_list:Auto forward', 'source': 'button', 'type': 'other',
         'display_label': 'Auto forward', 'index': 1, 'binding_revision': 7, 'disabled': False}


def _stale_scrape():
    # The previous menu's scrape: no choice rows, no owning request yet.
    return {'type': 'game_state', 'choice_request_id': None, 'interaction_owner': '1:3',
            'timeline_serial': 1, 'interactions': [_AUTO]}


def _menu_scrape(labels=LABELS):
    return {'type': 'game_state', 'choice_request_id': REQUEST_ID, 'interaction_owner': '1:3',
            'timeline_serial': 1, 'choices': list(labels),
            'interactions': [_choice(n, label) for n, label in enumerate(labels, 1)] + [_AUTO]}


def _shown_before_the_scrape():
    client = ScriptedBridgeClient(
        state={'game_state': _stale_scrape(), 'pending_request': _request(), 'status': 'playing'},
        transcript=[{'type': 'dialogue', 'who': 'Guide', 'text': 'Choose.', '_seq': 11},
                    dict(_request(), _seq=12)])
    client.cursor = 10
    ctx = handlers.HandlerContext(client)
    shown = handlers.handle_wait(ctx, {'timeout': 1})
    text = handlers.render_tool_result_text(handlers.strip_internal_result_fields(shown))
    assert '3: Ask about the lamp' in text
    return client, ctx


def _act(client, ctx, target='3'):
    client.script_state.pop('decision', None)
    result = handlers.handle_act(ctx, {'target': target, 'wait': False})
    commands = [payload for path, payload in client.http_posts if path.endswith('/command')]
    return result, commands


def test_the_number_shown_before_the_scrape_still_acts_after_it():
    client, ctx = _shown_before_the_scrape()
    client.script_state['game_state'] = _menu_scrape()
    result, commands = _act(client, ctx)
    assert result.get('reason') is None, result
    assert len(commands) == 1
    assert commands[0]['args']['index'] == 3
    assert commands[0]['args']['label'] == 'Ask about the lamp'


def test_a_real_change_at_that_number_still_refuses():
    client, ctx = _shown_before_the_scrape()
    changed = LABELS[:2] + ['Blow out the lamp'] + LABELS[3:]
    client.script_state['game_state'] = _menu_scrape(changed)
    client.script_state['pending_request'] = _request(changed)
    result, commands = _act(client, ctx)
    assert result.get('reason') == 'stale_numbered_surface', result
    assert commands == []


def test_the_raw_policy_still_refuses_any_surface_change(monkeypatch):
    monkeypatch.setitem(os.environ, 'VNFLIGHT_ACT_SAMENESS', 'raw')
    client, ctx = _shown_before_the_scrape()
    client.script_state['game_state'] = _menu_scrape()
    result, commands = _act(client, ctx)
    assert result.get('reason') == 'stale_numbered_surface', result
    assert commands == []


def test_copying_a_presentation_carries_its_binding_evidence():
    source = {'_decision_interactions': [_choice(1, 'A')]}
    set_presentation(source, snapshot={'s': 1}, decision={'surface': 'x'})
    target = {'_interactions': [_AUTO]}
    copy_presentation(target, source)
    assert target['_decision_interactions'] == [_choice(1, 'A')]
    assert target['_presentation']['decision'] == {'surface': 'x'}
