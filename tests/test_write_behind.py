"""Durability ordering and public HTTP behavior under a blocked disk."""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.request import Request, build_opener, ProxyHandler

import pytest

from vnflight.durability import DurabilityWriter
from vnflight.reservations import Busy
from vnflight.jsonl_store import JsonlStore
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
from credential_helpers import provision
from test_session_runtime import running_bridge
from test_bridge_disk_stall import shim_post


@pytest.mark.parametrize('operation', ['free', 'reset'])
@pytest.mark.parametrize('lock_name', ['_transaction_snapshot_lock', '_transaction_log_lock', '_log_write_lock'])
def test_busy_close_never_closes_a_live_slot(tmp_path, operation, lock_name):
    from test_journal_free_commit import live_slot
    manager, slot, state = live_slot(tmp_path)
    entered, release = threading.Event(), threading.Event()
    def hold():
        with getattr(state, lock_name):
            entered.set()
            assert release.wait(5)
    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert entered.wait(1)
        with pytest.raises(Busy):
            manager.free_with_status(slot) if operation == 'free' else state.reset()
        assert state._slot_phase == 'open'
        assert state.reset_generation == 0
        assert manager.get(slot) is state
        assert state._act_transactions['live']['transaction_state'] == 'accepted'
    finally:
        release.set()
        holder.join(2)
    assert state.consume_command()['nonce'] == 'live'
    assert manager.free(slot) if operation == 'free' else state.reset()


def test_optional_failure_does_not_block_required_writes():
    writer = DurabilityWriter()
    calls = []
    def optional(_):
        raise OSError('optional log failed')
    try:
        with writer.batch() as ticket:
            writer.capture(optional, None, (), {}, required=False)
            writer.capture(lambda _: calls.append('durable'), None, (), {})
        ticket.wait(2)
        assert calls == ['durable']
        assert writer.status()['optional_failures'] == 1
    finally:
        writer.close()


def test_committed_free_stays_successful_when_log_cleanup_is_busy(tmp_path, monkeypatch):
    from test_journal_free_commit import live_slot
    manager, slot, state = live_slot(tmp_path)
    def busy():
        raise Busy()
    monkeypatch.setattr(state, '_close_log', busy)
    assert manager.free_with_status(slot) == (True, None)
    assert manager.get(slot) is None
    assert manager.get_transaction_archive(slot).get_action_transaction('live')['transaction_state'] == 'failed'


def test_failed_thread_start_retains_and_retries_ticket(monkeypatch):
    writer = DurabilityWriter()
    calls = []
    def fail(_):
        raise RuntimeError('thread temporarily unavailable')
    try:
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, 'start', fail)
            with writer.batch() as ticket:
                writer.capture(lambda _: calls.append('durable'), None, (), {})
            assert not ticket.done.is_set()
            assert writer.status()['failed_at'] is not None
        writer.barrier(2)
        assert calls == ['durable']
    finally:
        writer.close()


