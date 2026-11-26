"""Pending I/O is healthy; only unresolved write failures pause admissions."""
import threading
import json
import pytest

from vnflight.bridge import GameState
from vnflight.jsonl_store import JsonlStore


@pytest.mark.parametrize('fail_after_append', [False, True])
def test_failed_free_cannot_retry_a_terminalized_copy_of_a_live_action(tmp_path, monkeypatch, fail_after_append):
    import contextlib
    game = GameState()
    path = tmp_path / 'journal.jsonl'
    game._transaction_log_path = str(path)
    original = dict(action_nonce='live', action_id=1, revision=1,
                    transaction_state='accepted', dispatched=True)
    game._act_transactions['live'] = dict(original)
    game._active_action_nonce = 'live'
    assert game._persist_transaction_snapshot(original)
    append, sync = JsonlStore.append, JsonlStore.sync
    @contextlib.contextmanager
    def unavailable(self, **kwargs):
        raise OSError('owned outage')
        yield
    def failed_sync(stream):
        stream.flush()
        raise OSError('owned sync failure after complete append')
    monkeypatch.setattr(JsonlStore, 'sync' if fail_after_append else 'append',
                        failed_sync if fail_after_append else unavailable)
    assert not game._seal_and_flush_transactions(terminalize=True)
    assert game._slot_phase == 'open'
    assert game._act_transactions['live']['transaction_state'] == 'accepted'
    # Restart before storage recovers: compensation has not had a chance to
    # run, so the attempted free must never have published a terminal record.
    restarted = GameState()
    restarted._transaction_log_path = str(path)
    restarted._load_transaction_journal()
    assert restarted._act_transactions['live']['transaction_state'] == 'accepted'
    monkeypatch.setattr(JsonlStore, 'append', append)
    monkeypatch.setattr(JsonlStore, 'sync', sync)
    game.retry_journal()
    rows = [json.loads(line).get('record', {}) for line in path.read_text().splitlines()]
    latest = max((r for r in rows if r.get('action_nonce') == 'live'), key=lambda r: r['revision'])
    assert latest['transaction_state'] == 'accepted'
    assert 'error' not in latest
    assert game.transport_status()['state'] == 'healthy'


@pytest.mark.parametrize('reset_while_down', [False, True])
def test_reset_retains_unwritten_evicted_tombstone_and_recovers(tmp_path, monkeypatch, reset_while_down):
    game = GameState()
    path = tmp_path / 'journal.jsonl'
    game._transaction_log_path = str(path)
    sync = JsonlStore.sync
    def broken(stream): raise OSError('owned outage')
    monkeypatch.setattr(JsonlStore, 'sync', broken)
    # An offloaded transaction can have pending durable work after leaving the
    # hot registry. Reset must preserve it even when it cannot be written yet.
    snapshot = dict(action_nonce='evicted', revision=3, transaction_state='settled', compacted=True)
    assert not game._persist_transaction_snapshot(snapshot)
    if reset_while_down:
        assert not game.reset()
        assert 'evicted' in game._transaction_snapshot_backlog
    monkeypatch.setattr(JsonlStore, 'sync', sync)
    assert game.reset()
    game.retry_journal()
    assert game.transport_status()['state'] == 'healthy'
    assert not game._transaction_snapshot_backlog
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert any(row.get('record') == snapshot for row in records)


def test_eviction_keeps_a_record_with_a_pending_snapshot(tmp_path, monkeypatch):
    game = GameState()
    game._transaction_log_path = str(tmp_path / 'journal.jsonl')
    game._MAX_ACT_TRANSACTIONS = 1
    for i, nonce in enumerate(('old', 'new')):
        game._act_transactions[nonce] = dict(action_nonce=nonce, action_id=i,
            revision=1, transaction_state='settled', compacted=True)
    game._last_settled_action_nonce = 'new'
    def broken(stream): raise OSError('owned outage')
    monkeypatch.setattr(JsonlStore, 'sync', broken)
    assert not game._persist_transaction_snapshot(game._act_transactions['old'])
    with game._lock:
        game._evict_transactions_locked()
    assert 'old' in game._act_transactions


def test_successful_snapshot_in_flight_does_not_report_an_outage(tmp_path, monkeypatch):
    game = GameState()
    game._transaction_log_path = str(tmp_path / 'journal.jsonl')
    entered, release = threading.Event(), threading.Event()
    sync = JsonlStore.sync
    results = []

    def held_sync(stream):
        entered.set()
        assert release.wait(5)
        return sync(stream)

    monkeypatch.setattr(JsonlStore, 'sync', held_sync)
    writer = threading.Thread(target=lambda: results.append(game._persist_transaction_snapshot(
        dict(action_nonce='owned', revision=1, transaction_state='accepted'))))
    writer.start()
    try:
        assert entered.wait(5)
        status = game.transport_status()
        assert status['journal']['snapshot_backlog'] == 1
        assert status['state'] == 'healthy'
    finally:
        release.set()
        writer.join(5)
    assert not writer.is_alive() and results == [True]
    assert game.transport_status()['state'] == 'healthy'


def test_unrelated_success_preserves_oldest_failed_snapshot(tmp_path, monkeypatch):
    import vnflight.bridge as bridge
    game = GameState()
    game._transaction_log_path = str(tmp_path / 'journal.jsonl')
    clock = [100.0]
    monkeypatch.setattr(bridge.time, 'time', lambda: clock[0])
    monkeypatch.setattr(bridge.time, 'monotonic', lambda: clock[0])
    sync = JsonlStore.sync

    def broken(stream):
        raise OSError('owned write failure')

    monkeypatch.setattr(JsonlStore, 'sync', broken)
    assert not game._persist_transaction_snapshot(dict(action_nonce='owned', revision=1))
    assert game.transport_status()['journal']['failure_since'] == 100.0
    clock[0] = 112.0
    monkeypatch.setattr(JsonlStore, 'sync', sync)
    assert game._persist_transaction_meta()
    status = game.transport_status()
    assert status['state'] == 'degraded'
    assert status['journal']['failure_since'] == 100.0
    assert game._flush_transaction_snapshots()
    assert game.transport_status()['state'] == 'healthy'
