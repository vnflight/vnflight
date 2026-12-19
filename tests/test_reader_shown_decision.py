"""A restarted visual reader acts on the decision it was shown, like one that kept running."""
from types import SimpleNamespace as NS

import pytest

from credential_helpers import provision
from test_session_runtime import running_bridge  # noqa: F401  (fixture)
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.reader_continuation import attach_reader


def _row(identifier, label, screen="hub"):
    return dict(id=identifier, source="button", type="shop", display_label=label, label=label,
                screen=screen, enabled=True)


def _reader(peer, session_path):
    client = BridgeClient(peer.bridge_url, credential=peer.credential)
    client.session_runtime = NS(path=session_path, document={'reservations': {}})
    ctx = HandlerContext(client)
    attach_reader(ctx)
    return ctx


def _hub(game, key):
    rows = [_row(key, 'Enter')]
    game.push_event(dict(type='game_state', see_visuals=True, interactions=rows, screen_buttons=rows))


def _shown_door(running_bridge, tmp_path, name):
    peer = provision(running_bridge, name)
    game = running_bridge.slots.get(peer.credential.binding.slot_id)
    game.push_event(dict(type='context', context='in_game'))
    _hub(game, 'door-a')
    path = tmp_path / 'reader-session.json'
    ctx = _reader(peer, path)
    seen = handle_tool(ctx, 'state', {})
    assert 'Enter' in str(seen) and ctx.client.presented_decision
    assert path.with_suffix('.reader.json').is_file()
    return peer, game, path, ctx


@pytest.mark.parametrize('target', ['Enter', '1'])
@pytest.mark.parametrize('restart', [False, True])
def test_replacement_decision_behind_unread_story_refuses_after_restart(
        running_bridge, tmp_path, restart, target):
    peer, game, path, ctx = _shown_door(running_bridge, tmp_path, 'door-' + target)
    game.push_event(dict(type='narration', text='A stranger blocks the next door.'))
    _hub(game, 'door-b')
    if restart:
        ctx = _reader(peer, path)
    result = handle_tool(ctx, 'act', dict(target=target, wait=False))
    assert result.get('reason') == 'unread_story', result
    assert game.consume_command() is None


@pytest.mark.parametrize('target', ['Enter', '1'])
def test_restart_with_nothing_new_acts_on_the_shown_decision(running_bridge, tmp_path, target):
    peer, game, path, _ = _shown_door(running_bridge, tmp_path, 'same-' + target)
    ctx = _reader(peer, path)
    assert ctx.client.presented_decision
    result = handle_tool(ctx, 'act', dict(target=target, wait=False))
    command = game.consume_command()
    assert (command or {}).get('args', {}).get('id') == 'door-a', result


def test_unverified_restore_keeps_the_fence_but_not_the_numbered_table():
    from vnflight.presented_table import restore_shown_decision, shown_decision_snapshot
    shown = {'request_id': 'r1', 'decision': {'kind': 'screen', 'seq': 4}}
    saved = shown_decision_snapshot(NS(presented_decision=shown, last_shown_decision=shown['decision'],
                                       last_rendered_epoch=('game-1', 0)))
    client = NS(instance_id='game-2', _instance_reset_generation=0)
    restore_shown_decision(client, saved, verified=False)
    assert client.presented_decision is None
    assert client.last_shown_decision == shown['decision']
    assert client.last_rendered_epoch == ('game-1', 0)
    with pytest.raises(ValueError):
        restore_shown_decision(client, dict(saved, presented_decision=['not', 'a', 'table']))
