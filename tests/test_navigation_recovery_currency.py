"""Timeline navigation stays truthful after the story moved on.

An old back nonce must not re-present a dead menu, and a rewind made while
story was unread says so instead of silently stepping back from elsewhere.
"""
import threading
import time

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge, shim  # noqa: F401
from vnflight.handlers import HandlerContext, handle_tool


def _answer(client, name, respond):
    def run():
        for _ in range(500):
            _code, body = shim(client, 'GET', 'command')
            command = (body or {}).get('command') if isinstance(body, dict) else None
            if command and command.get('name') == name:
                respond(command)
                return
            time.sleep(.01)
    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_recovered_back_nonce_does_not_rebind_a_dead_menu(bridge):
    client = provision(bridge, 'back-nonce-currency')
    ctx = HandlerContext(client, output_format='text')
    shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='Pick a road.'))
    shim(client, 'POST', 'request', dict(type='choice_request', id='m1', choices=['Go left', 'Go right']))
    shim(client, 'POST', 'event', dict(type='screen_content', screens=['preferences'], texts=['Prefs'], buttons=[]))
    handle_tool(ctx, 'wait', dict(timeout=.3, _min_wait=0))

    def respond(command):
        shim(client, 'POST', 'event', {
            "type": "command_result", "command": "back", "nonce": command['nonce'],
            "instance_id": command["instance_id"], "reset_generation": command["reset_generation"],
            "success": True, "presentation_ready": True, "context": {"context": "in_game"},
            "screen_content": {"screens": ["choice"], "texts": [], "buttons": []},
            "game_state": {"interactions": [], "choices": ["Go left", "Go right"]},
            "pending_request": {"type": "choice_request", "id": "m1", "choices": ["Go left", "Go right"]}})
    thread = _answer(client, 'back', respond)
    first = handle_tool(ctx, 'back', {})
    thread.join()
    nonce = first.get('command_nonce') or first.get('nonce')
    shim(client, 'POST', 'event', dict(type='choice_made', request_id='m1', choice='Go left'))
    shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='You went left. Bandits!'))
    shim(client, 'POST', 'request', dict(type='choice_request', id='m2', choices=['Fight', 'Flee']))
    shim(client, 'POST', 'event', dict(type='game_state', interactions=[], choices=['Fight', 'Flee']))
    handle_tool(ctx, 'wait', dict(timeout=.3, _min_wait=0))
    assert client.last_choices == ['Fight', 'Flee']

    again = handle_tool(ctx, 'back', {'command_nonce': nonce})
    assert again.get('presentation_superseded') is True and not again.get('pending')
    assert client.last_choices == ['Fight', 'Flee']


@pytest.mark.parametrize('tool', ['rewind', 'advance'])  # advance reports unread story too
def test_rewind_over_unread_story_reports_it(bridge, tool):
    client = provision(bridge, tool + '-unread')
    ctx = HandlerContext(client, output_format='text')
    shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='SEEN line.'))
    shim(client, 'POST', 'request', dict(type='say_request', id='say-0'))
    handle_tool(ctx, 'wait', dict(timeout=.3, _min_wait=0))
    for i in (1, 2, 3):
        shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='UNREAD L%d.' % i))
    shim(client, 'POST', 'request', dict(type='say_request', id='say-3'))

    def respond(command):
        shim(client, 'POST', 'event', dict(type='command_result', command=tool,
                                           nonce=command['nonce'], success=True))
    thread = _answer(client, tool, respond)
    result = handle_tool(ctx, tool, {})
    thread.join()
    assert result['success'] is True and result['unread_story'] is True
    assert result['warning'].startswith('3 story line(s) were waiting to be delivered')


@pytest.mark.parametrize('tool', ['rewind', 'advance'])  # advance reports unread story too
def test_rewind_after_reading_everything_has_no_warning(bridge, tool):
    client = provision(bridge, tool + '-read')
    ctx = HandlerContext(client, output_format='text')
    shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='SEEN line.'))
    shim(client, 'POST', 'request', dict(type='say_request', id='say-0'))
    handle_tool(ctx, 'wait', dict(timeout=.3, _min_wait=0))

    def respond(command):
        shim(client, 'POST', 'event', dict(type='command_result', command=tool,
                                           nonce=command['nonce'], success=True))
    thread = _answer(client, tool, respond)
    result = handle_tool(ctx, tool, {})
    thread.join()
    assert result['success'] is True and not result.get('unread_story')


