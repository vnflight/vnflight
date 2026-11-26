"""Transport recovery must make progress without another game action."""
import threading
import time

import pytest

from test_bridge_http import provisioned_bridge, _assign_slot
from test_story_server_errors import http_transport
from test_transport_recovery import shim_client, eventually
from vnflight.bridge import GameState
from vnflight.handlers import _surface_transport_suspension, render_tool_result_text
from vnflight.jsonl_store import JsonlStore
from vnflight.shim_schema import bridge_error_payload


@pytest.mark.parametrize('after_busy', ['accepted', 'rejected', 'no_response'])
def test_retired_observation_cannot_leave_retry_health(shim_client, after_busy):
    game = GameState()
    shim_client.DELIVERY_HEALTH_RETRY_SECONDS = 0
    count = [0]
    def respond(path, row):
        if path == '/transport':
            return 200, game.transport_status(row)
        count[0] += 1
        if count[0] == 1:
            return 503, bridge_error_payload({'error': 'reservation_busy'}, 'reservation_busy')
        if after_busy == 'rejected':
            return 400, bridge_error_payload({'error': 'bad observation'}, 'invalid_payload')
        return 200, {'ok': True}
    http_transport(shim_client, respond)
    if after_busy == 'no_response':
        post = shim_client._post
        def fail_after_busy(path, row, timeout=2):
            if path == '/event' and 0 < count[0] < 6:
                count[0] += 1
                return None
            return post(path, row, timeout)
        shim_client._post = fail_after_busy
    shim_client._queue_post('/event', {'type': 'game_state'})
    eventually(lambda: count[0] >= 2 and game.transport_status()['state'] == 'healthy')
    assert shim_client._transport_suspension is None


def test_bridge_journal_overlay_does_not_hold_acknowledged_shim_item(shim_client):
    game = GameState()
    game._note_journal_failure()
    shim_client.DELIVERY_HEALTH_RETRY_SECONDS = 0
    count = [0]
    def respond(path, row):
        if path == '/transport':
            return 200, game.transport_status(row)
        count[0] += 1
        if count[0] == 1:
            return 503, bridge_error_payload({'error': 'reservation_busy'}, 'reservation_busy')
        return 200, {'ok': True}
    sent = http_transport(shim_client, respond)
    shim_client._queue_post('/event', {'type': 'narration', 'text': 'one'})
    shim_client._queue_post('/event', {'type': 'command_result', 'nonce': 'after'})
    eventually(lambda: not shim_client._story_event_items and not shim_client.has_pending_critical_events())
    assert any(row.get('nonce') == 'after' for _, row in sent)
    assert game.transport_status()['state'] == 'retrying'
    assert game.transport['state'] == 'healthy'


def test_health_report_retry_when_idle_does_not_replay_event(shim_client):
    game = GameState()
    shim_client.DELIVERY_HEALTH_RETRY_SECONDS = 0
    calls = []
    clears = [0]
    def post(path, row, timeout=2):
        if path == '/transport':
            if row['state'] == 'healthy':
                clears[0] += 1
                if clears[0] == 1:
                    return None
            return game.transport_status(row)
        calls.append(row)
        if len(calls) == 1:
            return {'_vnf_delivery_busy': True, 'reason': 'reservation_busy'}
        return {'ok': True}
    shim_client._post = post
    shim_client._queue_post('/event', {'type': 'game_state'})
    eventually(lambda: clears[0] >= 2 and game.transport_status()['state'] == 'healthy')
    assert len(calls) == 2


def test_healthy_idle_worker_waits_for_notification_without_py2_polling(shim_client, monkeypatch):
    waits = []
    condition = shim_client._outbox_condition
    original = condition.wait
    def observe(timeout=None):
        waits.append(timeout)
        return original(timeout)
    monkeypatch.setattr(condition, 'wait', observe)
    with condition:
        condition.notify_all()
    eventually(lambda: waits)
    assert waits == [None]


