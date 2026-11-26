"""Busy is explicit non-acceptance, not permission to drop or replay an action."""
import threading
import time
import urllib.request
from types import SimpleNamespace

import pytest
from credential_helpers import provision
from test_session_runtime import running_bridge
from test_transport_recovery import shim_client, eventually
from vnflight.bridge import BridgeHandler
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


BUSY = {"error": "reservation_busy", "retryable": True}


def test_story_posts_survive_stall_and_late_ack_without_overtaking(running_bridge, shim_client):
    owner = provision(running_bridge, 'late-story')
    slot = owner.credential.binding.slot_id
    shim_client.slot_id = slot
    shim_client._source_id = owner.fixture_shim_instance
    shim_client._cfg = SimpleNamespace(enabled=True, debug=False,
        bridge_url=owner.bridge_url, shim_token=owner.fixture_shim_token)
    ns = shim_client._post.__func__.__globals__
    ns.update(_VNF_HAS_URLLIB=True, _vnf_is_legacy=False,
              _vnf_urllib_request=urllib.request,
              _VNFLIGHT_SHIM_PROTOCOL_VERSION=SHIM_PROTOCOL_VERSION)
    game = running_bridge.slots.get(slot)
    assert shim_client._queue_post('/event', {'type': 'narration', 'text': 'base'}, wait=True).get('seq')
    # Actual HTTP timeouts leave handler threads alive. The retained story
    # occurrence must retry in place while the original handler may still commit.
    with running_bridge.slots._lock:
        for number in range(8):
            shim_client._queue_post('/event', {'type': 'narration', 'text': 'late-%s' % number})
        deadline = time.monotonic() + 5
        while shim_client._outbox_failure_streak < 1:
            assert time.monotonic() < deadline
            time.sleep(.02)
        assert not shim_client.has_pending_critical_events()
        assert len(shim_client._story_event_items) == 8
        assert len(shim_client._outbox) == 7
        assert [row.get('text') for row in game.transcript] == ['base']
    deadline = time.monotonic() + 5
    while len(game.transcript) < 9:
        assert time.monotonic() < deadline
        time.sleep(.02)
    assert [row.get('text') for row in game.transcript] == ['base'] + ['late-%s' % n for n in range(8)]
    eventually(lambda: not shim_client.has_pending_critical_events())
    assert shim_client._transport_suspension is None


@pytest.mark.parametrize("critical_first", [False, True])
def test_real_busy_bridge_retains_story_and_receipt_order(running_bridge, shim_client, monkeypatch, critical_first):
    owner = provision(running_bridge, 'busy-story')
    slot = owner.credential.binding.slot_id
    shim_client.slot_id = slot
    shim_client._source_id = owner.fixture_shim_instance
    shim_client._cfg = SimpleNamespace(enabled=True, debug=False,
        bridge_url=owner.bridge_url, shim_token=owner.fixture_shim_token)
    ns = shim_client._post.__func__.__globals__
    ns.update(_VNF_HAS_URLLIB=True, _vnf_is_legacy=False,
              _vnf_urllib_request=urllib.request,
              _VNFLIGHT_SHIM_PROTOCOL_VERSION=SHIM_PROTOCOL_VERSION)
    monkeypatch.setattr(BridgeHandler, 'OPERATION_LOCK_TIMEOUT', .02)
    game = running_bridge.slots.get(slot)
    busy = threading.Event()
    attempts = []
    original = shim_client._post
    def post(path, data, timeout=2):
        response = original(path, data, timeout)
        attempts.append((dict(data), response))
        if len(attempts) >= 5:
            busy.set()
        return response
    shim_client._post = post
    with running_bridge.slots.authority.operation_lock(slot):
        first = {'type': 'narration', 'text': 'first'}
        receipt = {'type': 'command_result', 'command': 'save', 'nonce': 'receipt', 'success': True}
        for event in ([receipt, first] if critical_first else [first, receipt]):
            shim_client._queue_post('/event', event)
        shim_client._queue_post('/event', {'type': 'narration', 'text': 'last'})
        assert busy.wait(2)
        assert all(result.get('_vnf_delivery_busy') for _, result in attempts)
        assert all(data == attempts[0][0] for data, _ in attempts)
        assert not game.transcript
        assert shim_client._transport_suspension is None
    eventually(lambda: len(game.transcript) == 3)
    rows = list(game.transcript)
    assert [row.get('text') or row.get('nonce') for row in rows] == (['receipt', 'first', 'last'] if critical_first else ['first', 'receipt', 'last'])
    assert len({row['_source_seq'] for row in rows}) == 3
    assert shim_client._transport_suspension is None


