"""Bulk slot writes are independent; publishing the archive index is atomic."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import threading

import pytest

from vnflight.bridge import SlotManager
from vnflight.jsonl_store import JsonlStore
from vnflight.reservations import Busy


def pending_slot(manager, name):
    slot = manager.assign(name)
    game = manager.get(slot)
    game.submit_command_with_ack(dict(name='act', args={'index': 1},
                                     nonce=name, reset_generation=0))
    return slot, game


@pytest.mark.parametrize('failed_write', [False, True])
def test_slow_slot_journal_does_not_block_another_free(tmp_path, monkeypatch, failed_write):
    manager = SlotManager(storage_dir=str(tmp_path))
    slow, slow_game = pending_slot(manager, 'slow')
    fast, fast_game = pending_slot(manager, 'fast')
    reading, reading_game = pending_slot(manager, 'reading')
    entered, release = threading.Event(), threading.Event()
    copy = shutil.copyfileobj

    def stalled(source, target, *args):
        if source.name == slow_game._transaction_log_path:
            entered.set()
            assert release.wait(10), 'test did not release owned journal'
            if failed_write:
                raise OSError('owned slow storage failure')
        return copy(source, target, *args)

    monkeypatch.setattr(shutil, 'copyfileobj', stalled)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(manager.free_with_status, slow)
        try:
            assert entered.wait(5)
            assert manager.free_with_status(fast) == (True, None)
            assert not first.done()
            assert manager.get(reading) is reading_game
            assert reading_game.get_action_transaction('reading')['transaction_state'] == 'accepted'
            assert manager.get(slow) is slow_game
            assert manager.get_transaction_archive(fast) is fast_game
        finally:
            release.set()
        assert first.result(5) == ((False, 'persistence_failed') if failed_write else (True, None))
    if failed_write:
        assert slow_game.lifecycle == 'open'
        assert slow_game.get_action_transaction('slow')['transaction_state'] == 'accepted'
        monkeypatch.setattr(shutil, 'copyfileobj', copy)
        assert manager.free(slow)
    restored = SlotManager(storage_dir=str(tmp_path))
    for slot, nonce in ((slow, 'slow'), (fast, 'fast')):
        assert restored.get_transaction_archive(slot).get_action_transaction(nonce)['transaction_state'] == 'failed'


@pytest.mark.parametrize('reuse_stage', [False, True])
@pytest.mark.parametrize('maintenance', ['compact', 'prune'])
def test_index_stays_pinned_until_sealed_slot_is_in_archive_map(tmp_path, monkeypatch, reuse_stage, maintenance):
    manager = SlotManager(storage_dir=str(tmp_path))
    for name in ('older', 'old'):
        previous, _ = pending_slot(manager, name)
        assert manager.free(previous)
    retained_before = set(manager.transaction_archives)
    slot, game = pending_slot(manager, 'pending')
    if reuse_stage:
        def fail_publish(*args):
            raise PermissionError('owned replace refusal')
        with monkeypatch.context() as patch:
            patch.setattr(JsonlStore, 'publish', fail_publish)
            assert manager.free_with_status(slot) == (False, 'persistence_failed')
        assert game._terminal_stage['archive_prepared']
        assert manager._compact_transaction_archive_index()
    manager._MAX_TRANSACTION_ARCHIVES = 1

    entered, release = threading.Event(), threading.Event()
    original = game._supersede_inputs_locked
    def pause_before_unmap(*args):
        # The journal is already sealed, but compaction still sees no archive.
        assert game._transaction_seal_id and slot not in manager.transaction_archives
        entered.set()
        assert release.wait(10), 'test did not release owned map transition'
        return original(*args)
    monkeypatch.setattr(game, '_supersede_inputs_locked', pause_before_unmap)
    with ThreadPoolExecutor(max_workers=1) as pool:
        freeing = pool.submit(manager.free_with_status, slot)
        try:
            assert entered.wait(5)
            operation = (manager._compact_transaction_archive_index if maintenance == 'compact'
                         else manager._prune_transaction_archives)
            with pytest.raises(Busy):
                operation()
            assert set(manager.transaction_archives) == retained_before
        finally:
            release.set()
        assert freeing.result(5) == (True, None)
    assert manager._compact_transaction_archive_index()
    rows = [json.loads(line) for line in Path(manager._transaction_archive_path).read_text(encoding='utf-8').splitlines()]
    assert any(row['seal_id'] == game._transaction_seal_id for row in rows)
    restored = SlotManager(storage_dir=str(tmp_path))
    assert restored.get_transaction_archive(slot).get_action_transaction('pending')['transaction_state'] == 'failed'
