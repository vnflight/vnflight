"""A lost act keeps its original replay window across local clock changes."""
import copy
from argparse import Namespace

import pytest

from vnflight import cli, client as module
from vnflight.lib import ClientState
from test_act_admission_elapsed_clock import state
from test_client_elapsed_clock import clock


@pytest.mark.parametrize('clock_step', [-3600, 0, 3600])
@pytest.mark.parametrize('expired', [False, True])
@pytest.mark.parametrize('observe', ['auto', 'wait', 'retry'])
def test_original_window_starts_before_the_lost_post(clock, monkeypatch, clock_step, expired, observe):
    monkeypatch.setattr(module, '_AUTO_ACTION_NONCE_MAX_AGE_SECONDS', 10)
    peer = module.BridgeClient()
    peer.instance_id, peer._instance_reset_generation = 'game', 1
    sent = []

    def lose(path, body, *, timeout):
        sent.append(copy.deepcopy(body))
        clock.sleep(timeout)
        if len(sent) == 1:
            clock.wall += clock_step
        return 0, None

    monkeypatch.setattr(peer, '_get', lambda *a, **kw: (200, state()))
    monkeypatch.setattr(peer, '_post', lose)
    result = peer.act_transaction(1, action_nonce='lost', accept_timeout=.8)
    assert result['pending'] and len(sent) == 2
    assert sent[0] == sent[1] and sent[0]['decision_expires_at'] == 1700000010
    original = copy.deepcopy(sent[0])
    sent.clear()
    age = 9.3 if expired else .2
    clock.elapsed += age
    clock.wall += age
    assert clock.elapsed == pytest.approx(1010.1 if expired else 1001)

    def post(path, body, **kwargs):
        sent.append(copy.deepcopy(body))
        return 200, dict(action_nonce='lost', action_id=8, transaction_state='accepted')

    def get(path, **kwargs):
        if path == '/state':
            return 200, state()
        assert path == '/transaction'
        if not sent:
            return 404, {}
        return 200, dict(transaction=dict(action_nonce='lost', action_id=8,
            transaction_state='settled', success=True, pending=False, events=[]))

    monkeypatch.setattr(peer, '_get', get)
    monkeypatch.setattr(peer, '_post', post)
    if observe == 'auto':
        assert peer._next_auto_action_nonce() == 'lost'
    elif observe == 'wait':
        peer._wait_action_transaction('lost', timeout=.1)
    else:
        peer.act_transaction(1, action_nonce='lost', accept_timeout=.1)
    if expired:
        assert not sent, 'An expired decision was sent again'
        assert peer._auto_action_nonce_retired['lost'] == 'outcome_unconfirmed'
    else:
        assert peer._auto_action_nonce_retired.get('lost') != 'outcome_unconfirmed'
        if observe != 'auto':
            assert sent == [original], 'Recovery must preserve the complete original payload'


@pytest.mark.parametrize('clock_step', [-3600, 0, 3600])
def test_cli_restore_binds_expiry_before_probing_the_bridge(clock, monkeypatch, tmp_path, clock_step):
    peer = module.BridgeClient()
    peer.instance_id, peer._instance_reset_generation = 'game', 1
    peer._uncertain_act_commands['saved'] = dict(name='act', nonce='saved',
        args=dict(index=1), decision_expires_at=clock.wall + 10)
    peer._track_action_nonce('saved')
    store = ClientState(str(tmp_path))
    cli._save_session(peer, Namespace(), store)
    fresh = module.BridgeClient()

    def live_state():
        clock.wall += clock_step
        return dict(instance_id='game', reset_generation=1)

    monkeypatch.setattr(fresh, 'state', live_state)
    monkeypatch.setattr(cli, '_select_cli_session', lambda *a: fresh)
    restored = cli._make_session(Namespace(), ClientState(str(tmp_path)))
    clock.elapsed += 9
    clock.wall += 9
    assert restored._next_auto_action_nonce() == 'saved'
    assert 'saved' in restored._active_action_nonces
    clock.elapsed += 2
    clock.wall += 2
    assert restored._next_auto_action_nonce() == 'saved'
    assert restored._auto_action_nonce_retired['saved'] == 'outcome_unconfirmed'


