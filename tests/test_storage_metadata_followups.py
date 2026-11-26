"""Metadata reads and retention must preserve their own authority boundaries."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from credential_helpers import provision
from test_session_runtime import running_bridge
from vnflight import archive_retention, mod_fetch
from vnflight.bridge import BridgeHandler, SlotManager


def test_reservation_status_does_not_join_an_exclusive_slot_operation(running_bridge, monkeypatch):
    owner = provision(running_bridge, 'status-fixture')
    peer = provision(running_bridge, 'peer-fixture')
    binding = owner.credential.binding
    monkeypatch.setattr(BridgeHandler, 'OPERATION_LOCK_TIMEOUT', .02)
    route = owner.bridge_url + '/reservations/' + binding.game_launch_id
    with running_bridge.slots.authority.operation_lock(binding.slot_id):
        code, result = owner._request('GET', route, timeout=2)
        assert code == 200 and result['state'] == 'claimed', result
        assert peer._request('GET', route, timeout=2)[0] == 403


def test_transcript_only_archive_is_readable_in_memory_but_not_indexed(tmp_path):
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign('story-only')
    game = manager.get(slot)
    game.push_event(dict(type='narration', text='A retained story occurrence'))
    assert manager.free(slot)
    assert manager.get_transaction_archive(slot).get_transcript()[0]['text'] == 'A retained story occurrence'
    assert manager._compact_transaction_archive_index()
    assert Path(manager._transaction_archive_path).read_text(encoding='utf-8') == ''
    restored = SlotManager(storage_dir=str(tmp_path))
    assert restored.get_transaction_archive(slot) is None
    assert not restored._unavailable_archive_paths


def test_legacy_null_seal_does_not_pin_an_expired_dead_owner_journal(tmp_path, monkeypatch):
    journal = tmp_path / 'transactions_story.jsonl'
    journal.write_text('{}\n', encoding='utf-8')
    marker = Path(str(journal) + '.owner')
    marker.write_text(json.dumps(dict(version=1, journal=journal.name, owner='dead')), encoding='utf-8')
    for path in (journal, marker):
        os.utime(path, (1, 1))
    index = dict(slot_id=7, seal_id=None, journal_path=str(journal), timestamp=1)
    (tmp_path / 'transaction_archives.jsonl').write_text(json.dumps(index) + '\n', encoding='utf-8')
    monkeypatch.setattr(archive_retention, 'owned_process_state', lambda _: 'dead')
    restored = SlotManager(storage_dir=str(tmp_path))
    assert restored._next_slot == 8
    assert not restored.transaction_archives and not restored._unavailable_archive_paths
    assert not journal.exists() and not marker.exists()


@pytest.mark.parametrize('owner,old', [('dead', False), ('live', True), ('unknown', True)])
def test_compaction_never_upgrades_a_null_seal_into_delete_authority(tmp_path, monkeypatch, owner, old):
    import time
    journal = tmp_path / 'transactions_story.jsonl'
    journal.write_text('{}\n', encoding='utf-8')
    marker = Path(str(journal) + '.owner')
    marker.write_text(json.dumps(dict(version=1, journal=journal.name, owner=owner)), encoding='utf-8')
    for path in (journal, marker):
        os.utime(path, (1 if old else time.time(),) * 2)
    index = dict(slot_id=7, seal_id=None, journal_path=str(journal), timestamp=1)
    (tmp_path / 'transaction_archives.jsonl').write_text(json.dumps(index) + '\n', encoding='utf-8')
    monkeypatch.setattr(archive_retention, 'owned_process_state', lambda value: value)
    manager = SlotManager(storage_dir=str(tmp_path))
    assert journal.exists()
    assert manager._compact_transaction_archive_index()
    manager._delete_archived_journals(list(manager._archive_cleanup_backlog))
    manager._prune_orphan_journals()
    assert journal.exists() and marker.exists()


@pytest.mark.parametrize('other', ['SAMPLE.rpy', 'folder/SAMPLE.rpy', 'Folder/sample.rpy'])
@pytest.mark.parametrize('same_bytes', [False, True])
def test_case_colliding_adapter_paths_fail_before_any_payload_download(tmp_path, monkeypatch, other, same_bytes):
    first = 'folder/sample.rpy' if '/' in other else 'sample.rpy'
    data = b'owned adapter fixture'
    digest = hashlib.sha256(data).hexdigest()
    mods = [dict(file=first, target='vnf_first.rpy', sha256=digest, requires_shim_api=0),
            dict(file=other, target='vnf_second.rpy', sha256=digest if same_bytes else '0' * 64,
                 requires_shim_api=0)]
    raw = json.dumps(dict(manifest_version=1, license=dict(file='LICENSE', sha256=digest),
                         games={'fixture': {'mods': mods}})).encode()
    calls = []
    def download(url, *args):
        calls.append(url)
        return raw
    monkeypatch.setattr(mod_fetch, '_mods_download', download)
    shim = tmp_path / 'shim.rpy'
    shim.write_text('_vnf_shim_api = 8\n', encoding='utf-8')
    target = tmp_path / 'snapshot'
    with pytest.raises(ValueError, match='Case-insensitive adapter file collision'):
        mod_fetch.fetch_mods_manifest('https://example.org/manifest.json',
            hashlib.sha256(raw).hexdigest(), target, shim_path=shim)
    assert len(calls) == 1 and not target.exists()