@pytest.mark.parametrize('name', ['act', 'advance'])
def test_dispatch_timeout_releases_only_undelivered_lease(running_bridge, monkeypatch, name):
    client = provision(running_bridge, 'dispatch-delay')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    if name == 'advance':
        # Retiring an older choice queues a snapshot in the same poll that
        # leases this ordinary command. Its timeout must release either kind.
        state.submit_command_with_ack(dict(name='act', args={'index': 1}, nonce='stale', reset_generation=0))
        state.reset_generation += 1
    state.submit_command_with_ack(dict(name=name, args={'index': 1} if name == 'act' else {},
                                      nonce='one', reset_generation=state.reset_generation))
    entered, release = threading.Event(), threading.Event()
    sync = JsonlStore.sync
    def held(stream):
        if str(stream.name) == state._transaction_log_path:
            entered.set()
            assert release.wait(8)
        return sync(stream)
    monkeypatch.setattr(JsonlStore, 'sync', held)
    # Use the public shim header, as client._request owns agent headers only.
    from urllib.error import HTTPError
    def poll():
        req = Request(client._url('/command'), headers={'X-VNFlight-Shim-Token': client.fixture_shim_token,
            'X-VNFlight-Shim-Protocol': str(SHIM_PROTOCOL_VERSION)})
        try:
            response = build_opener(ProxyHandler({})).open(req, timeout=3)
        except HTTPError as exc:
            response = exc
        with response:
            return response.code, json.load(response)
    began = time.monotonic()
    try:
        assert poll()[0] == 503
        assert entered.is_set()
        records = state._act_transactions if name == 'act' else state._recent_command_nonces
        assert records['one']['dispatched'] is False  # The buffered response never reached the shim.
        if name == 'act':
            assert 'reserved_at' not in state._act_transactions['one']
            assert state.consume_command() is None  # Dispatch still not durable.
        else:
            assert 'reserved_at' not in state._recent_command_nonces['one']
    finally:
        release.set()
    state._durability.barrier(2)
    code, body = poll()
    assert code == 200 and body['command']['nonce'] == 'one'
    assert time.monotonic() - began < 4  # No five-second lease penalty.
    records = state._act_transactions if name == 'act' else state._recent_command_nonces
    lease = records['one']['reserved_at']
    state.release_undelivered_dispatch('one', 0)
    assert records['one']['reserved_at'] == lease
    assert poll()[1]['command'] is None


def test_selected_command_waits_for_its_own_ticket_after_stale_head_removed(tmp_path):
    from vnflight.bridge import GameState
    from vnflight.durability import DurabilityTicket
    state = GameState()
    assert state.submit_command_with_ack(dict(name='act', args={'index': 1}, nonce='one', reset_generation=0))[0]
    state.pending_commands.insert(0, dict(name='act', nonce='retired'))
    ticket = DurabilityTicket()
    state._acceptance_tickets['one'] = ticket
    assert state.consume_command() is None
    ticket.done.set()
    assert state.consume_command()['nonce'] == 'one'


def test_non_act_pending_nonce_keeps_its_lease_until_a_receipt():
    from vnflight.bridge import GameState
    state = GameState()
    state._MAX_COMMAND_NONCES = 1
    for nonce in ('first', 'second'):
        assert state.submit_command(dict(name='advance', args={}, nonce=nonce))[0]
    assert 'first' in state._recent_command_nonces
    assert state.consume_command()['nonce'] == 'first'
    first_lease = state._recent_command_nonces['first']['reserved_at']
    assert state.consume_command() is None
    state.release_undelivered_dispatch('first', first_lease)
    assert state.consume_command()['nonce'] == 'first'
    second_lease = state._recent_command_nonces['first']['reserved_at']
    state.release_undelivered_dispatch('first', first_lease)
    assert state._recent_command_nonces['first']['reserved_at'] == second_lease
    state.push_event(dict(type='command_result', command='advance', nonce='first', success=True))
    assert state.consume_command()['nonce'] == 'second'


def test_full_event_backlog_cannot_acknowledge_a_line_it_did_not_retain(tmp_path, monkeypatch):
    from vnflight.bridge import GameState
    from contextlib import contextmanager
    state = GameState()
    state._transaction_log_path = str(tmp_path / 'journal.jsonl')
    state._MAX_TRANSACTION_EVENT_BACKLOG = 1
    original = JsonlStore.append
    offline = threading.Event()
    offline.set()
    @contextmanager
    def unavailable(store, **kwargs):
        if offline.is_set():
            raise OSError('owned outage')
        with original(store, **kwargs) as stream:
            yield stream
    monkeypatch.setattr(JsonlStore, 'append', unavailable)
    assert state._persist_transaction_event('one', {'type': 'narration', 'text': 'first', '_seq': 1}) is False
    try:
        with state._durability.batch() as ticket:
            state._persist_transaction_event('one', {'type': 'narration', 'text': 'second', '_seq': 2})
        with pytest.raises(Busy):
            ticket.wait(.1)
    finally:
        offline.clear()
    state._durability.barrier(3)
    with open(state._transaction_log_path, encoding='utf-8') as stream:
        rows = [json.loads(line) for line in stream]
    assert [row['event']['text'] for row in rows] == ['first', 'second']
    state._durability.close()


