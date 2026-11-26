"""A retained generic receipt cannot confirm or requeue an unverified payload."""
import pytest

from credential_helpers import provision, shim_request
from test_back_ready_bridge import dispatch as dispatch_back
from test_session_runtime import running_bridge
from vnflight.bridge import GameState


def complete_http(client, command):
    code, response = client._post('/command', command)
    assert code == 200, response
    code, response = shim_request(client, 'GET', client._url('/command'))
    assert code == 200 and response['command']['nonce'] == command['nonce']
    client.fixture_source_sequence += 1
    receipt = dict(type='command_result', command=command['name'], nonce=command['nonce'],
                   success=True, value=command['args']['value'],
                   _shim_instance=client.fixture_shim_instance, _source_lane='story',
                   _source_seq=client.fixture_source_sequence)
    code, response = shim_request(client, 'POST', client._url('/event'), receipt)
    assert code == 200, response
    return receipt


def complete(state, nonce):
    command = dict(name='set', nonce=nonce, args={'key': 'typing_speed', 'value': 100})
    assert state.submit_command(command)[0]
    assert state.consume_command()['nonce'] == nonce
    receipt = dict(type='command_result', command='set', nonce=nonce, success=True, value=100)
    state.push_event(receipt)
    return command, receipt


@pytest.mark.parametrize('changed', [False, True])
def test_http_retained_receipt_checks_payload_after_signature_churn(running_bridge, changed):
    client = provision(running_bridge, 'owned-command-retry')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    original = dict(name='set', nonce='original', args={'key': 'typing_speed', 'value': 100})
    complete_http(client, original)
    for index in range(state._MAX_COMMAND_NONCES):
        complete_http(client, dict(original, nonce='other-' + str(index)))
    assert original['nonce'] in state._delivered_command_result_nonces
    retry = dict(original, args={'key': 'typing_speed', 'value': 999}) if changed else original
    code, response = client._post('/command', retry)
    if changed:
        assert code == 400, response
        assert 'different command or argument' in response['error']
        assert 'command_result' not in response
    else:
        assert code == 200, response
        assert response['command_result']['success'] is True
        assert response['command_result']['value'] == 100
    code, response = shim_request(client, 'GET', client._url('/command'))
    assert code == 200 and response['command'] is None
    rows = client.state()['transcript']
    assert len([row for row in rows if row.get('nonce') == original['nonce']]) == 1


@pytest.mark.parametrize('changed', [False, True])
def test_late_receipt_without_signature_refuses_reexecution(running_bridge, changed):
    client = provision(running_bridge, 'owned-late-command-receipt')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state._MAX_COMMAND_NONCES = state._MAX_COMMAND_RESULT_NONCES = 1
    original = dict(name='set', nonce='original', args={'key': 'typing_speed', 'value': 100})
    receipt = complete_http(client, original)
    for nonce in ('second', 'third'):
        complete_http(client, dict(original, nonce=nonce))
    assert 'original' not in state._recent_command_nonces
    assert 'original' not in state._delivered_command_result_nonces
    # A delayed native receipt outlives both caches, with a fresh delivery position.
    client.fixture_source_sequence += 1
    code, response = shim_request(client, 'POST', client._url('/event'),
                                  dict(receipt, _source_seq=client.fixture_source_sequence))
    assert code == 200, response
    retry = dict(original, args={'key': 'typing_speed', 'value': 999}) if changed else original
    code, response = client._post('/command', retry)
    assert code == 409, response
    assert response['reason'] == 'command_retry_identity_unavailable'
    assert 'cannot be verified' in response['error']
    assert 'command_result' not in response
    assert not state.pending_commands
    assert 'original' not in state._recent_command_nonces
    assert 'original' in state._delivered_command_result_nonces
    code, response = shim_request(client, 'GET', client._url('/command'))
    assert code == 200 and response['command'] is None


def test_receipt_and_unfinished_command_pins_remain_bounded():
    state = GameState()
    state._MAX_COMMAND_NONCES = 2
    state._MAX_COMMAND_RESULT_NONCES = 3
    state._MAX_PENDING_COMMANDS = 4
    for index in range(12):
        complete(state, 'completed-' + str(index))
        assert len(state._delivered_command_result_nonces) <= 3
        assert set(state._delivered_command_result_nonces) <= set(state._recent_command_nonces)
        assert len(state._recent_command_nonces) <= 7
    for index in range(4):
        assert state.submit_command(dict(name='advance', nonce='unfinished-' + str(index)))[0]
    assert state.consume_command()['nonce'] == 'unfinished-0'
    assert state.consume_command() is None  # Dispatched commands retain their lease until a receipt.
    assert not state.submit_command(dict(name='advance', nonce='overflow'))[0]
    assert len(state._recent_command_nonces) == 7
    assert all('unfinished-' + str(index) in state._recent_command_nonces for index in range(4))


def test_churn_preserves_back_receipt_and_timeline_identity():
    state = GameState()
    state._MAX_COMMAND_NONCES = 1
    receipt = dispatch_back(state, 'back')
    state.push_event(receipt)
    complete(state, 'second')
    complete(state, 'third')
    command = dict(name='back', nonce='back')
    success, _, ack = state.submit_command_with_ack(command)
    assert success and ack['command_result']['presentation_ready']
    assert not state.pending_commands
    state.push_event(dict(type='game_resumed', reason='rollback'))
    success, message, _ = state.submit_command_with_ack(command)
    assert not success and 'superseded game timeline' in message
    assert not state.pending_commands


def test_churn_preserves_load_payload_and_supersession_checks():
    state = GameState()
    state._MAX_COMMAND_NONCES = 1
    command = dict(name='load', nonce='load', instance_id=state.instance_id,
                   reset_generation=state.reset_generation, args={'slot': '1-original'})
    assert state.submit_command_with_ack(command)[0]
    assert state.consume_command()['nonce'] == 'load'
    state.push_event(dict(type='command_result', command='load', nonce='load', success=True,
                         restore_id='restore', slot='1-original', presentation_ready=False))
    state.push_event(dict(type='game_resumed', reason='load', restore_id='restore', command_nonce='load'))
    complete(state, 'second')
    complete(state, 'third')
    success, _, ack = state.submit_command_with_ack(dict(command, args={'slot': '1-different'}))
    assert not success and ack['reason'] == 'load_retry_payload_mismatch'
    assert state.submit_command_with_ack(command)[0]
    assert not state.pending_commands
    state.push_event(dict(type='game_resumed', reason='rollback'))
    success, _, ack = state.submit_command_with_ack(command)
    assert not success and ack['reason'] == 'load_superseded'
    assert not state.pending_commands
