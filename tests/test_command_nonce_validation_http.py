"""Malformed identities cannot become work or strand action admission."""
import time

import pytest

from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge, shim
from vnflight.bridge import GameState
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.mcp import normalize_tool_arguments


INVALID_NONCES = ['', None, 123, 0, True, 1.5, ' \t', [], {}]


@pytest.mark.parametrize('family', ['act', 'save', 'load'])
def test_http_malformed_nonces_refuse_before_identity_or_queue_admission(bridge, family):
    peer = CounterPeer(bridge)
    assert shim(peer.client, 'POST', 'request', dict(type='choice_request', id='menu', choices=['Continue']))[0] == 200
    state = peer.client.state()
    body = dict(name=family, instance_id=state['instance_id'], reset_generation=state['reset_generation'])
    body['args'] = {'index': 1, 'decision': state['decision']} if family == 'act' else {'slot': '1-owned'}
    for nonce in INVALID_NONCES:
        code, result = peer.client._post('/command', dict(body, nonce=nonce))
        assert code == 400 and 'action_id' not in result, (nonce, code, result)
        assert not peer.state.pending_commands and not peer.state._recent_command_nonces
        assert not peer.state._act_transactions and peer.state._active_action_nonce is None
        assert shim(peer.client, 'GET', 'command')[1]['command'] is None
    # The string form of the rejected numeric identity is fresh and runnable.
    valid = dict(body, nonce='123')
    code, admitted = peer.client._post('/command', valid)
    assert code == 200, admitted
    delivered = shim(peer.client, 'GET', 'command')[1]['command']
    assert delivered['name'] == family and delivered['nonce'] == '123'
    assert shim(peer.client, 'POST', 'event', dict(type='command_result', command=family,
        nonce='123', success=False, error='Owned control completion'))[0] == 200
    code, replay = peer.client._post('/command', valid)
    assert code == (400 if family == 'act' else 200)
    if family == 'act':
        assert replay['action_id'] == admitted['action_id'] and replay['transaction_state'] == 'failed'
    assert shim(peer.client, 'GET', 'command')[1]['command'] is None


@pytest.mark.parametrize('entry', ['submit_command', 'submit_command_with_ack'])
def test_direct_admission_also_rejects_malformed_generic_identity(entry):
    state = GameState()
    submit = getattr(state, entry)
    for nonce in INVALID_NONCES:
        result = submit(dict(name='save', nonce=nonce))
        assert result[0] is False and 'nonempty string' in result[1]
        assert not state.pending_commands and not state._recent_command_nonces
    # Omission is the supported fresh generic-command form.
    assert submit(dict(name='save'))[0]
    command = state.consume_command()
    assert isinstance(command['nonce'], str) and command['nonce']


@pytest.mark.parametrize('entry', ['named', 'generic-load', 'generic-command'])
def test_public_mcp_normalization_preserves_invalid_nonce_for_refusal(bridge, monkeypatch, entry):
    peer = CounterPeer(bridge)
    calls = []
    request = peer.client._request

    def counted(*args, **kwargs):
        calls.append(args)
        return request(*args, **kwargs)

    monkeypatch.setattr(peer.client, '_request', counted)
    for nonce in INVALID_NONCES:
        normalized = normalize_tool_arguments({'command_nonce': nonce})
        assert normalized == {'command_nonce': nonce}
        params = dict(normalized, _transport_deadline=time.monotonic() + .1)
        tool = 'load' if entry == 'named' else 'command'
        if tool == 'command':
            params.update(name='load' if entry == 'generic-load' else 'owned_noop', args={})
        result = handle_tool(HandlerContext(peer.client), tool, params)
        assert result['reason'] == 'invalid_command_nonce' and result['submission_attempted'] is False
        assert result['action_outcome'] not in {'applied', 'pending'}
        assert not calls and not peer.state.pending_commands
        assert peer.client._pending_load is None


@pytest.mark.parametrize('field', ['_nonce', '_fresh_nonce'])
def test_direct_client_rejects_explicit_invalid_identity_without_transport(bridge, monkeypatch, field):
    peer = CounterPeer(bridge)
    monkeypatch.setattr(peer.client, '_request', lambda *a, **kw: pytest.fail('Invalid identity reached HTTP'))
    for nonce in [value for value in INVALID_NONCES if value is not None]:
        result = peer.client.command('load', **{field: nonce})
        assert result['reason'] == 'invalid_command_nonce' and not result['submission_attempted']
        assert peer.client._pending_load is None


def test_public_omitted_nonce_is_fresh_but_unknown_nonempty_is_only_observation(bridge):
    peer = CounterPeer(bridge)
    ctx = HandlerContext(peer.client)
    unknown = handle_tool(ctx, 'load', dict(command_nonce='unknown', _transport_deadline=time.monotonic() + .1))
    assert unknown['action_outcome'] == 'unconfirmed' and unknown['pending'] is False
    assert not peer.state.pending_commands
    fresh = handle_tool(ctx, 'load', dict(_transport_deadline=time.monotonic() + .1))
    assert fresh['pending'] and fresh['command_nonce'] != 'unknown'
    assert shim(peer.client, 'GET', 'command')[1]['command']['nonce'] == fresh['command_nonce']
