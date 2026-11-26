"""HTTP server failures have a finite story budget without weakening receipts."""
import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest

from test_bridge_http import provisioned_bridge, _assign_slot
from test_transport_recovery import shim_client, eventually
from vnflight.bridge import GameState
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, bridge_error_payload


def http_transport(client, respond):
    """Exercise the real shim HTTP classification with actual HTTPError objects."""
    requests = []

    def urlopen(request, timeout):
        path = urllib.parse.urlsplit(request.full_url).path
        path = path[path.find('/', 1):]  # Remove the numeric slot prefix.
        data = json.loads(request.data)
        requests.append((path, data))
        status, body = respond(path, data)
        if status is None:
            raise urllib.error.URLError('connection lost without an HTTP response')
        stream = io.BytesIO(json.dumps(body).encode('utf-8'))
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, 'owned failure', {}, stream)
        return stream

    client.slot_id = 1
    client._cfg = SimpleNamespace(enabled=True, debug=False,
        bridge_url='http://owned.invalid', shim_token='owned-token')
    client._post.__func__.__globals__.update(
        _VNF_HAS_URLLIB=True, _vnf_is_legacy=False,
        _vnf_urllib_request=SimpleNamespace(Request=urllib.request.Request, urlopen=urlopen),
        _VNFLIGHT_SHIM_PROTOCOL_VERSION=SHIM_PROTOCOL_VERSION,
    )
    return requests


@pytest.mark.parametrize('status', [500, 502, 503])
@pytest.mark.parametrize('committed', [False, True])
def test_persistent_story_http_error_has_ordered_uncertain_gap_or_deduplicated_story(
    provisioned_bridge, shim_client, status, committed,
):
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    shim_client._source_id = fx.clients[slot].fixture_shim_instance
    game = fx.manager.get(slot)

    def respond(path, data):
        if data.get('text') == 'uncertain':
            if committed:
                fx.post('/' + str(slot) + path, data)
            return status, {'error': 'owned server failure'}
        code, body, _ = fx.post('/' + str(slot) + path, data)
        return code, body

    requests = http_transport(shim_client, respond)
    for row in (
        dict(type='narration', text='before'),
        dict(type='narration', text='uncertain', timeline_serial=7, action_id='causal-action'),
        dict(type='command_result', command='save', nonce='receipt', success=True),
        dict(type='narration', text='after'),
    ):
        shim_client._queue_post('/event', row)
    eventually(lambda: any(row.get('text') == 'after' for row in game.transcript))
    eventually(lambda: not shim_client._story_event_items and not shim_client.has_pending_critical_events())
    attempts = [row for path, row in requests if row.get('text') == 'uncertain']
    gaps = [row for path, row in requests if row.get('type') == 'delivery_gap']
    assert len(attempts) == shim_client._delivery_attempt_limit == 4
    assert all(row == attempts[0] for row in attempts)
    assert len(gaps) == 1
    gap = gaps[0]
    assert gap['reason'] == 'delivery_unconfirmed'
    for key in ('_source_id', '_source_seq', '_source_ts', '_source_lane', 'timeline_serial', 'action_id'):
        assert gap[key] == attempts[0][key]
    rows = list(game.transcript)
    assert [row['_source_seq'] for row in rows] == [1, 2, 3, 4]
    assert [row['type'] for row in rows] == [
        'narration', 'narration' if committed else 'delivery_gap', 'command_result', 'narration']
    assert rows[2]['nonce'] == 'receipt'
    assert not any(path == '/transport' for path, _ in requests)
    assert game.transport_status()['state'] == 'healthy'


def test_busy_and_no_response_do_not_spend_or_reset_http_failure_budget(shim_client):
    # Three server errors, interspersed with longer connection/busy stretches,
    # must retain the exact occurrence. Only the fourth server error retires it.
    sequence = iter(
        [(500, {})] + [(None, {})] * 6 +
        [(503, bridge_error_payload({'error': 'reservation_busy'}, 'reservation_busy'))] * 6 +
        [(502, {})] + [(503, bridge_error_payload({'error': 'reset_storage_unavailable'}, 'reset_storage_unavailable'))] * 6 +
        [(503, {}), (None, {}), (500, {})])
    shim_client._delivery_retry_delay = .0001

    def respond(path, data):
        if data.get('type') == 'narration':
            return next(sequence)
        return 200, {'ok': True}

    requests = http_transport(shim_client, respond)
    shim_client._queue_post('/event', dict(type='narration', text='retained'))
    eventually(lambda: not shim_client._story_event_items)
    rows = [row for path, row in requests]
    assert len(rows) == 24
    assert all(row == rows[0] for row in rows[:-1])
    assert rows[-1]['type'] == 'delivery_gap'
    assert rows[-1]['reason'] == 'delivery_unconfirmed'
    assert shim_client._transport_suspension is None


