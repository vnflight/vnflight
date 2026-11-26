"""A recovered reset fence cannot leave older commands pending forever."""
import json
from pathlib import Path

import pytest

from vnflight.bridge import GameState, SlotManager, TransactionJournalError
from vnflight.jsonl_store import JsonlStore


def recovered(path):
    game = GameState()
    game._transaction_log_path = str(path)
    game._load_transaction_journal()
    return game


@pytest.mark.parametrize('operation', ['reset', 'load', 'batched_load'])
def test_failed_generation_write_fences_work_then_recovers_automatically(tmp_path, monkeypatch, operation):
    from vnflight.reservations import Busy
    manager = SlotManager(storage_dir=str(tmp_path))
    game = manager.get(manager.assign('owned_fixture'))
    assert game.submit_command_with_ack(dict(name='act', args={'index': 1},
        nonce='live', reset_generation=0))[0]
    path = Path(game._transaction_log_path)
    sync = JsonlStore.sync
    failed = []
    outage = True
    event = dict(type='game_resumed', reason='load', restore_id='restore-1')

    def fail_after_write(stream):
        stream.flush()
        last = json.loads(path.read_text(encoding='utf-8').splitlines()[-1])
        if outage and last.get('journal_type') == 'act_transaction_meta':
            failed.append(last)
            raise OSError('owned fsync failure after a complete generation write')
        sync(stream)

    monkeypatch.setattr(JsonlStore, 'sync', fail_after_write)
    try:
        if operation == 'reset':
            assert not game.reset()
        elif operation == 'load':
            with pytest.raises(TransactionJournalError):
                game.push_event(event)
        else:
            with game._durability.batch():
                game.push_event(event)
            with pytest.raises(Busy):
                game._durability.barrier(.1)
        assert failed
        with pytest.raises(Busy):
            game.submit_command_with_ack(dict(name='act', args={'index': 1},
                nonce='too-early', reset_generation=game.reset_generation))
        with pytest.raises(Busy):
            game.submit_command(dict(name='advance'))
        assert game.consume_command() is None
        assert not game._maybe_rewrite_transaction_journal()
        assert game.transport_status()['reason'] == 'generation_commit_pending'
        # A successful unrelated write cannot remove the specific fence.
        game._persist_transaction_snapshot(dict(game._act_transactions['live']))
        assert game._generation_fence is not None
        original_record = game._generation_fence.record.copy()
        outage = False
        game.retry_journal()
        game._durability.barrier(5)
        assert game._generation_fence is None
        assert game.reset_generation == recovered(path).reset_generation == 1
        rows = [json.loads(row) for row in path.read_text(encoding='utf-8').splitlines()]
        metas = [row for row in rows if row.get('journal_type') == 'act_transaction_meta'
                 and row.get('reset_generation') == 1]
        # The deliberate unrelated snapshot changed the tail. Repeating the
        # frozen record once is safe; no existing journal bytes may be removed.
        assert len(metas) == 2 and metas[0] == metas[1]
        assert metas[0]['timestamp'] == original_record['timestamp']
        if operation != 'reset':
            from test_load_readiness_bridge import ready
            game.push_event(ready(nonce=None, pending=False))
            count = game.event_counter
            game.push_event(event)
            assert game.event_counter == count  # Retry cannot replay the load boundary.
        assert game.submit_command_with_ack(dict(name='act', args={'index': 1},
            nonce='next', reset_generation=1))[0]
        game._durability.barrier(5)
        assert recovered(path).get_action_transaction('next')['transaction_state'] == 'accepted'
        monkeypatch.setattr(game, '_MAX_TRANSACTION_JOURNAL_BYTES', 1)
        assert game._maybe_rewrite_transaction_journal()
        assert recovered(path).get_action_transaction('next')['transaction_state'] == 'accepted'
    finally:
        outage = False
        game._durability.close(5)


@pytest.mark.parametrize('dispatched', [False, True])
def test_superseded_recovery_distinguishes_never_dispatched(tmp_path, dispatched):
    rows = [dict(journal_type='act_transaction', record=dict(action_nonce='a',
        transaction_state='accepted', reset_generation=0, dispatched=dispatched)),
        dict(journal_type='act_transaction_meta', reset_generation=1)]
    path = tmp_path / 'journal.jsonl'
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    result = recovered(path).get_action_transaction('a')
    assert result['transaction_state'] == 'failed' and not result['pending']
    assert result['outcome_unconfirmed'] is dispatched


@pytest.mark.parametrize('state', ['accepted', 'applied', 'settled', 'failed', 'rejected'])
@pytest.mark.parametrize('generation', [0, 1])
def test_recovery_and_filtered_read_apply_same_generation_fence(tmp_path, state, generation):
    record = dict(action_nonce='a', action_id=1, reset_generation=generation,
                  transaction_state=state, revision=9, dispatched=True,
                  execution_pending=True, operation='drag', drain_index=1)
    event = dict(type='command_result', _seq=1, success=True, nonce='a')
    rows = [dict(journal_type='act_transaction_meta', reset_generation=1),
            dict(journal_type='act_transaction', record=record),
            dict(journal_type='act_transaction_event', action_nonce='a', event=event)]
    path = tmp_path / 'journal.jsonl'
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    before = path.read_bytes()
    game = recovered(path)
    scan, events = game._scan_transaction_journal('a')
    expected = 'failed' if generation == 0 and state in ('accepted', 'applied') else state
    assert game._act_transactions['a']['transaction_state'] == expected
    assert scan['a']['transaction_state'] == expected
    assert events['a'] == game._act_transactions['a']['events'] == [event]
    assert scan['a']['drain_index'] == 1 and scan['a']['revision'] == 9
    assert path.read_bytes() == before  # Recovery is a projection, never a write.


@pytest.mark.parametrize('snapshot', [None, [], {}, {'action_nonce': []},
    {'action_nonce': 'a', 'revision': 'bad'}])
def test_malformed_embedded_snapshot_refuses_both_readers(tmp_path, snapshot):
    path = tmp_path / 'journal.jsonl'
    path.write_text(json.dumps(dict(journal_type='act_transaction_meta',
        reset_generation=1, terminal_snapshots=[snapshot])) + '\n', encoding='utf-8')
    with pytest.raises(TransactionJournalError):
        recovered(path)
    game = GameState()
    game._transaction_log_path = str(path)
    with pytest.raises(TransactionJournalError):
        game._scan_transaction_journal('a')
