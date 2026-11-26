"""A state snapshot cannot present a decision ahead of its unread question."""
import json

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge, shim
from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text
from vnflight import format as vnflight_format


@pytest.mark.parametrize('output_format', ['text', 'quiet', 'json'])
@pytest.mark.parametrize('brief', [True, False])
@pytest.mark.parametrize('prefetched', [False, True])
def test_state_defers_decision_until_its_story_is_read(bridge, output_format, brief, prefetched, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    client = provision(bridge, 'owned-prefix-order')
    ctx = HandlerContext(client, output_format=output_format)
    for line in ['The bridge is out. Swim across or take the long road?',
                 'Choose quickly; the river is rising.']:
        assert shim(client, 'POST', 'event', dict(type='dialogue', character='Guard', text=line))[0] == 200
    assert shim(client, 'POST', 'request', dict(type='choice_request', id='river',
        choices=['Swim across', 'Take the long road']))[0] == 200
    if prefetched:
        client._hold_events(client.poll(timeout=0))
    cursor, held = client.cursor, list(client._prefetched_events)

    state = handle_tool(ctx, 'state', dict(brief=brief))
    assert not state.get('pending') and not state.get('buttons') and not state.get('controls')
    assert state['unread_story'] is True
    assert 'wait()' in render_tool_result_text(state)
    assert client.cursor == cursor and client._prefetched_events == held
    assert client.presented_decision is None

    # A short wait on a loaded bridge can spend its budget on the read and
    # deliver nothing. That reply must still defer the decision to its story
    # and keep every held row; the agent then waits again.
    for _ in range(20):
        read = handle_tool(ctx, 'wait', dict(timeout=.2, _min_wait=0))
        story = json.dumps(read.get('story')) if output_format == 'json' else read.get('text', '')
        if 'The bridge is out.' in story:
            break
        # A deferral delivers none of the held story, or a later reply repeats it.
        assert 'Choose quickly;' not in story, read
        assert read.get('unread_story') is True, read
        assert not read.get('pending') and not read.get('controls'), read
        assert client.cursor == cursor and client._prefetched_events == held
        assert client.presented_decision is None
    assert story.count('The bridge is out.') == 1
    assert story.count('Choose quickly;') == 1
    assert story.index('The bridge is out.') < story.index('Choose quickly;')
    assert read.get('pending'), read
    # Reading the prefix unlocks the same decision; state does not loop.
    current = handle_tool(ctx, 'state', dict(brief=brief))
    assert not current.get('unread_story')
    assert current.get('pending') and len(current['controls']) == 2
    assert client.presented_decision['request_id'] == 'river'


def test_later_story_does_not_hide_an_earlier_decision(bridge):
    client = provision(bridge, 'owned-prefix-floor')
    ctx = HandlerContext(client)
    assert shim(client, 'POST', 'request', dict(type='choice_request', id='menu',
        choices=['First', 'Second']))[0] == 200
    assert shim(client, 'POST', 'event', dict(type='narration', text='Later observation'))[0] == 200
    state = handle_tool(ctx, 'state', {})
    assert state.get('pending') and len(state['controls']) == 2
    assert not state.get('unread_story')


def test_start_marker_without_story_does_not_hide_first_decision(bridge):
    client = provision(bridge, 'owned-prefix-start')
    ctx = HandlerContext(client)
    assert shim(client, 'POST', 'event', dict(type='game_started'))[0] == 200
    assert shim(client, 'POST', 'request', dict(type='choice_request', id='first',
        choices=['Begin', 'Inspect']))[0] == 200
    state = handle_tool(ctx, 'state', {})
    assert state.get('pending') and len(state['controls']) == 2
    assert not state.get('unread_story')


@pytest.mark.parametrize('output_format', ['text', 'quiet', 'json'])
@pytest.mark.parametrize('expired', [False, True])
def test_advance_refusal_cannot_present_a_cached_menu_ahead_of_its_story(output_format, expired, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    import time
    from test_public_play_properties import play_session
    from vnflight.handlers import _recover_advance_menu_race

    with play_session() as (ctx, delivered):
        ctx.output_format = output_format
        if expired:
            # The final state read has happened, but the command used its whole
            # budget. Its pending cache alone is not a delivery receipt.
            ctx.client.state()
            result = _recover_advance_menu_race(ctx, dict(success=False,
                error='A choice request is active; use act().', reason='choice_active'),
                dict(_result_deadline=time.monotonic() - 1), command_name='advance')
        else:
            result = handle_tool(ctx, 'advance', dict(timeout=4))
        assert result['success'] is False
        assert not result.get('pending') and not result.get('buttons') and not result.get('controls')
        assert 'wait()' in result['pacing_guidance']
        assert delivered.empty()

        # As above: a short wait may spend its budget on a slow read and defer.
        for _ in range(20):
            read = handle_tool(ctx, 'wait', dict(timeout=.2, _min_wait=0))
            story = json.dumps(read.get('story')) if output_format == 'json' else read.get('text', '')
            if 'Playing' in story:
                break
            assert read.get('unread_story') is True, read
            assert not read.get('pending') and not read.get('controls'), read
            assert delivered.empty()
        assert story.count('Playing') == 1 and len(read['controls']) == 2
        current = handle_tool(ctx, 'state', {})
        assert len(current['controls']) == 2 and not current.get('unread_story')
        acted = handle_tool(ctx, 'act', dict(target='2', wait=False))
        assert not acted.get('error') and acted.get('ok') is not False
        assert delivered.get(timeout=5) == (1, '2')