def test_transient_http_failure_recovers_without_gap_and_next_story_has_own_budget(shim_client):
    counts = {}

    def respond(path, data):
        text = data.get('text')
        counts[text] = counts.get(text, 0) + 1
        return (500, {}) if counts[text] <= 3 else (200, {'ok': True})

    requests = http_transport(shim_client, respond)
    for text in ('first', 'second'):
        shim_client._queue_post('/event', dict(type='narration', text=text))
    eventually(lambda: not shim_client._story_event_items)
    assert counts == {'first': 4, 'second': 4}
    assert [row['text'] for _, row in requests] == ['first'] * 4 + ['second'] * 4
    assert all(row['type'] == 'narration' for _, row in requests)


def test_failed_gap_is_retained_and_reports_degraded_until_recovery(shim_client):
    repaired = threading.Event()
    game = GameState()
    def respond(path, data):
        if path == '/transport':
            return 200, game.transport_status(data)
        if data.get('type') == 'narration':
            return 500, {}
        if data.get('type') == 'delivery_gap' and not repaired.is_set():
            return 503, {}
        return 200, {'ok': True}
    requests = http_transport(shim_client, respond)
    shim_client._queue_post('/event', dict(type='narration', text='unconfirmed'))
    shim_client._queue_post('/event', dict(type='command_result', nonce='later'))
    eventually(lambda: game.transport_status()['state'] == 'degraded')
    pending = game.transport_status()
    assert pending['event_type'] == 'delivery_gap'
    assert pending['last_result'] == 'server_error'
    assert pending['reason'] == 'error_contract_missing'
    assert shim_client._story_event_items
    repaired.set()
    eventually(lambda: not shim_client._story_event_items and not shim_client.has_pending_critical_events())
    assert game.transport_status()['state'] == 'healthy'
    rows = [row for path, row in requests if path == '/event']
    assert rows[-1]['type'] == 'command_result'
    gaps = [row for row in rows if row['type'] == 'delivery_gap']
    assert len(gaps) >= 5 and all(row == gaps[0] for row in gaps)
    assert shim_client._transport_suspension is None


@pytest.mark.parametrize('failures', [5, 12])
def test_journal_retryable_503_never_turns_story_into_gap(shim_client, failures):
    count = [0]
    def respond(path, data):
        count[0] += 1
        if count[0] <= failures:
            return 503, {'error': 'event_journal_unavailable', 'error_class': 'retry', 'retryable': True}
        return 200, {'ok': True}
    requests = http_transport(shim_client, respond)
    shim_client._queue_post('/event', dict(type='narration', text='retained'))
    shim_client._queue_post('/event', dict(type='command_result', nonce='later'))
    eventually(lambda: not shim_client._story_event_items and not shim_client.has_pending_critical_events())
    assert len(requests) == failures + 2
    assert all(row == requests[0][1] for _, row in requests[:-1])
    assert requests[-1][1]['nonce'] == 'later'
    assert not any(row.get('type') == 'delivery_gap' for _, row in requests)


def test_bridge_event_journal_failure_declares_retryable(provisioned_bridge, monkeypatch):
    from vnflight.bridge import TransactionJournalError
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    game = fx.manager.get(slot)
    def fail(_body):
        raise TransactionJournalError('journal unavailable')
    monkeypatch.setattr(game, 'push_event', fail)
    status, data, _ = fx.post('/%s/event' % slot, {'type': 'narration', 'text': 'owned'})
    assert status == 503
    assert data['error'] == 'event_journal_unavailable'
    assert data['error_class'] == 'retry' and data['retryable'] is True


def test_http_error_receipt_stays_suspended_until_explicit_retry(shim_client):
    game = GameState()
    repaired = threading.Event()

    def respond(path, data):
        if path == '/transport':
            return 200, game.transport_status(data)
        if data.get('nonce') == 'receipt' and not repaired.is_set():
            return 500, {}
        return 200, {'ok': True}

    requests = http_transport(shim_client, respond)
    shim_client._queue_post('/event', dict(type='command_result', nonce='receipt'))
    shim_client._queue_post('/event', dict(type='narration', text='later'))
    eventually(lambda: game.transport_status().get('state') == 'suspended')
    status = game.transport_status()
    assert status['retryable'] and status['reason'] == 'delivery_unconfirmed'
    assert shim_client.has_pending_critical_events()
    events = [row for path, row in requests if path == '/event']
    assert len(events) == 4 and all(row == events[0] for row in events)
    repaired.set()
    assert game.retry_transport(status['suspension_id'])['accepted']
    eventually(lambda: not shim_client.has_pending_critical_events() and not shim_client._story_event_items)
    events = [row for path, row in requests if path == '/event']
    assert len(events) == 6 and events[4] == events[0]
    assert events[5]['text'] == 'later'
    assert game.transport_status()['state'] == 'healthy'


