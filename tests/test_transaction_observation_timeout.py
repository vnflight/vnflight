"""A local receipt-read timeout cannot erase a known per-nonce outcome."""
from types import SimpleNamespace
import time

import pytest

from vnflight import client as client_module
from vnflight.action_outcome import action_outcome
from vnflight.client import BridgeClient


@pytest.mark.parametrize('state', ['accepted', 'applied', 'settled', 'failed', 'rejected'])
@pytest.mark.parametrize('failure', ['timeout', 'disconnect', 401, 403, 410, 503])
def test_later_read_failure_keeps_last_observed_transaction(monkeypatch, state, failure):
    now = [100.0]
    clock = SimpleNamespace(**{name: getattr(time, name) for name in dir(time)})
    clock.time = clock.monotonic = lambda: now[0]
    clock.sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
    monkeypatch.setattr(client_module, 'time', clock)
    client = BridgeClient('http://127.0.0.1:1')
    observed = dict(action_nonce='same', action_id=1, transaction_state=state,
                    pending=state in ('accepted', 'applied'))
    if state in ('failed', 'rejected'):
        observed['error'] = 'Native refusal'
    calls = []

    def get(path, params=None, timeout=0):
        assert path == '/transaction'
        calls.append(params)
        if len(calls) == 1:
            return 200, {'transaction': dict(observed)}
        now[0] += timeout
        if failure == 'timeout':
            return 0, {'error': 'timed out', 'reason': 'request_timeout'}
        if failure == 'disconnect':
            client._bridge_up = False
            return 0, {'error': 'owned disconnect'}
        return failure, {'error': 'owned HTTP failure'}

    monkeypatch.setattr(client, '_get', get)
    # Keep terminal records under observation too, to catch a trailing read
    # revoking already-confirmed success or failure.
    result = client._wait_action_transaction('same', timeout=1, min_wait=1)
    assert len(calls) >= 2
    assert result.transaction['transaction_state'] == state
    assert result.transaction['action_nonce'] == 'same'
    assert result.transaction.get('error') == observed.get('error')
    diagnostic = result.transaction['receipt_read_error']
    if failure == 'timeout':
        assert diagnostic['reason'] == 'request_timeout'
    elif failure == 'disconnect':
        assert diagnostic['reason'] == 'bridge_unreachable'
    else:
        assert diagnostic['http_status'] == failure
    assert action_outcome({'transaction': result.transaction}) == {
        'accepted': 'pending', 'applied': 'applied', 'settled': 'applied',
        'failed': 'failed', 'rejected': 'refused'}[state]


@pytest.mark.parametrize('code,reason', [(0, 'request_timeout'), (0, 'disconnect'), (503, 'busy')])
def test_failed_read_without_an_observed_receipt_remains_unconfirmed(monkeypatch, code, reason):
    client = BridgeClient('http://127.0.0.1:1')
    monkeypatch.setattr(client, '_get', lambda *a, **k:
        (code, {'error': 'owned failed read', 'reason': reason}))
    result = client._wait_action_transaction('unknown', timeout=0)
    assert result.transaction['transaction_state'] == 'acceptance_unknown'
    if reason == 'request_timeout':
        assert result.transaction['reason'] == 'transaction_read_timeout'
    elif reason == 'disconnect':
        assert result.transaction['reason'] == 'bridge_unreachable'
    else:
        assert result.transaction['http_status'] == code
    assert action_outcome({'transaction': result.transaction}) == 'unconfirmed'
