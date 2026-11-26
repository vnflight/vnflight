"""Retire credentials only after their own store deliberately retired the result."""
import json
import os
from pathlib import Path

import pytest

from vnflight import archive_retention as retention, session_runtime as runtime
from vnflight.bridge import SlotManager
from vnflight.credentials import CredentialBinding, load_session, write_private_document
from vnflight.jsonl_store import JsonlStore
from test_operator_session_retention import dead_bridge_identity, seed, record, URL


def archive(manager, name):
    slot = manager.assign(name)
    game = manager.get(slot)
    game.push_event(dict(type='narration', text='Retained story: ' + name))
    game.push_event(dict(type='context', context='in_game'))
    game.set_pending_request(dict(type='choice_request', id='menu-' + name, choices=['Left', 'Right']))
    assert game.submit_command_with_ack(dict(name='act', args={'index': 1}, nonce=name,
                                           reset_generation=0))[0]
    assert manager.free(slot)
    return slot


@pytest.fixture
def history(tmp_path, dead_bridge_identity):
    storage = tmp_path / 'archives'
    manager = SlotManager(storage_dir=str(storage), load_archives=False)
    scope = manager.enable_session_retention()
    assert scope is not None
    assert archive(manager, 'old') == 1
    _, paths = seed(tmp_path, 'old-history', dead_bridge_identity,
                    rows={'launch': record()})
    owner = json.loads(paths[2].read_text())
    owner['archive_scope'] = scope
    write_private_document(paths[2], owner)
    archive(manager, 'new')
    return manager, scope, paths


def retire_old(manager):
    manager._MAX_TRANSACTION_ARCHIVES = 1
    manager._prune_transaction_archives()


def prune(root):
    return runtime.prune_operator_sessions(root, CredentialBinding(URL, 'current'))


def test_historical_credentials_survive_until_their_archive_is_retired(tmp_path, history):
    manager, scope, paths = history
    # A compaction receipt alone isn't enough: this archive still exists.
    assert manager._compact_transaction_archive_index()
    before = [path.read_bytes() for path in paths]
    assert prune(tmp_path) == []
    assert [path.read_bytes() for path in paths] == before
    assert manager.get_transaction_archive(1).get_transcript()
    retire_old(manager)
    assert prune(tmp_path) == ['old-history']
    assert not any(path.exists() for path in paths)
    assert not any(Path(str(path) + '.lock').exists() for path in paths)
    assert manager.get_transaction_archive(2) is not None


@pytest.mark.parametrize('damage', [
    'missing_proof', 'missing_scope', 'new_scope', 'wrong_scope', 'malformed_proof',
    'false_complete', 'boolean_version', 'wrong_digest', 'missing_index', 'changed_index',
    'torn_index', 'invalid_index', 'hardlinked_index', 'unknown_scope',
])
def test_missing_or_changed_retirement_evidence_preserves_credentials(tmp_path, history, damage):
    manager, scope, paths = history
    retire_old(manager)
    storage = Path(scope['root'])
    proof = storage / 'archive_retirement.json'
    namespace = storage / 'archive_scope.json'
    index = storage / 'transaction_archives.jsonl'
    if damage == 'missing_proof':
        proof.unlink()
    elif damage == 'missing_scope':
        namespace.unlink()
    elif damage == 'new_scope':
        namespace.write_text(json.dumps(dict(version=1, id='0' * 32)))
    elif damage in ('wrong_scope', 'false_complete', 'boolean_version', 'wrong_digest'):
        document = json.loads(proof.read_text())
        key, value = {'wrong_scope': ('scope', '0' * 32), 'false_complete': ('complete', False),
                      'boolean_version': ('version', True), 'wrong_digest': ('index_sha256', '0' * 64)}[damage]
        document[key] = value
        proof.write_text(json.dumps(document))
    elif damage == 'malformed_proof':
        proof.write_text('{')
    elif damage == 'missing_index':
        index.unlink()
    elif damage == 'changed_index':
        index.write_bytes(index.read_bytes() + b'{"slot_id":3}\n')
    elif damage == 'torn_index':
        index.write_bytes(index.read_bytes().rstrip(b'\n'))
    elif damage == 'invalid_index':
        index.write_bytes(b'{"slot_id":true}\n')
    elif damage == 'hardlinked_index':
        os.link(index, tmp_path / 'another-index')
    else:
        owner = json.loads(paths[2].read_text())
        owner.pop('archive_scope')
        write_private_document(paths[2], owner)
    before = [path.read_bytes() for path in paths]
    assert prune(tmp_path) == []
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize('obligation', ['claimed', 'process', 'launch_file', 'claim', 'retained', 'future', 'cleanup_pending'])
def test_proof_never_discards_a_cleanup_obligation(tmp_path, history, dead_bridge_identity, obligation):
    manager, _, paths = history
    retire_old(manager)
    document = load_session(paths[0])
    row = document['reservations']['launch']
    if obligation == 'claimed':
        row['status'] = 'claimed'
    elif obligation == 'process':
        row['process'] = dead_bridge_identity
    elif obligation == 'launch_file':
        row['launch_file'] = dict(path=str(tmp_path / 'launch.json'), game_launch_id='launch')
    elif obligation == 'claim':
        row['launch_resources'] = dict(claim=str(tmp_path / 'claim'), storage_roots={})
    elif obligation == 'cleanup_pending':
        row['cleanup_pending'] = True
    else:
        row['slot_id'] = 2 if obligation == 'retained' else 3
    write_private_document(paths[0], document)
    before = [path.read_bytes() for path in paths]
    assert prune(tmp_path) == []
    assert [path.read_bytes() for path in paths] == before


