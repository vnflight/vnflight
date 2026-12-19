"""The current prompt survives receipt congestion without blocking the engine."""
import threading
import time

import pytest

from test_transport_recovery import shim_client, eventually


@pytest.mark.parametrize('lost_kind', ['command_result', 'choice_resolved', 'reset'])
def test_receipt_overflow_retains_one_bounded_gap_without_claiming_not_applied(shim_client, lost_kind, monkeypatch):
    from vnflight.format import build_wait_data, format_wait_text
    client = shim_client
    client._critical_event_limit = 1
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    posts = []
    engine_thread = threading.current_thread()
    blocking_calls = []
    enqueueing = [False]
    def forbid_blocking(operation):
        if enqueueing[0] and threading.current_thread() is engine_thread:
            blocking_calls.append(operation)
            raise AssertionError('Receipt congestion must not block the engine thread: ' + operation)
    original_wait = client._outbox_condition.wait
    def wait(timeout=None):
        forbid_blocking('condition.wait')
        return original_wait(timeout)
    monkeypatch.setattr(client._outbox_condition, 'wait', wait)
    original_event_wait = threading.Event.wait
    def event_wait(event, timeout=None):
        forbid_blocking('event.wait')
        return original_event_wait(event, timeout)
    monkeypatch.setattr(threading.Event, 'wait', event_wait)
    class ObservedTime:
        def __getattr__(self, name):
            return getattr(time, name)
        def sleep(self, seconds):
            forbid_blocking('sleep')
            return time.sleep(seconds)
    namespace = client._queue_post.__func__.__globals__
    for name in ('time', '_vnf_time', '_vnf_time_module'):
        if name in namespace:
            monkeypatch.setitem(namespace, name, ObservedTime())
    def post(path, data, timeout=2):
        forbid_blocking('post')
        if data.get('nonce') == 'held':
            entered.set()
            assert release.wait(3)
        if path == '/event': posts.append(dict(data))
        if data.get('sentinel'): done.set()
        return {'ok': True}
    client._post = post
    try:
        retained = client._queue_post('/event', dict(type='command_result', command='save',
            nonce='held', success=True), return_item=True)
        assert entered.wait(1)
        before = dict(retained['data'])
        # Assert the nonblocking transport contract directly: unrelated Python
        # GC and host scheduling are not time spent waiting for receipt space.
        enqueueing[0] = True
        try:
            for i in range(100):
                path = '/reset' if lost_kind == 'reset' else '/event'
                item = dict(type=lost_kind, nonce='lost-%d' % i, request_id='request-%d' % i,
                            success=True, text='must not leak into diagnostic')
                assert client._queue_post(path, item, return_item=True) is None
                # An interleaved observation must not create another gap reserve.
                if i % 20 == 0:
                    client._queue_post('/event', dict(type='game_state', interactions=[]))
        finally:
            enqueueing[0] = False
        assert blocking_calls == []  # Also catches a swallowed guard exception.
        assert not release.is_set() and not done.is_set()
        assert retained['data'] == before
        gaps = [item for item in client._outbox if item['data'].get('type') == 'delivery_gap']
        assert len(gaps) == 1 and gaps[0]['data']['count'] == 100
        assert len(client._critical_event_items) == 1
        assert 'nonce' not in gaps[0]['data'] and 'text' not in gaps[0]['data']
        client._queue_post('/event', dict(type='game_state', sentinel=True))
        release.set()
        assert done.wait(2)
        assert posts[0] == before
        delivered = next(row for row in posts if row.get('type') == 'delivery_gap')
        assert delivered['reason'] == 'critical_queue_full' and delivered['count'] == 100
        rendered = format_wait_text(build_wait_data([delivered]), fmt='json')
        assert 'may have applied' in rendered['delivery_note']
        assert not [row for row in posts if row.get('nonce', '').startswith('lost-')]
    finally:
        release.set()


def test_inflight_receipt_gap_is_immutable_and_new_loss_gets_one_next_reserve(shim_client):
    client = shim_client
    client._critical_event_limit = 0
    entered, release, delivered = threading.Event(), threading.Event(), threading.Event()
    attempts = []
    def post(path, data, timeout=2):
        if path == '/transport': return {'ok': True}
        attempts.append(dict(data))
        if len(attempts) == 1:
            entered.set()
            assert release.wait(3)
            return None  # Its reply may have been lost after acceptance.
        if data['count'] == 20: delivered.set()
        return {'ok': True}
    client._post = post
    try:
        client._queue_post('/event', dict(type='command_result', command='save', nonce='first', success=True))
        assert entered.wait(1)
        for i in range(20):
            client._queue_post('/event', dict(type='command_result', command='save', nonce=str(i), success=True))
        assert len(client._outbox) == 1
        assert client._outbox[0]['data']['count'] == 20
        release.set()
        assert delivered.wait(2)
        assert attempts[0] == attempts[1] and attempts[0]['count'] == 1
        assert attempts[2]['_source_seq'] > attempts[0]['_source_seq']
    finally:
        release.set()


