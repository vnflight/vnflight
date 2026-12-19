"""CLI restart and an existing client must retain the same interrupted act."""
from argparse import Namespace

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge
from test_load_readiness_bridge import ready
from vnflight import cli
from vnflight.client import BridgeClient
from vnflight.lib import ClientState


@pytest.mark.parametrize('entry', ['existing_client', 'new_cli'])
@pytest.mark.parametrize('dispatched', [False, True])
def test_load_between_cli_calls_keeps_act_observation_without_replaying_input(bridge, tmp_path, monkeypatch, entry, dispatched):
    client = provision(bridge, 'owned-timeline-continuation')
    game = bridge.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type='game_state', interactions=[dict(id='owned-control', source='button',
        type='other', index=1, display_label='Owned control', screen='owned', binding_revision=1)]))
    game.push_event(dict(type='narration', text='Before the load'))
    assert client.state()['instance_id'] == game.instance_id
    accepted = client.act_transaction('owned-control', action_nonce='in-flight')
    assert accepted['transaction_state'] == 'accepted'
    if dispatched:
        assert game.consume_command()['nonce'] == 'in-flight'
    client.cursor = game.event_counter
    client._hold_events([dict(type='narration', text='Abandoned held row', _seq=client.cursor)])
    client.last_request_id = 'old-request'
    client.presented_decision = dict(request_id='old-request')
    payload = dict(client._accepted_act_commands)
    started = dict(client._action_nonce_started)
    cli._save_session(client, Namespace(), ClientState(str(tmp_path / 'continuation')))

    boundary = game.push_event(dict(type='game_resumed', reason='load', restore_id='restore-1'))
    game.push_event(ready(nonce=None))
    game.push_event(dict(type='narration', text='After the load'))
    if entry == 'new_cli':
        fresh = BridgeClient(client.bridge_url, credential=client.credential)
        monkeypatch.setattr(cli, '_select_cli_session', lambda *args: fresh)
        client = cli._make_session(Namespace(), ClientState(str(tmp_path / 'continuation')))
    else:
        client.state()
    assert client._active_action_nonces == ['in-flight']
    assert client._accepted_act_commands == payload
    assert client._action_nonce_started == started
    assert client.cursor == boundary - 1
    assert not client._prefetched_events and client.presented_decision is None
    # The load cleared the binding; the read after it showed no one its menu.
    assert client.last_request_id is None
    # Plain wait discovers the outstanding identity, then reads its real
    # bridge verdict. No stale surface or act body is submitted on the new line.
    nonce = client._next_auto_action_nonce()
    assert nonce == 'in-flight'
    monkeypatch.setattr(client, '_post', lambda *a, **k: pytest.fail('Input resubmitted after load'))
    transaction = client._wait_action_transaction(nonce, timeout=.3).transaction
    assert transaction['transaction_state'] == 'failed'
    assert transaction['action_nonce'] == 'in-flight' and transaction.get('error')


@pytest.mark.parametrize('boundary', ['reset', 'new_instance', 'mismatched_load_generation', 'mismatched_load_instance'])
def test_other_epoch_changes_still_clear_the_old_act_continuation(tmp_path, monkeypatch, boundary):
    from test_adjust_client import client_wire
    client, old, posts = client_wire(monkeypatch)
    client.act_transaction('bar:power', operation='adjust', value=60, action_nonce='old-act')
    client.cursor = 12
    cli._save_session(client, Namespace(), ClientState(str(tmp_path)))
    live = dict(old, reset_generation=2)
    if boundary == 'new_instance':
        live['instance_id'] = 'replacement'
    elif boundary.startswith('mismatched_load'):
        live['timeline_boundary'] = dict(instance_id='game', reset_generation=2, boundary_seq=20)
        if boundary == 'mismatched_load_generation': live['timeline_boundary']['reset_generation'] = 1
        else: live['timeline_boundary']['instance_id'] = 'another-instance'
    fresh = BridgeClient(client.bridge_url)
    monkeypatch.setattr(fresh, '_get', lambda *a, **kw: (200, live))
    monkeypatch.setattr(cli, '_select_cli_session', lambda *args: fresh)
    restored = cli._make_session(Namespace(), ClientState(str(tmp_path)))
    assert not restored._active_action_nonces and not restored._accepted_act_commands
    assert restored.cursor == 0 and restored.presented_decision is None


def _cli_process(bridge_client, tmp_path, monkeypatch):
    """One CLI invocation: a fresh client restored from the saved continuation."""
    fresh = BridgeClient(bridge_client.bridge_url, credential=bridge_client.credential)
    monkeypatch.setattr(cli, '_select_cli_session', lambda *args: fresh)
    return cli._make_session(Namespace(), ClientState(str(tmp_path / 'continuation')))


def _cli_tool(session, tmp_path, name, params):
    from vnflight.handlers import handle_tool
    result = handle_tool(cli._cli_context(session, Namespace()), name, params)
    cli._save_session(session, Namespace(), ClientState(str(tmp_path / 'continuation')))
    return result