@pytest.mark.parametrize('phase', ['suspended', 'healthy'])
def test_http_error_transport_status_is_not_a_recovery_acknowledgment(shim_client, phase):
    game = GameState()
    repaired = threading.Event()
    status_failed = threading.Event()
    allow_status = threading.Event()

    def respond(path, data):
        if path == '/transport':
            if data['state'] == phase and not allow_status.is_set():
                status_failed.set()
                return 500, {}
            return 200, game.transport_status(data)
        if data.get('nonce') == 'receipt' and not repaired.is_set():
            return 500, {}
        return 200, {'ok': True}

    requests = http_transport(shim_client, respond)
    shim_client._queue_post('/event', dict(type='command_result', nonce='receipt'))
    shim_client._queue_post('/event', dict(type='narration', text='later'))
    if phase == 'healthy':
        eventually(lambda: game.transport_status().get('state') == 'suspended')
        repaired.set()
        assert game.retry_transport(game.transport_status()['suspension_id'])['accepted']
    assert status_failed.wait(1)
    if phase == 'suspended':
        assert shim_client.has_pending_critical_events()
        assert shim_client._transport_suspension is not None
        assert not any(row.get('text') == 'later' for _, row in requests)
    else:
        # Failure to publish aggregate health cannot hold an acknowledged
        # receipt or the later story. The idle worker retries only the report.
        eventually(lambda: any(row.get('text') == 'later' for _, row in requests))
        assert not shim_client.has_pending_critical_events()
        assert game.transport_status()['state'] == 'suspended'
    allow_status.set()
    if phase == 'suspended':
        eventually(lambda: game.transport_status().get('state') == 'suspended')
        repaired.set()
        assert game.retry_transport(game.transport_status()['suspension_id'])['accepted']
    eventually(lambda: not shim_client.has_pending_critical_events() and not shim_client._story_event_items)
    eventually(lambda: game.transport_status()['state'] == 'healthy')
    assert shim_client._transport_suspension is None


@pytest.mark.parametrize('path,data', [('/event', {'type': 'game_state'}), ('/event', {'type': 'screenshot', 'image': 'owned'})])
def test_nonretained_http_failure_is_not_exposed_as_success(shim_client, path, data):
    requests = http_transport(shim_client, lambda path, data: (500, {}))
    result = shim_client._queue_post(path, data, wait=True)
    assert result is None
    assert len(requests) == 1


def test_uncertain_gap_text_does_not_claim_rejection_or_known_loss():
    from vnflight.format import build_wait_data, format_event, format_wait_text
    row = dict(type='delivery_gap', reason='delivery_unconfirmed', count=2)
    data = build_wait_data([row])
    assert data['story'] == []
    for rendered in [format_event(row, verbose=False)] + [
        str(format_wait_text(data, fmt=fmt)) for fmt in ('text', 'json', 'quiet')
    ]:
        assert 'could not be confirmed' in rendered
        assert 'may be unavailable' in rendered
        assert 'queue was full' not in rendered and 'rejected delivery' not in rendered


@pytest.mark.parametrize('outage_seconds', [3, 6, 12])
def test_real_bridge_journal_outage_recovers_complete_transcript(
    provisioned_bridge, shim_client, monkeypatch, outage_seconds,
):
    import time
    from vnflight.bridge import TransactionJournalError
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    game = fx.manager.get(slot)
    shim_client._source_id = fx.clients[slot].fixture_shim_instance
    original = game.push_event
    start = time.monotonic()
    def push(row):
        if time.monotonic() - start < outage_seconds:
            raise TransactionJournalError('temporary journal outage')
        return original(row)
    monkeypatch.setattr(game, 'push_event', push)
    def respond(path, row):
        status, body, _ = fx.post('/%s%s' % (slot, path), row)
        return status, body
    requests = http_transport(shim_client, respond)
    shim_client._delivery_retry_delay = .1
    for text in ('Before', 'During', 'After'):
        shim_client._queue_post('/event', {'type':'narration','text':text})
    shim_client._queue_post('/event', {'type':'command_result','nonce':'later','command':'save','success':True})
    deadline = start + outage_seconds + 4
    states = set()
    while time.monotonic() < deadline and shim_client.has_pending_critical_events():
        states.add(game.transport_status()['state'])
        time.sleep(.02)
    assert 'retrying' in states
    if outage_seconds >= 10:
        assert 'degraded' in states
    assert [r['text'] for r in game.transcript if r['type']=='narration'] == ['Before','During','After']
    assert not any(r['type']=='delivery_gap' for r in game.transcript)
    assert game.transcript[-1]['nonce']=='later'
    assert not shim_client.has_pending_critical_events()
    assert game.transport_status()['state']=='healthy'
    first=[r for _,r in requests if r.get('text')=='Before']
    assert len(first)>4 and all(r==first[0] for r in first)