def test_failed_directory_sync_does_not_publish_retirement(tmp_path, history, monkeypatch):
    manager, scope, paths = history
    with monkeypatch.context() as patch:
        def fail_sync(path):
            raise OSError('injected directory sync failure')
        patch.setattr(JsonlStore, 'sync_directory', fail_sync)
        retire_old(manager)
    assert not (Path(scope['root']) / 'archive_retirement.json').exists()
    assert prune(tmp_path) == []
    assert all(path.exists() for path in paths)
    assert manager._compact_transaction_archive_index()
    assert prune(tmp_path) == ['old-history']


def test_index_read_failure_keeps_original_and_cannot_publish_proof(tmp_path, history, monkeypatch):
    import builtins
    manager, scope, paths = history
    target = Path(scope['root']) / 'transaction_archives.jsonl'
    before = target.read_bytes()
    native_open = builtins.open
    def unavailable(path, *args, **kwargs):
        if Path(path) == target:
            raise PermissionError('injected file lock')
        return native_open(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(builtins, 'open', unavailable)
        retire_old(manager)
    assert target.read_bytes() == before
    assert prune(tmp_path) == []
    assert all(path.exists() for path in paths)


def test_optional_scope_and_note_failures_do_not_fail_bridge_work(tmp_path, monkeypatch):
    storage = tmp_path / 'archives'
    storage.mkdir()
    (storage / 'archive_scope.json').write_text('{bad')
    manager = SlotManager(storage_dir=str(storage), load_archives=False)
    assert manager.enable_session_retention() is None
    assert archive(manager, 'first') == 1
    assert manager._compact_transaction_archive_index()
    (storage / 'archive_scope.json').unlink()
    assert manager.enable_session_retention() is not None
    monkeypatch.setattr(retention, 'write_owned_note', lambda *args: False)
    assert archive(manager, 'second') == 2
    assert manager._compact_transaction_archive_index()
    assert not (storage / 'archive_retirement.json').exists()


def test_unverified_older_index_entry_survives_compaction_and_restart(tmp_path):
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    scope = manager.enable_session_retention()
    archive(manager, 'old')
    archive(manager, 'new')
    restored = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    restored._MAX_TRANSACTION_ARCHIVES = 1
    restored._load_transaction_archives()
    assert restored.enable_session_retention() == scope
    assert set(restored.transaction_archives) == {1, 2}
    assert all(not pending['started'] for pending in restored._archive_loads.values())
    assert restored._compact_transaction_archive_index()
    assert not retention.archived_session_history_retired(scope, {'launch': record()})
    rows = [json.loads(line) for line in (tmp_path / 'transaction_archives.jsonl').read_text().splitlines()]
    assert {row['slot_id'] for row in rows} == {1, 2}
    again = SlotManager(storage_dir=str(tmp_path))
    assert again.get_transaction_archive(1) is not None


def test_retirement_rechecks_proof_before_deleting_session(tmp_path, history, monkeypatch):
    manager, scope, paths = history
    retire_old(manager)
    native_write = runtime.write_private_document
    def invalidate_after_intent(path, document):
        native_write(path, document)
        if path == paths[2] and document.get('session_retired'):
            (Path(scope['root']) / 'archive_retirement.json').unlink()
    monkeypatch.setattr(runtime, 'write_private_document', invalidate_after_intent)
    assert prune(tmp_path) == []
    assert all(path.exists() for path in paths)


@pytest.mark.parametrize('kind', ['root', 'scope', 'proof'])
def test_linked_archive_evidence_never_authorizes_retirement(tmp_path, history, kind):
    manager, scope, paths = history
    retire_old(manager)
    storage = Path(scope['root'])
    if kind == 'root':
        # A junction works without Windows symlink privileges.
        target = tmp_path / 'archive-alias'
        if os.name == 'nt':
            from test_tool_safety_guards import junction
            junction(target, storage)
        else:
            target.symlink_to(storage, target_is_directory=True)
        owner = json.loads(paths[2].read_text())
        owner['archive_scope']['root'] = str(target)
        write_private_document(paths[2], owner)
    else:
        target = storage / ('archive_scope.json' if kind == 'scope' else 'archive_retirement.json')
        os.link(target, tmp_path / ('protected-' + kind))
    before = [path.read_bytes() for path in paths]
    try:
        assert prune(tmp_path) == []
        assert [path.read_bytes() for path in paths] == before
        if kind == 'root':
            assert retention.create_archive_retention_scope(target) is None
    finally:
        if kind == 'root':
            if os.name == 'nt':
                os.rmdir(target)
            else:
                target.unlink()


def test_compaction_and_retention_share_the_strict_index_decoder(tmp_path, history):
    manager, scope, paths = history
    retire_old(manager)
    target = Path(scope['root']) / 'transaction_archives.jsonl'
    target.write_bytes(b'{"slot_id":2,"timestamp":"NaN"}\n')
    before = target.read_bytes()
    assert manager._compact_transaction_archive_index() is False
    assert retention.publish_archive_retirement(scope) is False
    assert prune(tmp_path) == []
    assert target.read_bytes() == before
    assert all(path.exists() for path in paths)
