"""Queue publication and registration diagnostics preserve their real outcome."""
import threading
import time

import pytest

from test_bridge_http import provisioned_bridge, TestAssignAndReserve as AssignAPI
from test_transport_recovery import shim_client, eventually
from vnflight.format import _delivery_gap_text
from vnflight.reservations import ReservationError
from vnflight.shim_schema import BRIDGE_ERROR_CLASSES


def test_request_is_frozen_before_a_mod_mutates_its_payload(shim_client):
    rows, posted = [{'label': 'Continue', 'index': 1}], []
    shim_client._queue_post = lambda path, data, **kw: posted.append((path, data))
    assert shim_client.push_request('choice_request', req_id='frozen', choices=rows,
                                    extra={'flags': {'a', 'b'}}) == 'frozen'
    rows[0]['label'] = 'Changed after enqueue'
    assert posted[0][0] == '/request'
    assert posted[0][1]['choices'][0]['label'] == 'Continue'
    assert isinstance(posted[0][1]['extra']['flags'], str)


@pytest.mark.parametrize('bad', ['cycle'])  # lone surrogates are repaired
def test_local_request_encoding_failure_cannot_suspend_following_delivery(shim_client, bad):
    if bad == 'cycle':
        bad = []
        bad.append(bad)
    sent = []
    shim_client._post = lambda path, row, timeout=2, **kw: sent.append((path, dict(row))) or {'ok': True}
    assert shim_client.push_request('input_request', req_id='bad', prompt=bad) is None
    assert shim_client.push_request('input_request', req_id='good', prompt='Name?') == 'good'
    eventually(lambda: any(row.get('id') == 'good' for _, row in sent))
    assert not any(path == '/request' and row.get('id') == 'bad' for path, row in sent)
    assert any(path == '/event' and row.get('reason') == 'unserializable_payload' for path, row in sent)
    assert shim_client._transport_suspension is None


def test_queue_wakes_outbox_when_drag_worker_is_waiting_first(shim_client):
    client = shim_client
    client._closed = True
    for cv in (client._outbox_condition, client._screenshot_outbox_condition):
        with cv:
            cv.notify_all()
    client._outbox_worker_thread.join(2)
    client._screenshot_worker_thread.join(2)
    assert not client._outbox_worker_thread.is_alive()
    client._closed = False
    drag_waiting, outbox_waiting, delivered = [threading.Event() for _ in range(3)]
    class Condition(threading.Condition):
        def wait(self, timeout=None):
            (drag_waiting if threading.current_thread().name == 'test-drag' else outbox_waiting).set()
            return super().wait(timeout)
    client._outbox_condition = cv = Condition()
    def drag():
        with cv:
            while not client._closed:
                cv.wait()
    competing = threading.Thread(target=drag, name='test-drag')
    competing.start()
    assert drag_waiting.wait(1)
    client._post = lambda *args, **kw: delivered.set() or {'ok': True}
    client._outbox_worker_thread = threading.Thread(target=client._outbox_worker, name='test-outbox')
    client._outbox_worker_thread.start()
    try:
        assert outbox_waiting.wait(1)
        client._queue_post('/event', {'type': 'command_result', 'nonce': 'wake-both'})
        assert delivered.wait(1), 'The drag waiter consumed the only wakeup'
    finally:
        client._closed = True
        with cv:
            cv.notify_all()
        competing.join(2)


@pytest.mark.parametrize('reason', ['reservation_busy', 'claim_effect_unavailable', 'slot_capacity_exhausted'])
def test_registration_retry_diagnostic_is_not_a_terminal_launch_failure(provisioned_bridge, monkeypatch, reason):
    fx = provisioned_bridge
    client = AssignAPI.pending(fx)
    original = fx.manager.claim_registration
    def fail(*args, **kwargs):
        raise ReservationError(503, reason)
    monkeypatch.setattr(fx.manager, 'claim_registration', fail)
    deadline = time.time() + 20
    code, body, _ = AssignAPI.claim(fx, client,
        registration_retry_mode='finite', registration_retry_until=deadline)
    assert code == 503 and body['error_class'] == BRIDGE_ERROR_CLASSES[reason] == 'retry'
    code, body, _ = AssignAPI.rejection(fx, client)
    record = body['registration_rejection']
    assert code == 200 and record['transient'] is True
    assert record['retry_mode'] == 'finite' and record['retry_until'] == deadline
    monkeypatch.setattr(fx.manager, 'claim_registration', original)
    assert AssignAPI.claim(fx, client)[0] == 200
    assert AssignAPI.rejection(fx, client)[0] == 404


@pytest.mark.parametrize('reason,phrase', [('ordered_worker_error', 'delivery worker'),
    ('queue_full', 'queue was full'), ('delivery_rejected', 'bridge rejected'), ('other', 'delivery failed')])
def test_gap_reason_is_not_misreported_as_capacity(reason, phrase):
    text = _delivery_gap_text({'reason': reason, 'count': 3})
    assert phrase in text and '3 story' in text
    assert ('queue was full' in text) is (reason == 'queue_full')


@pytest.mark.parametrize('visuals,motion,admitted', [
    (False, False, False), (False, True, False), (True, False, False), (True, True, True),
])
def test_motion_requires_master_and_producer_switch(shim_client, visuals, motion, admitted):
    shim_client._cfg.see_visuals = visuals
    shim_client._cfg.visual_motion = motion
    shim_client._post = lambda *a, **kw: {'ok': True}
    before = shim_client._screenshot_source_serial
    shim_client._queue_screenshot('/event', {'visual': {'motion': {'frame': 1}}})
    assert shim_client._screenshot_source_serial == before + int(admitted)