def test_new_loss_moves_unsent_summary_after_queued_reset(shim_client):
    from vnflight.bridge import GameState
    client, game = shim_client, GameState()
    client._critical_event_limit = 1
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    positions = []
    def post(path, data, timeout=2):
        if path == '/transport': return {'ok': True}
        if data.get('nonce') == 'held':
            entered.set()
            assert release.wait(3)
        positions.append(data['_source_seq'])
        if path == '/reset': game.reset()
        else: game.push_event(dict(data))
        if data.get('text') == 'After reset': done.set()
        return {'ok': True}
    client._post = post
    try:
        client._queue_post('/event', dict(type='command_result', command='save', nonce='held', success=True))
        assert entered.wait(1)
        client._queue_post('/event', dict(type='choice_resolved', request_id='lost-before'))
        gap = client._lifecycle_gap_item
        old_position = gap['data']['_source_seq']
        client._critical_event_limit = 2  # Admit a reset while the first receipt is held.
        reset = client._queue_post('/reset', {}, return_item=True)
        client._queue_post('/event', dict(type='choice_resolved', request_id='lost-after'))
        assert client._outbox == [reset, gap]
        assert gap['data']['_source_seq'] > reset['data']['_source_seq'] > old_position
        assert gap['data']['count'] == 2
        client._queue_post('/event', dict(type='narration', text='After reset'))
        release.set()
        assert done.wait(2)
        rows = game.get_state()['transcript']
        assert [row['type'] for row in rows] == ['delivery_gap', 'narration']
        assert rows[0]['count'] == 2 and positions == sorted(positions)
    finally:
        release.set()
        game._close_log()


@pytest.mark.parametrize('kind', ['choice_request', 'input_request'])
@pytest.mark.parametrize('ending', ['deliver', 'cancel', 'replace', 'enrich'])
def test_request_has_reserved_bounded_capacity_behind_a_receipt(shim_client, kind, ending):
    client = shim_client
    ns = client.push_request.__func__.__globals__
    ns.update(_vnf_context_token=lambda: 'owned-context',
              _vnf_stamp_startup_event=lambda event: event,
              _vnf_note_gameplay_event=lambda event: None, _vnf_restore_request=lambda event: None)
    client._critical_event_limit = 1
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    posts = []
    def post(path, data, timeout=2):
        if data.get('nonce') == 'held':
            entered.set()
            assert release.wait(2)
        posts.append((path, dict(data)))
        if data.get('sentinel'):
            done.set()
        return {'ok': True}
    client._post = post
    try:
        client._queue_post('/event', dict(type='command_result', command='save', nonce='held', success=True))
        assert entered.wait(1)
        start = time.monotonic()
        assert client.push_request(kind, req_id='original', prompt='owned', choices=['one', 'two']) == 'original'
        assert time.monotonic() - start < .1
        first = next(item for key, item in client._critical_event_items.items() if key[0] == 'request')
        stamp = first['data']['_source_seq']
        assert client.has_pending_critical_events()
        if ending == 'cancel':
            client.cancel_request_retry('original')
        elif ending in ('replace', 'enrich'):
            for revision in range(100):
                client.push_request(kind, req_id='next' if ending == 'replace' else 'original', revision=revision)
            assert len(client._critical_event_items) == 2  # Receipt plus latest unsent request.
            assert len([item for item in client._outbox if item['path'] == '/request']) == 1
        client._queue_post('/event', dict(type='game_state', sentinel=True))
        release.set()
        assert done.wait(2)
        requests = [data for path, data in posts if path == '/request']
        if ending == 'cancel':
            assert requests == []
        else:
            assert len(requests) == 1
            assert requests[0]['id'] == ('next' if ending == 'replace' else 'original')
            if ending == 'deliver':
                assert requests[0]['_source_seq'] == stamp
            else:
                assert requests[0]['revision'] == 99
        assert posts[0][1]['nonce'] == 'held' and posts[-1][1]['sentinel'] is True
        assert [data['_source_seq'] for path, data in posts] == sorted(data['_source_seq'] for path, data in posts)
        eventually(lambda: not client.has_pending_critical_events())
    finally:
        release.set()


def test_inflight_request_retry_keeps_occurrence_when_a_new_view_is_queued(shim_client):
    client = shim_client
    sent, entered, release, done = [], threading.Event(), threading.Event(), threading.Event()
    def post(path, body, timeout=2):
        sent.append(dict(body))
        if body.get('id') == 'first' and len(sent) == 1:
            entered.set()
            assert release.wait(2)
            return None
        if body.get('sentinel'):
            done.set()
        return {'ok': True}
    client._post = post
    try:
        client._queue_post('/request', dict(type='choice_request', id='first'))
        assert entered.wait(1)
        client._queue_post('/request', dict(type='choice_request', id='second'))
        client._queue_post('/event', dict(type='game_state', sentinel=True))
        release.set()
        assert done.wait(2)
        assert sent[0] == sent[1]
        assert [row.get('id') for row in sent[:3]] == ['first', 'first', 'second']
    finally:
        release.set()


def test_early_event_survives_without_late_init(shim_client, monkeypatch):
    event = dict(type="ending", text="End")
    monkeypatch.delitem(shim_client._dedup_event.__globals__, "_vnf_stamp_startup_event", raising=False)
    assert shim_client._dedup_event(event) is event


def test_overflow_reserve_stays_bounded_across_requests(shim_client):
    client = shim_client
    client._story_event_limit = 1
    client._post = lambda *a, **k: {"ok": True}
    with client._outbox_condition:
        client._queue_post("/event", dict(type="narration", text="held"))
        for i in range(50):
            client._queue_post("/request", dict(type="choice_request", request_id=str(i)))
            client._queue_post("/event", dict(type="narration", text=str(i), action_id=str(i)))
        gap, = [item for item in client._outbox if item["data"].get("type") == "delivery_gap"]
        assert gap["data"]["count"] == 50 and client._outbox[-1]["path"] == "/request"
        assert "action_id" not in gap["data"]
