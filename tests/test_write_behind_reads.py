"""Live HTTP readers remain independent of unrelated durable writes."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from vnflight.reservations import Busy
from test_bridge_http import provisioned_bridge, _assign_slot, _apply_act, _settle_act, ADMIN_TOKEN


def historical(fixture):
    slot = _assign_slot(fixture)
    state = fixture.manager.get(slot)
    _apply_act(state, 'old')
    state.push_event(dict(type='narration', text='History'))
    _settle_act(state, 'old', 1)
    return slot, state


def test_full_writer_queue_does_not_refuse_read_only_polls(provisioned_bridge):
    slot, state = historical(provisioned_bridge)
    state.pending_commands.clear()
    state._durability.capacity = 1
    entered, release = threading.Event(), threading.Event()
    def held(_):
        entered.set()
        assert release.wait(8)
    try:
        with state._durability.batch():
            state._durability.capture(held, None, (), {})
        assert entered.wait(1)
        for suffix in ('command', 'transaction?action_nonce=old', 'transaction?action_nonce=old&ack=0'):
            began = time.monotonic()
            code, body, _ = provisioned_bridge.get(f'/{slot}/{suffix}')
            assert code == 200, body
            assert time.monotonic() - began < .8
        replay = dict(state._act_transactions['old']['command'])
        code, body, _ = provisioned_bridge.post(f'/{slot}/command', replay)
        assert code == 200 and body['deduplicated'], body
        before_cursor = state._act_transactions['old'].get('drain_index', 0)
        code, body, _ = provisioned_bridge.get(f'/{slot}/transaction?action_nonce=old&ack=1')
        assert code == 503, body
        assert state._act_transactions['old'].get('drain_index', 0) == before_cursor
        before = state.event_counter
        assert provisioned_bridge.post(f'/{slot}/event', dict(type='narration', text='Not admitted'))[0] == 503
        assert state.event_counter == before
    finally:
        release.set()
        state._durability.barrier(3)


def test_transaction_read_does_not_take_exclusive_lifetime_gate(provisioned_bridge):
    slot, state = historical(provisioned_bridge)
    with fixture_gate(provisioned_bridge, slot):
        code, body, _ = provisioned_bridge.get(f'/{slot}/transaction?action_nonce=old')
        assert code == 200, body


def fixture_gate(fixture, slot):
    # The request runs on another thread, so this is a real competing owner.
    return fixture.manager.authority.operation_lock(slot)


@pytest.mark.parametrize('replay', [False, True])
def test_slow_spilled_history_read_does_not_hold_memory_commit(provisioned_bridge, monkeypatch, replay):
    slot, state = historical(provisioned_bridge)
    original_args = dict(state._act_transactions['old']['command']['args'])
    state._remember_offloaded_nonce_locked('old')
    del state._act_transactions['old']
    entered, release = threading.Event(), threading.Event()
    scan = state._scan_transaction_journal
    def slow(nonce=None):
        entered.set()
        assert release.wait(8)
        return scan(nonce)
    monkeypatch.setattr(state, '_scan_transaction_journal', slow)
    with ThreadPoolExecutor() as pool:
        if replay:
            future = pool.submit(provisioned_bridge.post, f'/{slot}/command', dict(
                name='act', nonce='old', args=original_args, reset_generation=state.reset_generation))
        else:
            future = pool.submit(provisioned_bridge.get, f'/{slot}/transaction?action_nonce=old')
        try:
            assert entered.wait(2)
            assert state._durability.commit_lock.acquire(timeout=.1)
            state._durability.commit_lock.release()
            code, body, _ = provisioned_bridge.post(f'/{slot}/event', dict(type='narration', text='Live'))
            assert code == 200, body
        finally:
            release.set()
        assert future.result(3)[0] == 200


def test_global_reset_reports_each_slot_after_partial_application(provisioned_bridge, monkeypatch):
    one = _assign_slot(provisioned_bridge)
    two = _assign_slot(provisioned_bridge)
    state1, state2 = (provisioned_bridge.manager.get(slot) for slot in (one, two))
    def busy(*args, **kwargs):
        raise Busy(not_applied=True)
    monkeypatch.setattr(state2, 'reset', busy)
    code, body, _ = provisioned_bridge.post('/reset', {}, token=ADMIN_TOKEN)
    assert code == 503 and body['outcome'] == 'partial', body
    assert body['slots'] == [dict(slot_id=one, outcome='reset', deduplicated=False, reset_generation=1),
                             dict(slot_id=two, outcome='busy')]
    assert state1.reset_generation == 1 and state2.reset_generation == 0
    assert body['error_reason'] == 'reservation_busy'


def test_global_reset_does_not_claim_no_effect_after_a_late_timeout(provisioned_bridge, monkeypatch):
    slot = _assign_slot(provisioned_bridge)
    state = provisioned_bridge.manager.get(slot)
    reset = state.reset
    def late_timeout(**kwargs):
        assert reset(**kwargs)
        raise Busy()
    monkeypatch.setattr(state, 'reset', late_timeout)
    code, body, _ = provisioned_bridge.post('/reset', {}, token=ADMIN_TOKEN)
    assert code == 503 and body['outcome'] == 'unconfirmed', body
    assert body['slots'] == [dict(slot_id=slot, outcome='unconfirmed')]
    assert state.reset_generation == 1


def test_plain_transaction_read_never_exposes_an_unfsynced_event(provisioned_bridge, monkeypatch):
    from vnflight.jsonl_store import JsonlStore
    slot = _assign_slot(provisioned_bridge)
    state = provisioned_bridge.manager.get(slot)
    _apply_act(state, 'live')
    entered, release = threading.Event(), threading.Event()
    original = JsonlStore.sync
    def held(stream):
        if str(stream.name) == str(state._transaction_log_path):
            entered.set()
            assert release.wait(8)
        return original(stream)
    monkeypatch.setattr(JsonlStore, 'sync', staticmethod(held))
    with ThreadPoolExecutor() as pool:
        post = pool.submit(provisioned_bridge.post, f'/{slot}/event', dict(type='narration', text='UNSYNCED'))
        try:
            assert entered.wait(2)
            code, body, _ = provisioned_bridge.get(f'/{slot}/transaction?action_nonce=live')
            assert code == 503, body
            assert 'UNSYNCED' not in str(body)
        finally:
            release.set()
        post.result(3)
    state._durability.barrier(3)
    code, body, _ = provisioned_bridge.get(f'/{slot}/transaction?action_nonce=live')
    assert code == 200, body
    assert [e.get('text') for e in body['transaction']['events']].count('UNSYNCED') == 1


def test_retry_recovery_error_keeps_nonce_and_reason(provisioned_bridge, monkeypatch):
    from vnflight.bridge import TransactionJournalError
    slot, state = historical(provisioned_bridge)
    command = dict(state._act_transactions['old']['command'])
    state._remember_offloaded_nonce_locked('old')
    del state._act_transactions['old']
    def failed(*args):
        raise TransactionJournalError('owned read failure')
    monkeypatch.setattr(state, '_scan_transaction_journal', failed)
    code, body, _ = provisioned_bridge.post(f'/{slot}/command', command)
    assert code == 503 and body['action_nonce'] == 'old', body
    assert body['reason'] == 'storage_error' and body['pending'], body
