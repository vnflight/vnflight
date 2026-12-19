"""State reads preserve new-timeline story fetched while awaiting a command."""
import json

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge, shim
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, _observe_timeline_boundaries, handle_tool


@pytest.mark.parametrize('boundary_type,reason', [
    ('game_started', None), ('game_resumed', 'rollback'), ('game_resumed', 'load')])
def test_timeline_reset_keeps_unread_story_unless_a_load_abandons_it(boundary_type, reason):
    client = BridgeClient('http://127.0.0.1:1')  # No HTTP for this ownership test.
    ctx = HandlerContext(client)
    marker = dict(type=boundary_type, reason=reason, _seq=10,
                  _source_id='shim', _source_seq=90)
    fresh = dict(type='dialogue', text='Restored story', _seq=11)
    future = dict(type='dialogue', text='Already prefetched later', _seq=13)
    earlier = dict(type='dialogue', text='Shown before the marker', _seq=9)
    stale_menu = dict(type='choice_request', id='old-menu', _seq=8)
    client._hold_events([stale_menu, earlier, marker, fresh, future])
    _observe_timeline_boundaries(ctx, [marker, fresh])
    if reason == 'load':
        # A load abandons the story before it, and says so once.
        expected = [marker, fresh, future]
        assert client._load_parked_unread == [9]
    else:
        # A rollback or restart keeps it: a wait prints it ahead of the marker.
        expected = [earlier, marker, fresh, future]
        assert not getattr(client, '_load_parked_unread', None)
    assert client._prefetched_events == expected
    _observe_timeline_boundaries(ctx, [marker, fresh])
    assert client._prefetched_events == expected


def test_latest_boundary_keeps_unread_story_of_an_intermediate_timeline():
    client = BridgeClient('http://127.0.0.1:1')
    ctx = HandlerContext(client)
    events = [dict(type='game_started', _seq=2),
              dict(type='narration', text='Earlier run', _seq=3),
              dict(type='game_resumed', reason='rollback', _seq=4),
              dict(type='narration', text='Restored run', _seq=5)]
    client._hold_events(events)
    _observe_timeline_boundaries(ctx, events)
    assert client._prefetched_events == events


@pytest.mark.parametrize('command', ['start', 'rewind'])
@pytest.mark.parametrize('output_format', ['text', 'json'])
def test_command_prefetch_survives_state_then_wait(bridge, command, output_format):
    client = provision(bridge, 'owned-timeline-prefetch')
    ctx = HandlerContext(client, output_format=output_format)
    assert shim(client, 'POST', 'event', dict(type='narration', text='Old story'))[0] == 200
    client.poll(timeout=0)
    before = client.cursor
    nonce = 'owned-' + command
    assert client._post('/command', dict(name=command, nonce=nonce, args={}))[0] == 200
    assert shim(client, 'GET', 'command')[1]['command']['nonce'] == nonce
    assert shim(client, 'POST', 'event', dict(type='command_result', command=command,
        nonce=nonce, success=True))[0] == 200
    marker = dict(type='game_started') if command == 'start' else dict(type='game_resumed', reason='rollback')
    assert shim(client, 'POST', 'event', marker)[0] == 200
    for line in ['Fresh first line.', 'Fresh second line.']:
        assert shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text=line))[0] == 200
    assert shim(client, 'POST', 'request', dict(type='choice_request', id='new-menu',
        choices=['Continue', 'Wait']))[0] == 200

    receipt = client._wait_command_result(command, timeout=1, after_seq=before,
        match=lambda event: event.get('nonce') == nonce, command_nonce=nonce)
    assert receipt['success']
    held = list(client._prefetched_events)
    assert [e['text'] for e in held if e['type'] == 'dialogue'] == [
        'Fresh first line.', 'Fresh second line.']
    handle_tool(ctx, 'state', {})
    assert client._prefetched_events == held
    result = handle_tool(ctx, 'wait', dict(timeout=.2, _min_wait=0))
    # Both frontends deliver the buffered rows once and in the original order.
    text = result.get('text', '') if output_format == 'text' else json.dumps(result.get('story', []))
    assert text.count('Fresh first line.') == 1
    assert text.count('Fresh second line.') == 1
    assert text.index('Fresh first line.') < text.index('Fresh second line.')
    assert 'Old story' not in text
    assert not client._prefetched_events
