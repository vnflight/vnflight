"""Storage refusal must keep the reset ahead of later story, using real HTTP."""
import threading

import pytest

from test_bridge_http import provisioned_bridge, _assign_slot
from test_interaction_followup import configure
from test_transport_recovery import shim_client, eventually
from vnflight.shim_schema import retryable_write_refusal


def test_reset_storage_failure_does_not_commit_its_source_sequence(provisioned_bridge, monkeypatch):
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    gs = fx.manager.get(slot)
    path = '/%s' % slot
    assert fx.post(path+'/event', {'type':'narration', 'text':'old story'})[0] == 200
    generation = gs.reset_generation
    body = {'_source_seq':100, 'cause_nonce':None}
    with monkeypatch.context() as patch:
        patch.setattr(gs, '_persist_transaction_meta', lambda **kwargs:False)
        code, reply, _ = fx.post(path+'/reset', body)
    assert code == 503 and reply['error_class'] == 'retry'
    # A generation write may have reached disk. The retained transition retries
    # automatically; callers must not mistake this for a cancelled reset.
    assert reply['outcome'] == 'unconfirmed' and reply['pending'] is True
    assert not retryable_write_refusal(code, reply)
    assert gs._slot_phase == 'open' and gs.reset_generation == generation
    assert gs.transcript[-1]['text'] == 'old story'
    assert fx.post(path+'/reset', body)[0] == 200
    assert gs.reset_generation == generation+1
    assert fx.post(path+'/reset', body)[1]['status'] == 'ignored'
    assert gs.reset_generation == generation+1
    assert not gs.transcript


@pytest.mark.parametrize('lost_response', [False, True])
def test_shim_retries_storage_failure_before_delivering_new_story(provisioned_bridge, shim_client, monkeypatch, lost_response):
    fx, client = provisioned_bridge, shim_client
    slot = _assign_slot(fx)
    fixture_client = fx.clients[slot]
    configure(client, fx, fixture_client.fixture_shim_token, slot)
    client._source_id = fixture_client.fixture_shim_instance
    gs = fx.manager.get(slot)
    gs.push_event({'type':'narration','text':'before reset'})
    generation = gs.reset_generation
    attempted = threading.Event()
    recovered = threading.Event()
    original = gs._persist_transaction_meta
    def persist(**kwargs):
        if not recovered.is_set():
            attempted.set()
            return False
        return original(**kwargs)
    monkeypatch.setattr(gs, '_persist_transaction_meta', persist)
    suppressed=[]
    if lost_response:
        post = client._post
        def lose_first_reply(path, payload, timeout=2):
            result = post(path, payload, timeout)
            if path == '/reset' and not suppressed:
                suppressed.append(dict(payload))
                return None
            return result
        monkeypatch.setattr(client, '_post', lose_first_reply)
    client._queue_post('/reset', {})
    client._queue_post('/event', {'type':'narration','text':'after reset'})
    try:
        assert attempted.wait(3)
        assert gs.reset_generation == generation and gs.transcript[-1]['text'] == 'before reset'
    finally:
        recovered.set()
    eventually(lambda:any(e.get('text') == 'after reset' for e in gs.transcript))
    assert gs.reset_generation == generation+1
    assert [e.get('text') for e in gs.transcript] == ['after reset']
    assert not client._closed
    assert bool(suppressed) is lost_response


@pytest.mark.parametrize('status,body', [
    (409, {'error':'Slot is closed.'}), (500, {}),
    (503, {'error':'unknown', 'retryable':True}),
    (503, {'error':'reset_storage_unavailable', 'retryable':False})])
def test_ambiguous_or_final_failures_are_not_proven_unapplied(status, body):
    assert not retryable_write_refusal(status, body)


def test_lost_successful_reset_reply_does_not_reset_twice(provisioned_bridge, shim_client, monkeypatch):
    fx, client = provisioned_bridge, shim_client
    slot = _assign_slot(fx)
    configure(client, fx, fx.clients[slot].fixture_shim_token, slot)
    client._source_id = fx.clients[slot].fixture_shim_instance
    gs = fx.manager.get(slot)
    generation = gs.reset_generation
    post = client._post
    replies=[]
    def lose_success(path, payload, timeout=2):
        result = post(path, payload, timeout)
        if path == '/reset':
            replies.append(result)
            if len(replies) == 1:
                return None
        return result
    monkeypatch.setattr(client, '_post', lose_success)
    client._queue_post('/reset', {})
    client._queue_post('/event', {'type':'narration','text':'new run'})
    eventually(lambda:any(e.get('text') == 'new run' for e in gs.transcript))
    assert len(replies) == 2 and replies[1]['status'] == 'ignored'
    assert gs.reset_generation == generation+1


def test_contended_reset_reports_not_applied(provisioned_bridge):
    from vnflight.reservations import Busy
    fx = provisioned_bridge
    gs = fx.manager.get(_assign_slot(fx))
    ready, release = threading.Event(), threading.Event()
    def hold():
        with gs._transaction_ack_lock:
            ready.set()
            release.wait(10)
    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert ready.wait(3)
        with pytest.raises(Busy) as error:
            gs.reset()
        assert error.value.not_applied is True
        assert gs.reset_generation == 0 and gs._slot_phase == 'open'
    finally:
        release.set()
        thread.join(5)
    assert gs.reset()
