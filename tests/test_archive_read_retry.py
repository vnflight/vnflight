"""A transient lazy-read failure must not retire a sealed archive's authority."""
import builtins
import os
import time
from pathlib import Path

import pytest

from vnflight.bridge import GameState, SlotManager
from vnflight.reservations import Busy

from test_input_retirement_http import bridge


def sealed_archive(tmp_path):
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign('archived')
    game = manager.get(slot)
    game.push_event(dict(type='context', context='in_game'))
    game.set_pending_request(dict(type='choice_request', id='menu', choices=['Left', 'Right']))
    assert game.submit_command_with_ack(dict(name='act', args={'index': 1},
        nonce='owned', reset_generation=0))[0]
    assert manager.free(slot)
    return slot, Path(game._transaction_log_path)


@pytest.mark.parametrize('error', [PermissionError, FileNotFoundError, OSError])
def test_temporary_archive_error_recovers_on_same_manager(tmp_path, monkeypatch, error):
    from types import SimpleNamespace
    from vnflight import bridge as bridge_module

    slot, path = sealed_archive(tmp_path)
    original_bytes = path.read_bytes()
    original = GameState._load_transaction_journal
    attempts = []

    def load(game):
        attempts.append(game._transaction_log_path)
        if len(attempts) == 1:
            raise error('temporary archive read failure')
        return original(game)

    monkeypatch.setattr(GameState, '_load_transaction_journal', load)
    restored = SlotManager(storage_dir=str(tmp_path))
    # Keep the whole burst of reads in the first retry interval. Disk
    # scheduling on the worker must not advance the archive retry clock.
    now = time.monotonic()
    clock = SimpleNamespace(**dict(vars(time), monotonic=lambda: now))
    from vnflight import slot_manager
    monkeypatch.setattr(slot_manager, "time", clock)
    with pytest.raises(Busy):
        restored.get_transaction_archive(slot)
    attempt = restored._archive_loads[slot]
    assert attempt['ready'].is_set()
    assert clock.monotonic() < attempt['retry_at'] <= clock.monotonic() + .25
    for _ in range(10):
        with pytest.raises(Busy):
            restored.get_transaction_archive(slot)
    assert len(attempts) == 1
    now = attempt['retry_at']
    archive = restored.get_transaction_archive(slot)
    assert archive.get_action_transaction('owned')['transaction_state'] == 'failed'
    assert len(attempts) == 2
    assert restored._archive_loads[slot]['ready'] is not attempt['ready']
    assert restored.get_transaction_archive(slot) is archive
    assert str(path.resolve()) not in restored._unavailable_archive_paths
    assert path.read_bytes() == original_bytes


@pytest.mark.parametrize("removed_before_startup", [False, True])
def test_absent_indexed_archive_recovers_after_file_is_restored(tmp_path, removed_before_startup):
    slot, path = sealed_archive(tmp_path)
    content = path.read_bytes()
    index = (tmp_path / "transaction_archives.jsonl").read_bytes()
    moved = path.with_suffix(".temporarily-moved")
    if removed_before_startup:
        path.rename(moved)
    restored = SlotManager(storage_dir=str(tmp_path))
    if not removed_before_startup:
        path.rename(moved)
    assert slot in restored.transaction_archives
    assert restored.assign("next") > slot
    with pytest.raises(Busy):
        restored.get_transaction_archive(slot)
    pending = restored._archive_loads[slot]
    assert pending["failed"] and pending["retry_at"] is not None
    assert str(path.resolve()) in restored._unavailable_archive_paths
    moved.rename(path)
    pending["retry_at"] = 0
    archive = restored.get_transaction_archive(slot)
    assert archive.get_action_transaction("owned")["transaction_state"] == "failed"
    assert str(path.resolve()) not in restored._unavailable_archive_paths
    assert path.read_bytes() == content
    assert (tmp_path / "transaction_archives.jsonl").read_bytes() == index


