"""Documented CLI and MCP flows share selectors and history rendering."""
import copy
import json

import pytest

from vnflight import cli, handlers
from test_handlers import MockClient


@pytest.mark.parametrize('via_command', [False, True])
def test_unknown_save_selector_is_refused_without_writing(via_command):
    client = MockClient()
    ctx = handlers.HandlerContext(client)
    result = handlers.handle_tool(ctx, 'command' if via_command else 'save',
        {'name': 'save', 'args': {'slot_name': 'important'}} if via_command else {'slot_name': 'important'})
    assert result['reason'] == 'invalid_save_arguments'
    assert result['mutation_may_have_applied'] is False and not client.calls


def test_games_consumes_the_cli_envelope_once():
    ctx = handlers.HandlerContext(MockClient())
    ctx.hooks.run_cli = lambda *args, **kwargs: dict(ok=True,
        output=json.dumps({'games': [{'id': 'owned', 'title': 'Owned game'}]}))
    result = handlers.handle_tool(ctx, 'games', {})
    assert result['games'] == [{'id': 'owned', 'title': 'Owned game'}]


@pytest.mark.parametrize('command', ['save', 'load'])
@pytest.mark.parametrize('slot', ['3', '007', 'true', '1.2', 'null'])
def test_cmd_save_selector_remains_text_through_dispatch(monkeypatch, command, slot):
    from test_cli import _stub_handle_tool, FakeClientState
    calls = _stub_handle_tool(monkeypatch, dict(success=True))
    args = cli.build_parser().parse_args(['cmd', command, 'slot=' + slot])
    assert cli.cmd_cmd(args, FakeClientState()) == 0
    assert calls[0][0] == 'command' and calls[0][1]['args'] == {'slot': slot}
    assert cli._parse_cmd_args(['count=3'], command=command) == {'count': 3}


def transcript_client(events):
    client = MockClient()
    client.transcript = lambda last=20, **kw: copy.deepcopy(events if last == 0 else events[-last:])
    return client


@pytest.mark.parametrize('direction', ['before', 'after'])
def test_empty_page_preserves_cursor_and_distinguishes_history_boundary(direction):
    ctx = handlers.HandlerContext(transcript_client([
        dict(type='narration', text='One', _seq=1), dict(type='narration', text='Two', _seq=2)]))
    current = handlers.handle_transcript(ctx, {})
    cursor = current['first_cursor' if direction == 'before' else 'last_cursor']
    result = handlers.handle_transcript(ctx, {direction: cursor})
    assert 'empty transcript' not in result['text']
    assert result['first_cursor'] == result['last_cursor'] == cursor
    assert result['has_more_before'] is (direction == 'after')
    assert result['has_more_after'] is (direction == 'before')


def test_cli_history_uses_occurrences_and_never_repeats_overlay_controls(monkeypatch, capsys):
    from test_cli import FakeClientState, _wait_args
    event = dict(type='screen_content', screens=['terminal'], overlay_screens=['terminal'],
        passive_overlay_snapshot=True, interactions=[dict(type='button', label='CLOSE', id='close')])
    events = [dict(event, _seq=1, texts=['One'], overlay_texts=['One'], passive_overlay_delta=['One']),
              dict(event, _seq=2, texts=['One', 'Two'], overlay_texts=['One', 'Two'], passive_overlay_delta=['Two']),
              dict(type='narration', text='Repeated story.', _seq=3),
              dict(type='narration', text='Repeated story.', _seq=4)]
    client = transcript_client(events)
    monkeypatch.setattr(cli, '_make_session', lambda *a: client)
    assert cli.cmd_history(_wait_args(all=True, first=None, last=None), FakeClientState()) == 0
    text = capsys.readouterr().out
    assert text.count('One') == text.count('Two') == 1 and 'CLOSE' not in text
    assert text.count('Repeated story.') == 2


def test_raw_command_rejects_self_before_python_argument_binding():
    client = MockClient()
    result = handlers.handle_command(handlers.HandlerContext(client), dict(name='get_stats', args={'self': 1}))
    assert 'reserved' in result['error'] and not client.calls


@pytest.mark.parametrize('name', [[], {}, None, '', 3])
def test_public_command_type_is_checked_before_command_specific_rules(name):
    client = MockClient()
    result = handlers.handle_tool(handlers.HandlerContext(client), 'command', dict(name=name, args={}))
    assert result['reason'] == 'invalid_arguments' and not client.calls
