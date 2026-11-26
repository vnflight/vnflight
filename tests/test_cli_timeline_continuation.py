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
    assert client.last_request_id == 'restored-menu'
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