def test_client_retries_same_payload_with_backoff_after_busy(running_bridge, monkeypatch):
    client = provision(running_bridge, 'busy-client')
    monkeypatch.setattr(BridgeHandler, 'OPERATION_LOCK_TIMEOUT', .02)
    gate = running_bridge.slots.authority.operation_lock(client.credential.binding.slot_id)
    locked, release = threading.Event(), threading.Event()
    def hold():
        with gate:
            locked.set()
            release.wait(2)
    holder = threading.Thread(target=hold)
    holder.start()
    assert locked.wait(1)
    calls = []
    original = client._request
    def request(*args, **kwargs):
        calls.append((time.monotonic(), dict(kwargs['data'])))
        if len(calls) == 3:
            release.set()
        return original(*args, **kwargs)
    monkeypatch.setattr(client, '_request', request)
    command = {'name': 'advance', 'nonce': 'same-on-every-retry'}
    try:
        code, reply = client._post('/command', command, timeout=2)
        assert code == 200, reply
        assert len(calls) == 3
        assert all(data == command for _, data in calls)
        assert calls[1][0] - calls[0][0] >= .04
    finally:
        release.set()
        holder.join(2)


@pytest.mark.parametrize('uncertain_first', [False, True])
def test_busy_act_never_hides_prior_uncertain_acceptance(monkeypatch, uncertain_first):
    from vnflight.client import BridgeClient
    from credential_helpers import scripted_credential
    client = BridgeClient(credential=scripted_credential("http://127.0.0.1:8385"))
    monkeypatch.setattr(client, '_get', lambda *a, **k: (200, {'instance_id': 'live', 'reset_generation': 0}))
    responses = iter([(0, {}) if uncertain_first else (503, BUSY), (503, BUSY)])
    monkeypatch.setattr(client, '_post', lambda *a, **k: next(responses))
    result = client.act_transaction('Go', action_nonce='same')
    assert result['transaction_state'] == ('acceptance_unknown' if uncertain_first else 'rejected')
    assert result['action_nonce'] == 'same'
    if not uncertain_first:
        assert result['reason'] == 'reservation_busy'
        assert result['retry_safe'] and not result['mutation_may_have_applied']


def test_command_busy_is_not_reported_as_uncertain(running_bridge, monkeypatch):
    client = provision(running_bridge, 'busy-command')
    monkeypatch.setattr(client, '_post', lambda *a, **k: (503, BUSY))
    result = client.command('advance', _fresh_nonce='same-command')
    assert result['reason'] == 'reservation_busy'
    assert result['command_nonce'] == 'same-command'
    assert not result['acceptance_unknown']
    assert not result['mutation_may_have_applied']


def test_busy_on_a_later_act_call_cannot_erase_uncertain_acceptance(monkeypatch):
    from vnflight.client import BridgeClient
    from credential_helpers import scripted_credential
    client = BridgeClient(credential=scripted_credential('http://127.0.0.1:8385'))
    monkeypatch.setattr(client, '_get', lambda *a, **k: (200, {'instance_id': 'live', 'reset_generation': 0}))
    monkeypatch.setattr(client, '_post', lambda *a, **k: (0, {}))
    assert client.act_transaction('Go', action_nonce='lost')['pending']
    monkeypatch.setattr(client, '_post', lambda *a, **k: (503, BUSY))
    result = client.act_transaction('Go', action_nonce='lost')
    assert result['transaction_state'] == 'acceptance_unknown', result
    assert result.get('mutation_may_have_applied') is not False


def test_definitive_nonce_result_can_resolve_earlier_uncertainty(monkeypatch):
    from vnflight.client import BridgeClient
    from credential_helpers import scripted_credential
    client = BridgeClient(credential=scripted_credential('http://127.0.0.1:8385'))
    monkeypatch.setattr(client, '_get', lambda *a, **k: (200, {'instance_id': 'live', 'reset_generation': 0}))
    monkeypatch.setattr(client, '_post', lambda *a, **k: (0, {}))
    assert client.act_transaction('Go', action_nonce='lost')['pending']
    outcome = dict(action_nonce='lost', deduplicated=True, transaction_state='failed',
                   dispatched=False, outcome_unconfirmed=False, error='Reset before dispatch')
    monkeypatch.setattr(client, '_post', lambda *a, **k: (409, dict(outcome)))
    assert client.act_transaction('Go', action_nonce='lost') == outcome
    assert 'lost' not in client._uncertain_act_commands


def test_busy_post_stops_at_its_budget(monkeypatch):
    from vnflight import client as client_module
    now = [0.]
    monkeypatch.setattr(client_module.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(client_module.time, 'sleep', lambda delay: now.__setitem__(0, now[0] + delay))
    from vnflight.client import BridgeClient
    from credential_helpers import scripted_credential
    client = BridgeClient(credential=scripted_credential('http://127.0.0.1:8385'))
    calls = []
    def request(*a, **k):
        calls.append(k['deadline'])
        return 503, BUSY
    monkeypatch.setattr(client, '_request', request)
    assert client._post('/command', {'nonce': 'same'}, timeout=.08) == (503, BUSY)
    assert len(calls) == 2
    assert len(set(calls)) == 1
