"""A load preflight is not proof of when a lost submission was admitted."""
import copy
import time
from types import SimpleNamespace

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge, shim
from test_load_observer_boundary_http import ready
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_tool

# Room for the load preflight on a loaded machine; the shim never confirms,
# so every call still ends at this budget.
CALL_BUDGET_S = 1.0


@pytest.mark.parametrize('lost_ack', [False, True])
@pytest.mark.parametrize('boundary', ['before_admission', 'after_admission'])
@pytest.mark.parametrize('poll_before_resume', [False, True])
def test_load_ack_loss_preserves_original_admission_and_later_supersession(
        bridge, monkeypatch, lost_ack, boundary, poll_before_resume):
    peer = provision(bridge, 'owned-load-ack-boundary')
    client = BridgeClient(peer.bridge_url, credential=peer.credential)
    context = HandlerContext(client)
    post = client._post
    submissions, accepted = [], []

    def intercept(path, body, **kwargs):
        if path != '/command':
            return post(path, body, **kwargs)
        first = not submissions
        submissions.append(copy.deepcopy(body))
        if first and boundary == 'before_admission':
            assert shim(peer, 'POST', 'event', dict(type='game_started'))[0] == 200
        code, reply = post(path, body, **kwargs)
        if first:
            assert code == 200
            accepted.append(copy.deepcopy(reply))
            if boundary == 'after_admission':
                assert shim(peer, 'POST', 'event', dict(type='game_started'))[0] == 200
            if lost_ack:
                return 0, {'error': 'Owned transport discarded the acceptance reply'}
        return code, reply

    monkeypatch.setattr(client, '_post', intercept)
    initial = handle_tool(context, 'load', dict(slot='1-owned', _transport_deadline=time.monotonic() + CALL_BUDGET_S))
    nonce = submissions[0]['nonce']
    if lost_ack:
        assert initial['reason'] == 'transport_timeout_after_submission'
        assert initial['action_outcome'] == 'unconfirmed'
    if poll_before_resume:
        client.poll(one_shot=True)
    result = handle_tool(context, 'load', dict(command_nonce=nonce, _transport_deadline=time.monotonic() + CALL_BUDGET_S))

    if boundary == 'after_admission':
        # Discarded from the queue before the shim took it: a refusal.
        assert result['reason'] == 'load_superseded_before_dispatch'
        assert result['action_outcome'] == 'refused' and result['retry_safe'] is True
        assert client._pending_load is None
        assert shim(peer, 'GET', 'command')[1]['command'] is None
    else:
        assert result['pending'] and result['reason'] == 'load_confirmation_pending'
        assert result['action_outcome'] == 'unconfirmed'
        assert client._pending_load['start_seq'] == accepted[0]['start_seq']
        assert all(command == submissions[0] for command in submissions)
        assert len(submissions) == (2 if lost_ack else 1)
        delivered = shim(peer, 'GET', 'command')[1]['command']
        assert delivered == submissions[0]
        assert shim(peer, 'GET', 'command')[1]['command'] is None
        ready(SimpleNamespace(client=peer), delivered)
        completed = handle_tool(context, 'load', dict(command_nonce=nonce, _transport_deadline=time.monotonic() + CALL_BUDGET_S))
        assert completed['success'] and completed['presentation_ready']
        assert completed['action_outcome'] == 'applied'
        assert client._pending_load is None
        assert len(submissions) == (2 if lost_ack else 1)
        assert shim(peer, 'GET', 'command')[1]['command'] is None
