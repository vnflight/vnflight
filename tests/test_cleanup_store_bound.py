"""The cleanup obligation store never writes what its reader refuses."""
import json
import time

import pytest

from vnflight import cleanup_obligations
from vnflight.bridge import SlotManager
from vnflight.cleanup_obligations import CleanupObligations


def _row(store, slot_id, **extra):
    path = "C:/Games/" + "/".join(["冒険" * 22] * 4) + "/game.exe"
    return dict(pending=True, bridge_launch_id=store.bridge_id, slot_id=slot_id, pid=slot_id,
                observation=dict(pid=slot_id, executable=path, created_at=103404.25),
                lifetime=dict(pid=slot_id, platform="windows", birth=1034042500000), **extra)


def _fill(store, limit, **extra):
    rows = {}
    total = len(json.dumps(dict(version=1, records={})))
    for slot_id in range(1, 4096):
        identity = f"{slot_id:048x}"
        row = _row(store, slot_id, **json.loads(json.dumps(extra)))
        size = len(json.dumps({identity: row})) - 2 + (2 if rows else 0)
        if total + size > limit:
            return rows
        total += size
        rows[identity] = row
    raise AssertionError("fixture did not reach the byte bound")


def test_a_full_store_of_pending_obligations_refuses_instead_of_writing_past_the_reader(tmp_path):
    store = CleanupObligations(tmp_path)
    store.bridge_id = "bridge"
    store._save(_fill(store, cleanup_obligations._MAX_STORE_BYTES))
    with pytest.raises(OSError, match="capacity reached"):
        row = _row(store, 9999)
        store.retain("f" * 48, "bridge", 9999, 9999, row['observation'], row['lifetime'])
    assert store.path.stat().st_size <= cleanup_obligations._MAX_STORE_BYTES
    manager = SlotManager(storage_dir=tmp_path, load_archives=False)
    assert len(manager.cleanup_obligations.records) == len(store.records)


def test_old_audits_yield_bytes_to_a_new_obligation(tmp_path):
    store = CleanupObligations(tmp_path)
    store.bridge_id = "bridge"
    now = time.time()
    rows = _fill(store, cleanup_obligations._MAX_STORE_BYTES,
                 abandoned=dict(at=now, last_observation=None, reason="operator"))
    for index, row in enumerate(rows.values()):
        row.update(pending=False)
        row['abandoned']['at'] = now - index  # Later rows are older.
    store._save(rows)
    oldest = list(rows)[-1]
    record = store.retain("f" * 48, "bridge", 9999, 9999, _row(store, 9999)['observation'])
    assert record['pending'] and store.path.stat().st_size <= cleanup_obligations._MAX_STORE_BYTES
    reopened = CleanupObligations(tmp_path)
    assert reopened.get("f" * 48) == record and oldest not in reopened.records
    kept = [key for key in rows if key in reopened.records]
    assert kept == list(rows)[:len(kept)]  # Only the oldest audits made room.


def test_a_verified_exit_stays_distinguishable_after_an_unrelated_retain(tmp_path):
    store = CleanupObligations(tmp_path)
    store.retain('A', 'bridge', 1, 999999)
    store.records['A']['pid'] = None  # No live process can match the fixture.
    from unittest.mock import patch
    with patch.object(CleanupObligations, 'state', staticmethod(lambda record: 'dead')):
        verified = store.finish('A')
    assert verified['pending'] is False and not verified.get('abandoned')
    store.retain('B', 'bridge', 2, 999998)
    again = CleanupObligations(tmp_path).finish('A')
    assert again is not None and again['pending'] is False and not again.get('abandoned')


def test_verified_exits_yield_to_new_obligations_before_abandonment_audits(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup_obligations, '_CAPACITY', 3)
    store = CleanupObligations(tmp_path)
    now = time.time()
    store._save({
        'audit': dict(pending=False, abandoned=dict(at=now - 10, last_observation=None, reason='operator')),
        'verified': dict(pending=False, verified_at=now),
        'pending': dict(pending=True)})
    store.retain('new', 'bridge', 4, 4)
    assert set(store.records) == {'audit', 'pending', 'new'}