def test_repeated_archive_failures_back_off_without_discarding_index(tmp_path, monkeypatch):
    slot, path = sealed_archive(tmp_path)
    original_bytes = path.read_bytes()
    restored = SlotManager(storage_dir=str(tmp_path))
    restored._MAX_TRANSACTION_ARCHIVES = 0

    def fail(game):
        raise PermissionError('disk temporarily unavailable')

    monkeypatch.setattr(GameState, '_load_transaction_journal', fail)
    for number in range(11):
        before = time.monotonic()
        with pytest.raises(Busy):
            restored.get_transaction_archive(slot)
        after = time.monotonic()
        attempt = restored._archive_loads[slot]
        delay = min(60.0, .25 * 2 ** number)
        assert before + delay <= attempt['retry_at'] <= after + delay
        restored._prune_transaction_archives()
        assert slot in restored.transaction_archives
        assert path.read_bytes() == original_bytes
        attempt['retry_at'] = 0


def test_authenticated_retired_slot_read_recovers_without_bridge_restart(bridge, monkeypatch):
    from credential_helpers import provision
    peer = provision(bridge, 'archive-recovery')
    slot = peer.credential.binding.slot_id
    game = bridge.slots.get(slot)
    game.push_event(dict(type='context', context='in_game'))
    game.set_pending_request(dict(type='choice_request', id='menu', choices=['Left', 'Right']))
    assert game.submit_command_with_ack(dict(name='act', args={'index': 1},
        nonce='owned', reset_generation=0))[0]
    assert bridge.slots.free(slot)
    bridge.slots._load_transaction_archives()
    original = GameState._load_transaction_journal
    calls = []

    def transient(state):
        calls.append(state)
        if len(calls) == 1:
            raise PermissionError('temporary journal lock')
        return original(state)

    monkeypatch.setattr(GameState, '_load_transaction_journal', transient)
    code, unavailable = peer._get('/transaction', params={'action_nonce': 'owned'})
    assert code == 503 and unavailable['error_class'] == 'retry'
    bridge.slots._archive_loads[slot]['retry_at'] = 0
    code, recovered = peer._get('/transaction', params={'action_nonce': 'owned'})
    assert code == 200 and recovered['transaction']['transaction_state'] == 'failed'
    assert len(calls) == 2


@pytest.mark.parametrize('mode', ['r+b', 'rb'])
@pytest.mark.parametrize('error', [PermissionError, OSError])
def test_real_journal_reader_preserves_io_failure_class(tmp_path, monkeypatch, mode, error):
    """Exercise both exception wrappers, not a stub above the journal reader."""
    slot, path = sealed_archive(tmp_path)
    original_bytes = path.read_bytes()
    restored = SlotManager(storage_dir=str(tmp_path))
    original_open = builtins.open
    locked = True
    failures = []

    def locked_open(file, requested='r', *args, **kwargs):
        if locked and Path(file) == path and requested == mode:
            failures.append(requested)
            raise error('temporary journal access failure')
        return original_open(file, requested, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', locked_open)
    with pytest.raises(Busy):
        restored.get_transaction_archive(slot)
    assert failures == [mode]
    locked = False
    restored._archive_loads[slot]['retry_at'] = 0
    archive = restored.get_transaction_archive(slot)
    assert archive.get_action_transaction('owned')['transaction_state'] == 'failed'
    assert path.read_bytes() == original_bytes


@pytest.mark.skipif(os.name != 'nt', reason='Win32 sharing semantics')
def test_native_file_lock_recovers_through_authenticated_archive_route(bridge):
    import ctypes
    from ctypes import wintypes
    from credential_helpers import provision

    peer = provision(bridge, 'archive-native-lock')
    slot = peer.credential.binding.slot_id
    game = bridge.slots.get(slot)
    game.push_event(dict(type='context', context='in_game'))
    game.set_pending_request(dict(type='choice_request', id='menu', choices=['A', 'B']))
    assert game.submit_command_with_ack(dict(name='act', args={'index': 1},
        nonce='owned', reset_generation=0))[0]
    assert bridge.slots.free(slot)
    path = Path(game._transaction_log_path)
    original_bytes = path.read_bytes()
    bridge.slots._load_transaction_archives()
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    assert handle != ctypes.c_void_p(-1).value, ctypes.get_last_error()
    try:
        code, result = peer._get('/transaction', params={'action_nonce': 'owned'})
        assert code == 503 and result['error_class'] == 'retry'
    finally:
        assert kernel.CloseHandle(handle)
    bridge.slots._archive_loads[slot]['retry_at'] = 0
    code, result = peer._get('/transaction', params={'action_nonce': 'owned'})
    assert code == 200 and result['transaction']['transaction_state'] == 'failed'
    assert path.read_bytes() == original_bytes