@pytest.mark.parametrize('read_between', [False, True])
def test_state_between_cli_calls_keeps_story_parked_before_a_rollback(bridge, tmp_path, monkeypatch, read_between):
    from vnflight.client import preserve_prefetched_events
    from vnflight.handlers import _latest_fresh_timeline_boundary
    client = provision(bridge, 'owned-rollback-parked')
    game = bridge.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type='game_started', game='owned-rollback-parked'))
    session = _cli_process(client, tmp_path, monkeypatch)
    _cli_tool(session, tmp_path, 'wait', dict(timeout=.2, _min_wait=0))
    game.push_event(dict(type='narration', text='Line shown before the rollback'))
    game.push_event(dict(type='game_resumed', reason='rollback'))
    game.push_event(dict(type='narration', text='Rollback landing line'))
    # A verb that waits for its own receipt parks the rows it read past.
    session = _cli_process(client, tmp_path, monkeypatch)
    preserve_prefetched_events(session, session.poll(timeout=0))
    cli._save_session(session, Namespace(), ClientState(str(tmp_path / 'continuation')))
    if read_between:
        session = _cli_process(client, tmp_path, monkeypatch)
        _cli_tool(session, tmp_path, 'state', {})
    session = _cli_process(client, tmp_path, monkeypatch)
    if read_between:
        # The next process knows the marker was already observed.
        ctx = cli._cli_context(session)
        assert _latest_fresh_timeline_boundary(ctx, session._prefetched_events) is None
    text = _cli_tool(session, tmp_path, 'wait', dict(timeout=.2, _min_wait=0)).get('text', '')
    assert text.count('Line shown before the rollback') == 1
    assert text.count('Rollback landing line') == 1
    assert text.index('Line shown before the rollback') < text.index('Rollback landing line')


@pytest.mark.parametrize('selector', [True, False])
def test_quiet_launch_then_first_wait_reads_the_opening_story(bridge, tmp_path, monkeypatch, capsys, selector):
    client = provision(bridge, 'owned-launch-opening')
    game = bridge.slots.get(client.credential.binding.slot_id)
    slot = str(client.credential.binding.slot_id)
    fresh = lambda *args: BridgeClient(client.bridge_url, credential=client.credential)
    monkeypatch.setattr(cli, '_select_cli_session', fresh)
    monkeypatch.setattr(cli, 'launch_game', lambda *a, **k: (True, 'Launched', slot))
    state = ClientState(str(tmp_path / 'continuation'))
    args = Namespace(game='owned', bridge=client.bridge_url, games_dir=None, fast_forward=False,
                     auto=False, timeout=None, save_slot=None, quiet=True, json=False, wait=False,
                     target_slot=None, token=None, defer_default_profile=True)
    assert cli.cmd_launch(args, state) == 0
    game.push_event(dict(type='game_started', game='owned-launch-opening'))
    game.push_event(dict(type='narration', text='Opening line one'))
    game.push_event(dict(type='dialogue', character='Mira', text='Opening line two'))
    # The agent's first call, with or without naming the slot.
    later = Namespace(target_slot=slot if selector else None)
    session = cli._make_session(later, ClientState(str(tmp_path / 'continuation')))
    cli._mark_current_events_seen_for_explicit_wait(session, later)
    texts = [event.get('text') for event in session.poll(timeout=0)]
    assert 'Opening line one' in texts and 'Opening line two' in texts



def test_slow_start_launch_then_first_wait_reads_the_opening_story(bridge, tmp_path, monkeypatch):
    client = provision(bridge, 'owned-slow-opening')
    game = bridge.slots.get(client.credential.binding.slot_id)
    slot = str(client.credential.binding.slot_id)
    monkeypatch.setattr(cli, '_select_cli_session',
                        lambda *args: BridgeClient(client.bridge_url, credential=client.credential))

    def slow(*args, diagnostics=None, **kwargs):
        diagnostics['slow_start'] = dict(slot_id=slot, timeout=1, registered=False)
        return False, 'The game has not registered yet.', slot
    monkeypatch.setattr(cli, 'launch_game', slow)
    args = Namespace(game='owned', bridge=client.bridge_url, games_dir=None, fast_forward=False,
                     auto=False, timeout=None, save_slot=None, quiet=True, json=True, wait=False,
                     target_slot=None, token=None, defer_default_profile=True)
    assert cli.cmd_launch(args, ClientState(str(tmp_path / 'continuation'))) == 1
    game.push_event(dict(type='game_started', game='owned-slow-opening'))
    game.push_event(dict(type='narration', text='Opening after a slow start'))
    later = Namespace(target_slot=slot)
    session = cli._make_session(later, ClientState(str(tmp_path / 'continuation')))
    cli._mark_current_events_seen_for_explicit_wait(session, later)
    assert 'Opening after a slow start' in [event.get('text') for event in session.poll(timeout=0)]