def test_repeated_rewind_delivers_each_landing_line(bridge):
    # A rewind's reply reads its own landing, so a second rewind straight
    # after it has nothing undelivered to report.
    client = provision(bridge, 'rewind-repeat')
    ctx = HandlerContext(client, output_format='text')
    shim(client, 'POST', 'event', dict(type='context', context='in_game'))
    for i in (1, 2, 3):
        shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='Line %d.' % i))
    handle_tool(ctx, 'wait', dict(timeout=.3, _min_wait=0))
    lines = iter(['Line 2.', 'Line 1.'])

    def respond(command):
        # Native rollback: receipt at execution, the rolled-back notice, the
        # previous Say re-running, and the landing's frame (both naming the
        # rewind command, as the shim does).
        shim(client, 'POST', 'event', dict(type='command_result', command='rewind',
                                           nonce=command['nonce'], success=True))
        shim(client, 'POST', 'event', dict(type='game_resumed', reason='rollback',
                                           rewind_nonce=command['nonce']))
        shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text=next(lines)))
        shim(client, 'POST', 'event', dict(type='game_state', playback_status=dict(
            pause_reason='held_for_advance', line_awaits_click=True, rewind_nonce=command['nonce'])))
    results = []
    for _ in range(2):
        thread = _answer(client, 'rewind', respond)
        results.append(handle_tool(ctx, 'rewind', {}))
        thread.join()
    assert results[0]["success"] is True and not results[0].get("unread_story")
    assert "Line 2." in results[0]["text"]
    assert results[1]["success"] is True and not results[1].get("unread_story")
    assert "warning" not in results[1] and "Line 1." in results[1]["text"]


def test_rewind_after_reading_the_landing_line_has_no_warning(bridge):
    client = provision(bridge, 'rewind-read-landing')
    ctx = HandlerContext(client, output_format='text')
    for i in (1, 2):
        shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='Line %d.' % i))
    handle_tool(ctx, 'wait', dict(timeout=.3, _min_wait=0))

    def respond(command):
        shim(client, 'POST', 'event', dict(type='command_result', command='rewind',
                                           nonce=command['nonce'], success=True))
        shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='Line 1.'))
    for _ in range(2):
        thread = _answer(client, 'rewind', respond)
        result = handle_tool(ctx, 'rewind', {})
        thread.join()
        assert result["success"] is True and not result.get("unread_story")
        handle_tool(ctx, 'wait', dict(timeout=.3, _min_wait=0))  # read where it landed


def test_an_old_rewind_does_not_hide_a_later_unread_line(bridge):
    client = provision(bridge, 'rewind-stale-landing')
    ctx = HandlerContext(client, output_format='text')
    shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='Line 1.'))
    shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='Line 2.'))
    handle_tool(ctx, 'wait', dict(timeout=.3, _min_wait=0))

    def respond(command):
        shim(client, 'POST', 'event', dict(type='command_result', command='rewind',
                                           nonce=command['nonce'], success=True))
        shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='Line 1.'))
    thread = _answer(client, 'rewind', respond)
    handle_tool(ctx, 'rewind', {})
    thread.join()
    handle_tool(ctx, 'wait', dict(timeout=.3, _min_wait=0))  # the landing line is read
    shim(client, 'POST', 'event', dict(type='dialogue', character='Guide', text='A new reply.'))
    thread = _answer(client, 'rewind', respond)
    result = handle_tool(ctx, 'rewind', {})
    thread.join()
    assert result['unread_story'] is True and result['warning'].startswith('1 story line(s)')


def test_story_delivered_by_an_act_is_not_unread():
    from vnflight.client import BridgeClient
    from vnflight.handlers import _undelivered_story_count
    client = BridgeClient('http://127.0.0.1:1')
    client.cursor = 10
    row = dict(type='dialogue', character='Guide', text='Already printed by act.', _seq=11, action_id=7)
    client.state = lambda: dict(transcript=[row])
    client._record_delivered_action_events([(7, 11)])
    assert _undelivered_story_count(HandlerContext(client)) == 0


def test_one_delivery_rule_for_withholding_and_rewind():
    """_decision_prefix_delivered and the rewind count agree row by row."""
    from vnflight.client import BridgeClient
    from vnflight.handlers import _decision_prefix_delivered, _story_row_delivered, _undelivered_story_count
    client = BridgeClient('http://127.0.0.1:1')
    client.cursor = 10
    rows = [dict(type='dialogue', character='A', text='seen', _seq=9),
            dict(type='dialogue', character='A', text='act-delivered', _seq=11, action_id=7),
            dict(type='dialogue', character='A', text='waiting', _seq=12)]
    client.state = lambda: dict(transcript=rows)
    client._record_delivered_action_events([(7, 11)])
    ctx = HandlerContext(client)
    assert [_story_row_delivered(ctx, row) for row in rows] == [True, True, False]
    assert _undelivered_story_count(ctx) == 1
    menu = dict(type='choice_request', id='m', _seq=13)
    assert not _decision_prefix_delivered(ctx, dict(transcript=rows, pending_request=menu))
    client.cursor = 12
    assert _undelivered_story_count(ctx) == 0
    assert _decision_prefix_delivered(ctx, dict(transcript=rows, pending_request=menu))
