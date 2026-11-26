"""A caller cannot borrow an act's nonce for a different command family."""
import pytest

from credential_helpers import provision, shim_request
from test_session_runtime import running_bridge
from vnflight.bridge import GameState


def publish(client, kind, **fields):
    client.fixture_source_sequence += 1
    payload = dict(type=kind, _shim_instance=client.fixture_shim_instance,
                   _source_lane='story', _source_seq=client.fixture_source_sequence, **fields)
    route = '/request' if kind == 'choice_request' else '/event'
    code, result = shim_request(client, 'POST', client._url(route), payload)
    assert code == 200, result


@pytest.mark.parametrize('first', ['act', 'save'])
def test_http_nonce_cannot_cross_command_families(running_bridge, first):
    client = provision(running_bridge, 'owned-nonce-family')
    publish(client, 'choice_request', id='menu', choices=['Continue'])
    snapshot = client.state()
    commands = {
        'act': dict(name='act', nonce='shared', reset_generation=snapshot['reset_generation'],
                    args={'index': 1, 'decision': snapshot['decision']}),
        'save': dict(name='save', nonce='shared', args={'slot': 'owned-only'}),
    }
    second = 'save' if first == 'act' else 'act'
    code, accepted = client._post('/command', commands[first])
    assert code == 200, accepted
    code, rejected = client._post('/command', commands[second])
    assert code == 409, rejected
    assert rejected['reason'] == 'nonce_family_mismatch'
    assert rejected.get('command_result') is None
    code, polled = shim_request(client, 'GET', client._url('/command'))
    assert code == 200 and polled['command']['name'] == first
    publish(client, 'command_result', command=first, nonce='shared', success=True)
    code, polled = shim_request(client, 'GET', client._url('/command'))
    assert code == 200 and polled['command'] is None
    # Exact retries still observe the original accepted command.
    code, replay = client._post('/command', commands[first])
    assert code == 200, replay


@pytest.mark.parametrize('offloaded', [False, True])
def test_generic_command_cannot_borrow_retained_act_nonce(offloaded):
    state = GameState()
    if offloaded:
        state._offloaded_transaction_nonces['original'] = None
    else:
        state._act_transactions['original'] = {'action_nonce': 'original'}
    accepted, _, ack = state.submit_command_with_ack(
        dict(name='save', nonce='original', args={'slot': 'owned-only'}))
    assert not accepted
    assert ack['reason'] == 'nonce_family_mismatch'
    assert not state.pending_commands


def test_late_act_receipt_cannot_retire_another_command():
    state = GameState()
    state.set_pending_request(dict(type='choice_request', id='menu', choices=['Continue']))
    act = dict(name='act', nonce='shared', reset_generation=state.reset_generation,
               args={'index': 1, 'decision': state.get_state()['decision']})
    assert state.submit_command_with_ack(act)[0]
    assert state.consume_command()['name'] == 'act'
    # Model an older bridge's admitted queue. Even malformed old work must be
    # retired by its own receipt, never by a different command's receipt.
    state.pending_commands.append(dict(name='save', nonce='shared', args={'slot': 'owned-only'}))
    state.push_event(dict(type='command_result', command='act', nonce='shared', success=True))
    assert [command['name'] for command in state.pending_commands] == ['save']
