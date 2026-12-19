"""Drive the real queue and worker with independent elapsed and epoch clocks."""
import ast
import threading
from types import SimpleNamespace as NS

import pytest

from test_shim_static import exec_shim_nodes, parse_shim_python


class DeliveryClock:
    def __init__(self):
        self.elapsed = 0.0
        self.wall = 1700000000.0
        self.waits = 0
        self.on_event_wait = None
        self.on_condition_wait = None

    def wait(self, seconds, callback):
        self.waits += 1
        if self.waits > 100:
            pytest.fail('Delivery exceeded its bounded test schedule')
        if callback:
            callback(seconds)
        else:
            assert seconds is not None
            self.elapsed += seconds

    def event(self):
        clock = self

        class Event:
            signalled = False

            def set(self):
                self.signalled = True

            def is_set(self):
                return self.signalled

            def wait(self, timeout=None):
                if not self.signalled:
                    clock.wait(timeout, clock.on_event_wait)
                return self.signalled

        return Event()

    def condition(self):
        clock = self

        class Condition:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def notify_all(self):
                pass

            def wait(self, timeout=None):
                clock.wait(timeout, clock.on_condition_wait)

        return Condition()


@pytest.fixture
def delivery():
    clock = DeliveryClock()
    node = next(n for n in parse_shim_python().body
                if isinstance(n, ast.ClassDef) and n.name == 'VNFBridgeClient')
    ns = exec_shim_nodes([node], {
        '_vnf_threading_module': NS(
            Event=clock.event, Condition=clock.condition, Lock=threading.Lock,
            Thread=lambda **kw: NS(start=lambda: None), current_thread=threading.current_thread),
        '_vnf_time_module': NS(time=lambda: clock.wall),
        '_vnf_elapsed_time': lambda: clock.elapsed,
    })
    client = ns['VNFBridgeClient'](NS(enabled=True))
    client.slot_id = 1
    return clock, client


@pytest.mark.parametrize('step', [-3600, 3600])
@pytest.mark.parametrize('kind', ['observation', 'receipt'])
@pytest.mark.parametrize('queued_seconds', [.75, 3.25])
def test_worker_uses_remaining_budget_but_retains_late_receipts(
        delivery, step, kind, queued_seconds):
    clock, client = delivery
    sent = []

    def post(path, data, timeout):
        sent.append((dict(data), timeout))
        return {'ok': True}

    def idle(timeout):
        assert not client._outbox
        client._closed = True

    def start_worker(timeout):
        assert timeout == 2.0
        clock.elapsed += queued_seconds
        clock.wall += step
        client._outbox_worker()

    client._post = post
    clock.on_condition_wait, clock.on_event_wait = idle, start_worker
    row = ({'type': 'command_result', 'nonce': 'one-receipt', 'success': True}
           if kind == 'receipt' else {'type': 'game_state', 'interactions': []})
    result = client._queue_post('/event', row, timeout=2.0, wait=True)
    if kind == 'observation' and queued_seconds > 2:
        assert result is None and sent == []
    else:
        assert result == {'ok': True}
        assert len(sent) == 1
        assert sent[0][1] == pytest.approx(2 - queued_seconds if queued_seconds < 2 else 2)
        assert sent[0][0]['_source_ts'] == 1700000000.0  # Epoch at emission, frozen for delivery.
    assert not client._outbox and not client._critical_event_items


@pytest.mark.parametrize('step', [-3600, 3600])
@pytest.mark.parametrize('kind', ['observation', 'receipt'])
def test_full_queue_backpressure_ends_at_elapsed_deadline(delivery, step, kind):
    clock, client = delivery
    client._outbox_limit = client._critical_event_limit = 1
    client._outbox.append({'delivery_policy': 'observation'})
    if kind == 'receipt':
        client._critical_event_items[('command', 'occupied')] = object()

    def wake(timeout):
        assert 0 < timeout <= 2.0
        clock.elapsed += min(timeout, .25)
        if clock.waits == 1:
            clock.wall += step

    clock.on_condition_wait = wake
    row = ({'type': 'command_result', 'nonce': 'queued-receipt'}
           if kind == 'receipt' else {'type': 'game_state'})
    assert client._queue_post('/event', row, timeout=2.0, wait=True) is None
    assert clock.elapsed == 2.0
    if kind == 'receipt':
        assert client._outbox[-1]['data']['type'] == 'delivery_gap'
        assert client._outbox[-1]['data']['_source_ts'] == clock.wall
    else:
        assert len(client._outbox) == 1


@pytest.mark.parametrize('step', [-3600, 3600])
def test_lost_reply_health_and_recovery_follow_elapsed_age(delivery, step):
    clock, client = delivery
    reports, story = [], []
    client._delivery_retry_delay = 1.0

    def post(path, data, timeout):
        if path == '/transport':
            reports.append((clock.elapsed, dict(data)))
            return {'ok': True}
        story.append(dict(data))
        if len(story) == 1:
            clock.wall += step
        return None if clock.elapsed < 11 else {'ok': True}

    def wake(timeout):
        if timeout is None:
            assert not client._outbox
            client._closed = True
        else:
            clock.elapsed += timeout

    client._post = post
    clock.on_condition_wait = wake
    client._queue_post('/event', {'type': 'narration', 'text': 'Retained story'})
    client._outbox_worker()
    assert len(story) > 2 and all(row == story[0] for row in story)
    assert story[0]['_source_ts'] == 1700000000.0
    assert any(row['state'] == 'retrying' for _, row in reports)
    assert any(row['state'] == 'degraded' for _, row in reports)
    assert reports[-1][1]['state'] == 'healthy'
    for elapsed, row in reports[:-1]:
        assert row['head_age'] == elapsed
        assert row['state'] == ('degraded' if elapsed >= 10 else 'retrying')
    assert not client._story_event_items and client._delivery_head is None


@pytest.mark.parametrize('step', [-3600, 3600])
def test_health_reporting_cadence_ignores_wall_steps(delivery, step):
    clock, client = delivery
    reports = []
    client._outbox_worker_error = 'ordered_worker_error'
    client._post = lambda path, row, timeout: reports.append(dict(row)) or {'ok': True}
    client._try_publish_delivery_health()
    clock.wall += step
    clock.elapsed = .5
    client._try_publish_delivery_health()
    assert len(reports) == 1
    clock.elapsed = 1.0
    client._try_publish_delivery_health()
    assert len(reports) == 2