@pytest.mark.parametrize('kind', ['event', 'snapshot', 'admission', 'meta'])
def test_real_journal_failure_heals_without_game_or_client_traffic(provisioned_bridge, monkeypatch, kind):
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    game = fx.manager.get(slot)
    original = JsonlStore.append
    broken = threading.Event()
    broken.set()
    def append(store, **kwargs):
        if broken.is_set():
            raise OSError('owned disk outage')
        return original(store, **kwargs)
    monkeypatch.setattr(JsonlStore, 'append', append)
    record = {'action_nonce': 'owned', 'revision': 1, 'transaction_state': 'accepted'}
    operation = {
        'event': lambda: game._persist_transaction_event('owned', {'type': 'narration', 'text': 'kept'}),
        'snapshot': lambda: game._persist_transaction_snapshot(record),
        'admission': lambda: game._persist_transaction(record),
        'meta': game._persist_transaction_meta,
    }[kind]
    assert operation() is False
    assert game.transport_status()['state'] == 'retrying'
    game.transport_status({'state': 'healthy'})
    assert game.transport_status()['state'] == 'retrying'
    broken.clear()
    # Only the server's maintenance worker retries. Reading these facts does
    # not flush and no new event/request is needed to make recovery happen.
    eventually(lambda: game.transport_status()['state'] == 'healthy')
    assert not game._transaction_event_backlog
    assert not game._transaction_snapshot_backlog
    assert game.transport_status()['journal']['ok']


def test_journal_compaction_failure_is_visible_and_recovery_probes_real_storage(tmp_path, monkeypatch):
    import vnflight.bridge as bridge
    game = GameState(storage_dir=str(tmp_path))
    game.configure_identity(1, 'owned-compaction', 1)
    assert game._persist_transaction_meta()
    game._MAX_TRANSACTION_JOURNAL_BYTES = 1
    original = bridge.tempfile.mkstemp
    attempts = []
    def full_disk(*args, **kwargs):
        attempts.append(kwargs.get('prefix'))
        raise OSError('owned full disk')
    monkeypatch.setattr(bridge.tempfile, 'mkstemp', full_disk)
    assert game._maybe_rewrite_transaction_journal() is False
    assert len(attempts) == 1
    assert attempts[0].startswith('.seal-v2-')  # Compaction stages carry process ownership.
    assert game.transport_status()['state'] == 'retrying'
    before = game.transport_status()['journal']['at']
    monkeypatch.setattr(bridge.tempfile, 'mkstemp', original)
    game.retry_journal()
    assert game.transport_status()['state'] == 'healthy'
    assert game.transport_status()['journal']['at'] >= before


@pytest.mark.parametrize('health', ['retrying', 'degraded'])
def test_inflight_act_waits_through_ambient_retry(provisioned_bridge, health):
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    game, client = fx.manager.get(slot), fx.clients[slot]
    game.set_pending_request({'type': 'choice_request', 'id': 'm1', 'choices': ['Go', 'Stay']})
    command = {'name': 'act', 'args': {'index': 1, 'decision': game.get_state()['decision']},
               'nonce': 'a1', 'reset_generation': game.reset_generation}
    assert game.submit_command_with_ack(command)[0]
    game.consume_command()
    game.transport_status({'state': health, 'reason': 'event_journal_unavailable'})
    def deliver():
        time.sleep(.3)
        game.push_event({'type': 'command_result', 'command': 'act', 'nonce': 'a1',
                         'success': True, 'resolved_as': 'choice', 'label': 'Go'})
        game.push_event({'type': 'narration', 'text': 'You go.'})
        game.transport_status({'state': 'healthy'})
    worker = threading.Thread(target=deliver)
    worker.start()
    try:
        result = client._wait_action_transaction('a1', timeout=3, min_wait=.5)
        assert any(row.get('text') == 'You go.' for row in result.events)
        assert result.transaction['transaction_state'] != 'accepted'
    finally:
        worker.join()


@pytest.mark.parametrize('state', ['healthy', 'retrying', 'degraded', 'suspended'])
def test_ambient_transport_preserves_action_outcome(state):
    out = dict(error='real failure', warning='load pending', reason='load_unconfirmed', success=False)
    original = dict(out)
    _surface_transport_suspension(out, dict(state=state, rejected_gap_count=1))
    assert all(out[key] == value for key, value in original.items())
    rendered = render_tool_result_text(out)
    assert 'real failure' in rendered and 'load pending' in rendered and 'Transport:' in rendered