def test_writer_freezes_orders_retries_and_bounds_before_admission():
    writer = DurabilityWriter(capacity=2)
    entered, release = threading.Event(), threading.Event()
    calls = []
    def append(_, value):
        if value == ['first']:
            entered.set()
            if not release.is_set():
                return False
        calls.append(value)
    try:
        value = ['first']
        with writer.batch() as first:
            writer.capture(append, None, (value,), {})
        assert entered.wait(1)
        value[0] = 'mutated'
        with writer.batch() as second:
            writer.capture(append, None, (['second'],), {})
        with pytest.raises(Busy) as exc:
            with writer.batch():
                pytest.fail('capacity must be reserved before any mutation')
        assert exc.value.not_applied
        with pytest.raises(Busy):
            first.wait(.01)
        for timeout in (None, -1, float('inf')):
            with pytest.raises(ValueError):
                first.wait(timeout)
        release.set()
        second.wait(2)
        assert calls == [['first'], ['second']]
        assert writer.status()['pending'] == 0
    finally:
        release.set()
        writer.close()


def test_act_stall_withholds_execution_releases_locks_and_replays_once(running_bridge, monkeypatch):
    client = provision(running_bridge, 'write-behind')
    other = provision(running_bridge, 'unrelated')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    entered, release = threading.Event(), threading.Event()
    sync = JsonlStore.sync
    threads = []
    def held(stream):
        if str(stream.name) == state._transaction_log_path:
            threads.append(threading.current_thread().name)
            entered.set()
            assert release.wait(12)
        return sync(stream)
    monkeypatch.setattr(JsonlStore, 'sync', held)
    payload = dict(name='act', args={'index': 1}, nonce='one-action', reset_generation=0)
    def act():
        return client._request('POST', client._url('/command'), payload, timeout=3)
    pool = ThreadPoolExecutor(max_workers=8)
    try:
        first = pool.submit(act)
        assert entered.wait(2)
        # All these locks used to cover fsync. None does now.
        for lock in (state._lock, state._act_submit_lock, state._event_ingest_lock,
                     state._durability.commit_lock):
            assert lock.acquire(timeout=.1)
            lock.release()
        gate = running_bridge.slots.authority.operation_lock(client.credential.binding.slot_id)
        assert gate.acquire(timeout=.1)
        gate.release()
        code, body = first.result(3)
        assert code == 503 and body['outcome'] == 'unconfirmed'
        assert state.consume_command() is None
        retries = [pool.submit(act) for _ in range(8)]
        assert all(f.result(4)[0] == 503 for f in retries)
        assert client._get('/status', timeout=.5)[0] == 200
        assert other._get('/status', timeout=.5)[0] == 200
        assert state._next_action_id == 2
        assert state.transport_status()['state'] == 'healthy'  # no false short outage
    finally:
        release.set()
        pool.shutdown(wait=True)
    state._durability.barrier(5)
    code, body = act()
    assert code == 200, body
    def poll():
        req = Request(client._url('/command'), headers={'X-VNFlight-Shim-Token': client.fixture_shim_token,
                      'X-VNFlight-Shim-Protocol': str(SHIM_PROTOCOL_VERSION)})
        with build_opener(ProxyHandler({})).open(req, timeout=3) as response:
            return json.load(response)['command']
    assert poll()['nonce'] == 'one-action'
    assert poll() is None
    assert set(threads) == {'slot-durability'}


