"""Admission retries spend elapsed time without changing the frozen act."""
import pytest

from vnflight import client as module
from test_client_elapsed_clock import clock
from test_handlers import _state_with_decision


def state():
    return _state_with_decision(dict(instance_id='game', reset_generation=1,
        pending_request=dict(type='choice_request', id='menu', choices=['Stay', 'Leave'])))


@pytest.mark.parametrize('clock_step', [-3600, 3600])
@pytest.mark.parametrize('stage', ['preflight', 'submission'])
@pytest.mark.parametrize('first_reply', ['lost', 'busy'])
def test_admission_retry_keeps_one_budget_and_one_frozen_payload(clock, monkeypatch, clock_step, stage, first_reply):
    client = module.BridgeClient()
    client.instance_id, client._instance_reset_generation = 'game', 1
    posts = []
    jumped = False

    def step(boundary, timeout):
        nonlocal jumped
        assert 0 < timeout <= 1
        clock.sleep(min(.05, timeout))
        if stage == boundary and not jumped:
            clock.wall += clock_step
            jumped = True

    def get(path, *, timeout, **kwargs):
        step('preflight' if path == '/state' else 'blocker', timeout)
        if path == '/state':
            return 200, state()
        assert path == '/transaction'
        return 200, dict(transaction=dict(transaction_state='applied'))

    def post(path, body, *, timeout):
        assert path == '/command'
        step('submission', timeout)
        posts.append(body)
        if len(posts) == 1:
            if first_reply == 'lost':
                return 0, dict(error='lost reply')
            return 409, dict(reason='action_in_flight', blocking_action_nonce='prior',
                             admission_retry_after=.4)
        return 200, dict(action_nonce='act-clock', action_id=8, transaction_state='accepted')

    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    result = client.act_transaction(1, action_nonce='act-clock', deadline=clock.elapsed + 1)
    assert 0 < clock.elapsed - 1000 < 1
    assert len(posts) == 2 and posts[0] == posts[1]
    assert posts[0]['decision_expires_at'] > 1_000_000_000  # The wire expiry stays epoch-based.
    assert result['action_nonce'] == 'act-clock' and result['transaction_state'] == 'accepted'


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_a_blocking_transaction_cannot_extend_the_admission_budget(clock, monkeypatch, clock_step):
    client = module.BridgeClient()
    client.instance_id, client._instance_reset_generation = 'game', 1
    polls, posts = [], []

    def get(path, *, timeout, **kwargs):
        assert 0 < timeout <= 1
        if path == '/state':
            return 200, state()
        assert path == '/transaction'
        polls.append(timeout)
        clock.sleep(min(.05, timeout))
        if len(polls) == 1:
            clock.wall += clock_step
        return 200, dict(transaction=dict(transaction_state='applied'))

    def post(path, body, *, timeout):
        posts.append(body)
        return 409, dict(reason='action_in_flight', blocking_action_nonce='prior',
                         admission_retry_after=2)

    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    result = client.act_transaction(1, action_nonce='act-clock', accept_timeout=1)
    assert 1 <= clock.elapsed - 1000 < 1.01
    assert len(polls) > 1 and len(posts) == 1
    assert result['reason'] == 'action_in_flight'
