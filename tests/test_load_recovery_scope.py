"""A title return is a lifecycle fact: loads and restored content resume play
without any latch to recover from, and a load never closes the stream."""
import time
from types import SimpleNamespace

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge, shim
from vnflight import bridge as bridge_module


def _kinds(client):
    return [row.get('type') for row in client.state()['transcript']]


@pytest.fixture
def loading(bridge, monkeypatch):
    clock = [time.monotonic()]
    monkeypatch.setattr(bridge_module, 'time', SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0], sleep=time.sleep))
    client = provision(bridge, 'owned-load-recovery')
    game = bridge.slots.get(client.credential.binding.slot_id)

    def event(kind, **fields):
        status, body = shim(client, 'POST', 'event', dict(type=kind, **fields))
        assert status == 200, body

    def load(nonce='slow-load'):
        command = dict(name='load', nonce=nonce, args={'slot': '1-owned'},
                       instance_id=game.instance_id, reset_generation=game.reset_generation)
        status, body = client._post('/command', command)
        assert status == 200, body
        status, body = shim(client, 'GET', 'command')
        assert status == 200 and body['command'] == command, body
        return command

    event('narration', text='Before loading')
    event('left_to_title')
    event('context', context='main_menu')
    state = client.state()
    assert state['status'] != 'ended' and 'game_terminal' not in state
    assert game._title_hold is True
    return SimpleNamespace(client=client, game=game, clock=clock, event=event, load=load)


def restored(p, kind):
    if kind == 'story':
        p.event('dialogue', character='Narrator', text='Restored story')
    else:
        request = dict(type='choice_request', id='restored-choice', choices=['Continue'])
        status, body = shim(p.client, 'POST', 'request', request)
        assert status == 200, body
    return p.client.state()


@pytest.mark.parametrize('kind', ['story', 'choice'])
@pytest.mark.parametrize('seconds', [0, 180])
def test_restored_content_after_a_delivered_load_confirms_gameplay_without_a_time_window(loading, kind, seconds):
    p = loading
    p.load()
    p.clock[0] += seconds
    state = restored(p, kind)
    assert 'game_terminal' not in state
    assert state['status'] == ('running' if kind == 'story' else 'waiting_for_input')
    assert state['end_reason'] is None
    assert state['context']['context'] == 'in_game'
    assert _kinds(p.client).count('gameplay_confirmed') == 1
    assert p.game._title_hold is False


@pytest.mark.parametrize('nonce', ['slow-load', 'unrelated-load'])
def test_a_load_failure_never_closes_the_stream_or_blocks_gameplay(loading, nonce):
    p = loading
    p.load('slow-load')
    p.event('command_result', command='load', nonce=nonce, success=False, error='Owned load failure')
    state = restored(p, 'choice')
    assert state['status'] == 'waiting_for_input'
    assert state['end_reason'] is None
    assert _kinds(p.client).count('gameplay_confirmed') == 1


@pytest.mark.parametrize('boundary', ['new_game', 'load_ready'])
def test_each_title_return_opens_a_new_pending_start(loading, boundary):
    p = loading
    command = p.load()
    if boundary == 'new_game':
        p.event('game_started')
    elif boundary == 'load_ready':
        p.event('game_resumed', reason='load', restore_id='owned-restore', command_nonce=command['nonce'])
        p.event('command_result', command='load', nonce=command['nonce'], success=True,
                slot='1-owned', restore_id='owned-restore')
        p.event('load_ready', restore_id='owned-restore', command_nonce=command['nonce'],
                screen_content=dict(screens=[], texts=['Loaded'], buttons=[]),
                game_state={}, pending_request=None)
    p.event('narration', text='A genuinely new playthrough')
    assert p.game._title_hold is False
    confirmed = _kinds(p.client).count('gameplay_confirmed')
    p.event('left_to_title')
    assert p.game._title_hold is True
    state = restored(p, 'choice')
    assert state['status'] == 'waiting_for_input'
    assert state['end_reason'] is None
    assert _kinds(p.client).count('gameplay_confirmed') == confirmed + 1
    assert p.game._title_hold is False


def test_external_load_retires_old_dispatch(loading):
    p = loading
    command = p.load()
    p.event('game_resumed', reason='load', restore_id='external-load')
    p.event('load_ready', restore_id='external-load', command_nonce=None,
            screen_content=dict(screens=[], texts=['Player loaded'], buttons=[]),
            game_state={}, pending_request=None)
    assert p.game.reset_generation != command['reset_generation']
    # A delayed old load cannot be replayed into the player's new timeline.
    status, body = shim(p.client, 'GET', 'command')
    assert status == 200 and body['command'] is None, body
    p.event('narration', text='New timeline genuinely ends')
    p.event('left_to_title')
    state = p.client.state()
    assert state['status'] != 'ended' and p.game._title_hold is True