@pytest.mark.parametrize('clock_step', [-3600, 0, 3600])
def test_submission_retries_cannot_outlive_the_frozen_decision(clock, monkeypatch, clock_step):
    monkeypatch.setattr(module, '_AUTO_ACTION_NONCE_MAX_AGE_SECONDS', .5)
    peer = module.BridgeClient()
    peer.instance_id, peer._instance_reset_generation = 'game', 1
    starts = []
    monkeypatch.setattr(peer, '_get', lambda *a, **kw: (200, state()))

    def lose(path, body, *, timeout):
        starts.append(clock.elapsed)
        clock.sleep(timeout)
        if len(starts) == 1:
            clock.wall += clock_step
        return 0, None

    monkeypatch.setattr(peer, '_post', lose)
    result = peer.act_transaction(1, action_nonce='lost', accept_timeout=1)
    assert result['pending']
    assert starts and all(start < 1000.5 for start in starts)
    assert clock.elapsed <= 1000.5


@pytest.mark.parametrize('response', ['refused', 'busy', 'accepted', 'unknown'])
def test_local_expiry_is_owned_by_the_action_continuation(clock, monkeypatch, response):
    peer = module.BridgeClient()
    peer.instance_id, peer._instance_reset_generation = 'game', 1
    replies = {'refused': (400, dict(error='Invalid act')),
               'busy': (503, dict(error='reservation_busy', retryable=True, not_applied=True)),
               'accepted': (200, dict(action_nonce='one', transaction_state='accepted')),
               'unknown': (0, None)}
    monkeypatch.setattr(peer, '_get', lambda *a, **kw: (200, state()))
    monkeypatch.setattr(peer, '_post', lambda *a, **kw: replies[response])
    peer.act_transaction(1, action_nonce='one')
    if response in ('accepted', 'unknown'):
        assert set(peer._act_decision_deadlines) == {'one'}
        peer._retire_auto_action_nonce('one', 'outcome_unconfirmed')
    assert not peer._act_decision_deadlines


def test_reset_drops_local_expiry_metadata(clock):
    peer = module.BridgeClient()
    peer._uncertain_act_commands['old'] = dict(decision_expires_at=clock.wall + 10)
    peer._track_action_nonce('old')
    assert peer._act_decision_deadlines
    peer.reset_binding()
    assert not peer._act_decision_deadlines


@pytest.mark.parametrize('observe', ['auto', 'retry'])
@pytest.mark.parametrize('expiry', ['past', 'missing', 'invalid'])
def test_expired_wire_bound_is_retired_even_when_each_clock_read_advances(
        clock, monkeypatch, observe, expiry):
    peer = module.BridgeClient()
    command = dict(name='act', nonce='lost', args=dict(index=1),
                   decision_expires_at=clock.wall + 10)
    peer._uncertain_act_commands['lost'] = command
    peer._track_action_nonce('lost')
    command['decision_expires_at'] = {
        'past': clock.wall - 1, 'missing': None, 'invalid': float('nan'),
    }[expiry]

    def ticking_clock():
        clock.elapsed += .001
        return clock.elapsed

    monkeypatch.setattr(clock, 'monotonic', ticking_clock)
    monkeypatch.setattr(peer, '_get', lambda *a, **kw: pytest.fail('Retired act read the bridge'))
    monkeypatch.setattr(peer, '_post', lambda *a, **kw: pytest.fail('Retired act was submitted'))
    if observe == 'auto':
        assert peer._next_auto_action_nonce() == 'lost'
    else:
        result = peer.act_transaction(1, action_nonce='lost', accept_timeout=0)
        assert result['pending'] is False
    assert peer._auto_action_nonce_retired.get('lost') == 'outcome_unconfirmed'
    assert 'lost' not in peer._active_action_nonces
