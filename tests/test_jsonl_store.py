import json

import pytest

from vnflight.jsonl_store import JsonlStore


@pytest.mark.parametrize("tail,expected", [
    (b'{"broken":', []), (b'{"complete":2}', [{"complete": 2}]),
    (b'\xe2\x82', []), (b'', []),
])
def test_append_repairs_only_the_unterminated_tail(tmp_path, tail, expected):
    path = tmp_path / "index.jsonl"
    path.write_bytes(b'{"first":1}\n' + tail)
    store = JsonlStore(path)
    with store.append() as stream:
        stream.write('{"last":3}\n')
        store.sync(stream)
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == [
        {"first": 1}, *expected, {"last": 3}]


def test_complete_corruption_is_not_silently_removed(tmp_path):
    path = tmp_path / "journal.jsonl"
    path.write_bytes(b'bad complete record\n{"torn":')
    JsonlStore(path).repair_tail()
    assert path.read_bytes() == b'bad complete record\n'


def test_sync_failure_is_reported(tmp_path, monkeypatch):
    import os
    path = tmp_path / "journal.jsonl"
    def fail(_fd):
        raise OSError("disk sync failed")
    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="sync failed"):
        with JsonlStore(path).append() as stream:
            stream.write('{}\n')
            JsonlStore.sync(stream)


def test_bridge_batch_repairs_once_with_two_opens_and_still_syncs(tmp_path, monkeypatch):
    import builtins
    import os
    from vnflight.bridge import GameState
    path = tmp_path / 'journal.jsonl'
    state = GameState()
    state._transaction_log_path = str(path)
    with state._transaction_log_lock:
        state._append_journal_batch_locked('{"seed":0}\n')
    opens, syncs = [], []
    original_open, original_sync = builtins.open, os.fsync
    def tracked_open(file, mode='r', *args, **kwargs):
        if str(file) == str(path):
            opens.append(mode)
        return original_open(file, mode, *args, **kwargs)
    def tracked_sync(fd):
        syncs.append(fd)
        original_sync(fd)
    monkeypatch.setattr(builtins, 'open', tracked_open)
    monkeypatch.setattr(os, 'fsync', tracked_sync)
    for n in range(5):
        with state._transaction_log_lock:
            state._append_journal_batch_locked(json.dumps({'event': n}) + '\n')
    assert opens == ['r+b', 'a'] * 5
    assert len(syncs) == 5
    # A replacement at this path must be read afresh, not borrow old EOF proof.
    replacement = tmp_path / 'replacement'
    replacement.write_bytes(b'{"replacement":1}\n{"torn":')
    os.replace(replacement, path)
    with state._transaction_log_lock:
        state._append_journal_batch_locked('{"next":2}\n')
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == [
        {'replacement': 1}, {'next': 2}]


def test_prepare_missing_journal_still_requires_complete_batch(tmp_path):
    with pytest.raises(ValueError, match='delimiter'):
        JsonlStore(tmp_path / 'missing.jsonl').prepare_batch('{"missing":1}')
