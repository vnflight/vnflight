"""Save receipt recovery proves the retried payload without another write."""
import pytest

from credential_helpers import provision, shim_request
from test_session_runtime import running_bridge
from vnflight.action_outcome import action_outcome
from vnflight.handlers import HandlerContext, handle_tool


@pytest.fixture
def completed_save(running_bridge, monkeypatch):
    client = provision(running_bridge, 'owned-save-retry')
    args = {'slot': '1-original', 'name': 'Original', 'overwrite': False}
    ctx = HandlerContext(client=client)
    post = client._post

    def lose_ack(path, body, **kwargs):
        code, response = post(path, body, **kwargs)
        assert path == '/command' and code == 200, response
        return 0, {'error': 'Response lost after bridge acceptance'}

    with monkeypatch.context() as patch:
        patch.setattr(client, '_post', lose_ack)
        first = handle_tool(ctx, 'save', args)
    assert first['action_outcome'] == 'unconfirmed'
    assert first['acceptance_unknown'] and first['mutation_may_have_applied']
    nonce = first['command_nonce']
    prefix = client.bridge_url + '/' + str(client.credential.binding.slot_id)
    code, response = shim_request(client, 'GET', prefix + '/command')
    assert code == 200
    assert response['command']['args'] == args
    assert response['command']['nonce'] == nonce
    receipt = dict(type='command_result', command='save', nonce=nonce,
                   success=True, slot=args['slot'], name=args['name'],
                   overwritten=False, _shim_instance=client.fixture_shim_instance,
                   _source_lane='story', _source_seq=1)
    code, response = shim_request(client, 'POST', prefix + '/event', receipt)
    assert code == 200, response
    return ctx, args, nonce, prefix


@pytest.mark.parametrize('entry', ['client', 'named', 'generic'])
@pytest.mark.parametrize('changed', [None, 'slot', 'name', 'overwrite'])
def test_save_retry_checks_original_payload_without_reexecution(completed_save, entry, changed):
    ctx, original, nonce, prefix = completed_save
    args = dict(original)
    if changed is not None:
        args[changed] = {'slot': '1-different', 'name': 'Different', 'overwrite': True}[changed]
    if entry == 'client':
        result = ctx.client.command('save', _nonce=nonce, **args)
    elif entry == 'named':
        result = handle_tool(ctx, 'save', dict(args, command_nonce=nonce))
    else:
        result = handle_tool(ctx, 'command', dict(name='save', args=args, command_nonce=nonce))
    if changed is None:
        assert result['success'] is True and action_outcome(result) == 'applied'
        assert result['slot'] == original['slot'] and result['name'] == original['name']
    else:
        assert result['success'] is False
        assert action_outcome(result) not in {'applied', 'pending'}
        assert 'different command or argument' in result['error']
        assert result['command_nonce'] == nonce
    code, response = shim_request(ctx.client, 'GET', prefix + '/command')
    assert code == 200 and response['command'] is None
    rows = ctx.client.state()['transcript']
    assert len([row for row in rows if row.get('command') == 'save']) == 1


def test_nonce_only_save_receipt_observation_never_submits(completed_save, monkeypatch):
    ctx, original, nonce, _ = completed_save
    monkeypatch.setattr(ctx.client, '_post_continuation',
                        lambda *a, **kw: pytest.fail('Receipt observation submitted a mutation'))
    result = handle_tool(ctx, 'save', {'command_nonce': nonce})
    assert result['success'] is True and result['action_outcome'] == 'applied'
    assert result['slot'] == original['slot']


@pytest.mark.parametrize('changed', [False, True])
def test_expired_save_signature_refuses_validation_without_requeue(
        completed_save, running_bridge, monkeypatch, changed):
    ctx, original, nonce, prefix = completed_save
    game = running_bridge.slots.get(ctx.client.credential.binding.slot_id)
    monkeypatch.setattr(game, '_MAX_COMMAND_NONCES', 1)
    monkeypatch.setattr(game, '_MAX_COMMAND_RESULT_NONCES', 1)
    # A retained receipt now pins its accepted identity. Let both expire,
    # then deliver a late native receipt that cannot restore the signature.
    for index in range(2):
        later = dict(name='save', nonce='later-save-' + str(index), args={'slot': '1-later'})
        assert ctx.client._post('/command', later)[0] == 200
        code, response = shim_request(ctx.client, 'GET', prefix + '/command')
        assert code == 200 and response['command']['nonce'] == later['nonce']
        assert shim_request(ctx.client, 'POST', prefix + '/event', dict(
            type='command_result', command='save', nonce=later['nonce'], success=True,
            slot='1-later', _shim_instance=ctx.client.fixture_shim_instance,
            _source_lane='story', _source_seq=2 + index))[0] == 200
    assert nonce not in game._recent_command_nonces
    assert nonce not in game._delivered_command_result_nonces
    assert shim_request(ctx.client, 'POST', prefix + '/event', dict(
        type='command_result', command='save', nonce=nonce, success=True,
        slot=original['slot'], name=original['name'], overwritten=False,
        _shim_instance=ctx.client.fixture_shim_instance,
        _source_lane='story', _source_seq=4))[0] == 200
    assert nonce not in game._recent_command_nonces
    assert nonce in game._delivered_command_result_nonces
    args = dict(original, slot='1-different') if changed else dict(original)
    result = handle_tool(ctx, 'save', dict(args, command_nonce=nonce))
    assert result['success'] is False
    assert result['reason'] == ('command_retry_payload_mismatch' if changed
                                else 'save_retry_identity_unavailable')
    assert result['submission_attempted'] is False
    assert nonce not in game._recent_command_nonces
    code, response = shim_request(ctx.client, 'GET', prefix + '/command')
    assert code == 200 and response['command'] is None
    observed = handle_tool(ctx, 'save', {'command_nonce': nonce})
    assert observed['success'] is True and observed['slot'] == original['slot']


def test_save_receipt_observation_is_bound_to_agent_role_and_reservation(
        completed_save, running_bridge):
    ctx, original, nonce, prefix = completed_save
    command = dict(name='save', nonce=nonce, args=original)
    path = prefix + '/command-result'
    assert ctx.client._post('/command-result', command)[0] == 200
    code, response = shim_request(ctx.client, 'POST', path, command)
    assert code == 403 and response['error'] == 'route_role_forbidden'
    foreign = provision(running_bridge, 'other-owned-slot')
    assert foreign._request('POST', path, data=command)[0] == 403
    code, response = shim_request(ctx.client, 'GET', prefix + '/command')
    assert code == 200 and response['command'] is None


@pytest.mark.parametrize('command', [dict(name='save', nonce='unknown'),
                                    dict(name='save'), dict(name='load', nonce='unknown')])
def test_receipt_observation_cannot_create_a_command(completed_save, command):
    ctx, _, _, prefix = completed_save
    code, response = ctx.client._post('/command-result', command)
    assert code == 409 and 'command_result' not in response
    code, response = shim_request(ctx.client, 'GET', prefix + '/command')
    assert code == 200 and response['command'] is None


def test_receipt_observation_does_not_consume_a_pending_save(completed_save):
    ctx, _, _, prefix = completed_save
    command = dict(name='save', nonce='waiting-save', args={'slot': '1-waiting'})
    assert ctx.client._post('/command', command)[0] == 200
    code, response = ctx.client._post('/command-result', command)
    assert code == 200 and response['pending'] is True
    code, response = shim_request(ctx.client, 'GET', prefix + '/command')
    assert code == 200 and response['command']['nonce'] == command['nonce']
