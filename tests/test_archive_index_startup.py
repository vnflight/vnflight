"""An unreadable archive index cannot authorize a fresh slot namespace."""
import builtins
import json
import os
from pathlib import Path
import socket

import pytest

from vnflight import slot_manager as module
from vnflight.bridge import BridgeHandler, SlotManager, ThreadedHTTPServer
from test_archive_read_retry import sealed_archive


@pytest.mark.parametrize('error', [PermissionError, OSError])
def test_index_io_error_refuses_startup_then_recovers_without_reusing_slot(tmp_path, monkeypatch, error):
    slot, journal = sealed_archive(tmp_path)
    index = tmp_path / 'transaction_archives.jsonl'
    original_index, original_journal = index.read_bytes(), journal.read_bytes()
    def fail(file, *args, **kwargs):
        if Path(file) == index:
            raise error('temporary index lock')
        return builtins.open(file, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(module, 'open', fail, raising=False)
        with pytest.raises(error, match='temporary index lock'):
            SlotManager(storage_dir=str(tmp_path))
    restored = SlotManager(storage_dir=str(tmp_path))
    assert restored.get_transaction_archive(slot).get_action_transaction('owned') is not None
    assert restored.assign('next') > slot
    assert index.read_bytes() == original_index and journal.read_bytes() == original_journal


def test_absent_index_is_a_fresh_store_but_directory_is_not(tmp_path):
    assert SlotManager(storage_dir=str(tmp_path))._next_slot == 1
    (tmp_path / 'transaction_archives.jsonl').mkdir()
    with pytest.raises(OSError):
        SlotManager(storage_dir=str(tmp_path))


@pytest.mark.parametrize("row", [
    b'{"slot_id":9999,broken}\n',
    b'[]\n',
    b'{"timestamp":1}\n',
    b'{"slot_id":true}\n',
    b'{"slot_id":-1}\n',
    b'{"slot_id":1.5}\n',
    b'{"slot_id":9999,"timestamp":NaN}\n',
    b'\xff\n',
])
def test_corrupt_complete_index_row_never_opens_a_fresh_namespace(tmp_path, row):
    slot, journal = sealed_archive(tmp_path)
    index = tmp_path / "transaction_archives.jsonl"
    valid, saved_journal = index.read_bytes(), journal.read_bytes()
    damaged = valid + row
    index.write_bytes(damaged)
    with pytest.raises(module.TransactionJournalError, match="Invalid archive index row"):
        SlotManager(storage_dir=str(tmp_path))
    assert index.read_bytes() == damaged
    assert journal.read_bytes() == saved_journal
    # Retention uses the same decoder and cannot erase the damaged row.
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    assert not manager._compact_transaction_archive_index()
    assert index.read_bytes() == damaged
    index.write_bytes(valid)  # Operator restores the known-good index.
    restored = SlotManager(storage_dir=str(tmp_path))
    assert restored.assign("next") > slot
    assert restored.get_transaction_archive(slot).get_action_transaction("owned")


def test_incomplete_tail_repair_keeps_the_highest_complete_slot(tmp_path):
    index = tmp_path / "transaction_archives.jsonl"
    row = json.dumps(dict(slot_id=9999, seal_id=None, timestamp=1)).encode() + b"\n"
    index.write_bytes(row + b'{"slot_id":')
    manager = SlotManager(storage_dir=str(tmp_path))
    assert manager.assign("next") == 10000
    assert index.read_bytes() == row


def test_brief_index_open_failure_retries_the_same_namespace(tmp_path, monkeypatch):
    slot, journal = sealed_archive(tmp_path)
    index = tmp_path / 'transaction_archives.jsonl'
    before = index.read_bytes(), journal.read_bytes()
    attempts = []
    def opening(file, *args, **kwargs):
        if Path(file) == index and args == ("r+b",):
            attempts.append(file)
            if len(attempts) <= 2:
                raise PermissionError("indexer briefly holds the index")
        return builtins.open(file, *args, **kwargs)
    monkeypatch.setattr(module, "open", opening, raising=False)
    restored = SlotManager(storage_dir=str(tmp_path))
    assert len(attempts) == 3
    assert restored.assign("next") > slot
    assert restored.get_transaction_archive(slot).get_action_transaction("owned") is not None
    assert (index.read_bytes(), journal.read_bytes()) == before


@pytest.mark.skipif(os.name != 'nt', reason='Win32 sharing semantics')
def test_native_index_lock_refuses_server_factory_and_releases_bound_port(tmp_path):
    import ctypes
    from ctypes import wintypes
    slot, journal = sealed_archive(tmp_path)
    index = tmp_path / 'transaction_archives.jsonl'
    original = index.read_bytes(), journal.read_bytes()
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(index), 0x80000000, 0, None, 3, 0x80, None)
    assert handle != ctypes.c_void_p(-1).value, ctypes.get_last_error()
    bound = []
    def factory(address):
        bound.append(address)
        return SlotManager(storage_dir=str(tmp_path))
    server = None
    try:
        with pytest.raises(OSError):
            server = ThreadedHTTPServer(('127.0.0.1', 0), BridgeHandler,
                                       manager_factory=factory, keep_alive=True)
    finally:
        if server is not None:
            server.server_close()
        assert kernel.CloseHandle(handle)
    assert len(bound) == 1
    with socket.socket() as probe:
        probe.bind(bound[0])  # Failed initialization must release its endpoint.
    restored = SlotManager(storage_dir=str(tmp_path))
    assert restored.get_transaction_archive(slot).get_action_transaction('owned') is not None
    assert restored.assign('next') > slot
    assert (index.read_bytes(), journal.read_bytes()) == original