def test_source_retry_owes_original_ticket_and_reset_cannot_overtake(running_bridge, monkeypatch):
    client = provision(running_bridge, 'source-order')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state.submit_command_with_ack(dict(name='act', args={'index': 1}, nonce='story', reset_generation=0))
    state.consume_command()
    entered, release = threading.Event(), threading.Event()
    sync = JsonlStore.sync
    def held(stream):
        if str(stream.name) == state._transaction_log_path:
            entered.set()
            assert release.wait(10)
        return sync(stream)
    monkeypatch.setattr(JsonlStore, 'sync', held)
    event = dict(type='dialogue', who='Fixture', what='one line',
                 _shim_instance=client.fixture_shim_instance, _source_lane='story', _source_seq=1)
    reset = dict(origin='client', request_id='owned-reset', issued_against=state.reset_scope())
    try:
        assert shim_post(client, '/event', event)[0] == 503
        assert entered.is_set()
        assert shim_post(client, '/event', event)[0] == 503
        code, body = client._request('POST', client._url('/reset'),
                                    reset, timeout=3)
        assert code == 503, body
        assert state.reset_generation == 0
        assert state._slot_phase == 'open'
    finally:
        release.set()
    state._durability.barrier(5)
    assert shim_post(client, '/event', event)[0] == 200
    assert [e.get('what') for e in state.transcript].count('one line') == 1
    journal = [json.loads(line) for line in open(state._transaction_log_path, encoding='utf-8')]
    assert sum(row.get('event', {}).get('what') == 'one line' for row in journal) == 1
    assert client._request('POST', client._url('/reset'),
                           reset, timeout=3)[0] == 200
    assert state.reset_generation == 1


def test_failed_event_write_recovers_without_duplicating_its_backlog(running_bridge, monkeypatch):
    from contextlib import contextmanager
    client = provision(running_bridge, 'retry-event')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state.submit_command_with_ack(dict(name='act', args={'index': 1}, nonce='story', reset_generation=0))
    state.consume_command()
    append = JsonlStore.append
    offline = threading.Event()
    offline.set()
    @contextmanager
    def unavailable(store, **kwargs):
        if store.path == state._transaction_log_path and offline.is_set():
            raise OSError('owned storage outage')
        with append(store, **kwargs) as stream:
            yield stream
    monkeypatch.setattr(JsonlStore, 'append', unavailable)
    event = dict(type='dialogue', who='Fixture', what='retained once',
                 _shim_instance=client.fixture_shim_instance, _source_lane='story', _source_seq=1)
    try:
        assert shim_post(client, '/event', event)[0] == 503
        assert state.transport_status()['state'] == 'retrying'
    finally:
        offline.clear()
    state._durability.barrier(5)
    assert shim_post(client, '/event', event)[0] == 200
    assert state.transport_status()['state'] == 'healthy'
    with open(state._transaction_log_path, encoding='utf-8') as stream:
        rows = [json.loads(line) for line in stream]
    assert sum(row.get('event', {}).get('what') == 'retained once' for row in rows) == 1


def test_compaction_never_publishes_a_later_queued_revision(tmp_path):
    from vnflight.bridge import GameState
    state = GameState()
    state._transaction_log_path = str(tmp_path / 'journal.jsonl')
    state._MAX_TRANSACTION_JOURNAL_BYTES = 1
    old = dict(action_nonce='one', action_id=1, revision=1, transaction_state='settled')
    assert state._persist_transaction(old)
    first, middle, finish = threading.Event(), threading.Event(), threading.Event()
    def begin(_):
        assert first.wait(5)
    def pause(_):
        middle.set()
        assert finish.wait(5)
    try:
        with state._durability.batch():
            state._durability.capture(begin, None, (), {})
            state._maybe_rewrite_transaction_journal()
            state._durability.capture(pause, None, (), {})
        with state._durability.batch():
            state._act_transactions['one'] = dict(old, revision=2, error='future revision')
            state._persist_transaction_snapshot(state._act_transactions['one'])
        first.set()
        assert middle.wait(3)
        with open(state._transaction_log_path, encoding='utf-8') as stream:
            rows = [json.loads(line) for line in stream]
        assert [row['record']['revision'] for row in rows if 'record' in row] == [1]
    finally:
        first.set()
        finish.set()
        state._durability.barrier(5)
        state._durability.close()
