"""A refused free must remain live even if the bridge crashes before retry."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from vnflight.bridge import GameState, SlotManager
from vnflight.jsonl_store import JsonlStore


def live_slot(root):
    manager = SlotManager(storage_dir=str(root))
    slot = manager.assign("owned_fixture")
    game = manager.get(slot)
    game.submit_command_with_ack(dict(name="act", args={"index": 1},
                                     nonce="live", reset_generation=0))
    return manager, slot, game


def restore(game):
    recovered = GameState()
    recovered._transaction_log_path = game._transaction_log_path
    recovered._load_transaction_journal()
    return recovered


@pytest.mark.parametrize('boundary', ['memory', 'unmap'])
@pytest.mark.parametrize('with_transaction', [False, True])
def test_committed_free_can_finish_after_interrupted_cleanup(tmp_path, monkeypatch, boundary, with_transaction):
    if with_transaction:
        manager, slot, game = live_slot(tmp_path)
    else:
        manager = SlotManager(storage_dir=str(tmp_path))
        slot = manager.assign('empty_owned_fixture')
        game = manager.get(slot)
    method = '_finish_terminal_memory_locked' if boundary == 'memory' else '_supersede_inputs_locked'
    def interrupted(*args):
        raise RuntimeError('owned interruption after commit')
    with monkeypatch.context() as patch:
        patch.setattr(game, method, interrupted)
        with pytest.raises(RuntimeError, match='owned interruption'):
            manager.free_with_status(slot)
    assert manager.get(slot) is game and game.lifecycle == 'closed'
    seal_id = game._transaction_seal_id
    path = Path(game._transaction_log_path)
    journal = path.read_bytes() if path.exists() else b''
    assert manager.free_with_status(slot) == (True, None)
    assert manager.get(slot) is None and game._transaction_seal_id == seal_id
    if with_transaction:
        assert game.get_action_transaction('live')['transaction_state'] == 'failed'
        assert restore(game).get_action_transaction('live')['transaction_state'] == 'failed'
    # Retrying completion neither appends to a seal nor creates a journal
    # for an empty slot that had none at commit time.
    if with_transaction:
        assert path.read_bytes() == journal
    else:
        assert not journal and not path.exists()


@pytest.mark.parametrize('boundary', ['_cancel_queued_commands_locked', '_supersede_inputs_locked',
                                      '_reset_passive_overlay_state_locked', '_clear_title_hold_locked'])
def test_reset_preparation_failure_changes_neither_live_nor_durable_generation(tmp_path, monkeypatch, boundary):
    _, _, game = live_slot(tmp_path)
    game.submit_command(dict(name='advance', nonce='queued'))
    game._input_results['input'] = dict(status='pending')
    before = list(game.pending_commands)
    original = getattr(GameState, boundary)
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('owned preparation failure')
    with monkeypatch.context() as patch:
        patch.setattr(GameState, boundary, interrupted)
        with pytest.raises(RuntimeError, match='owned preparation'):
            game.reset()
    assert game.reset_generation == restore(game).reset_generation == 0
    assert game.lifecycle == 'open' and game.pending_commands == before
    assert game._input_results['input']['status'] == 'pending'
    assert game.get_action_transaction('live')['transaction_state'] == 'accepted'
    assert game.reset()
    assert game.reset_generation == restore(game).reset_generation == 1


def test_committed_reset_needs_no_followup_terminal_snapshot_write(tmp_path, monkeypatch):
    from vnflight.reservations import Busy
    _, _, game = live_slot(tmp_path)
    game.submit_command(dict(name='advance', nonce='queued'))
    original = game._persist_transaction
    def interrupted(record):
        if record.get('transaction_state') == 'failed':
            raise Busy()
        return original(record)
    with monkeypatch.context() as patch:
        patch.setattr(game, '_persist_transaction', interrupted)
        assert game.reset()
    assert game.lifecycle == 'open'
    assert game.reset_generation == restore(game).reset_generation == 1
    assert not game.pending_commands
    before = list(game.transcript)
    assert [e['nonce'] for e in before] == ['queued']
    game.retry_journal()
    assert game.reset_generation == 1 and game.transcript == before
    assert not game._transaction_snapshot_backlog
    assert restore(game).get_action_transaction('live')['transaction_state'] == 'failed'


@pytest.mark.parametrize("boundary", ["staged_sync", "archive_sync", "replace"])
def test_failed_free_survives_restart_before_any_retry(tmp_path, monkeypatch, boundary):
    manager, slot, game = live_slot(tmp_path)
    sync, replace = JsonlStore.sync, os.replace
    hit = []

    def failed_sync(stream):
        stage = getattr(stream, "mode", "") == "wb"
        archive = str(getattr(stream, "name", "")).endswith("transaction_archives.jsonl")
        if (boundary == "staged_sync" and stage) or (boundary == "archive_sync" and archive):
            stream.flush()  # A complete write is visible despite failed fsync.
            hit.append(boundary)
            raise OSError("owned complete-write failure")
        sync(stream)

    def failed_replace(src, dst):
        if boundary == "replace" and str(dst) == game._transaction_log_path:
            hit.append(boundary)
            raise OSError("owned publication failure")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(JsonlStore, "sync", failed_sync)
        patch.setattr(os, "replace", failed_replace)
        assert manager.free_with_status(slot) == (False, "persistence_failed")
        assert hit == [boundary]
        assert game.lifecycle == 'open'
        assert game._act_transactions["live"]["transaction_state"] == "accepted"
        assert restore(game)._act_transactions["live"]["transaction_state"] == "accepted"
        restarted = SlotManager(storage_dir=str(tmp_path))
        assert restarted.get_transaction_archive(slot) is None
        if boundary != "staged_sync":
            assert restarted.assign("next") > slot
    assert bool(list(tmp_path.glob(".seal-*"))) == (boundary != "staged_sync")
    game.retry_journal()
    assert manager.free(slot)
    assert not list(tmp_path.glob(".seal-*"))
    restarted = SlotManager(storage_dir=str(tmp_path))
    assert not list(tmp_path.glob('.seal-*'))  # The creating process died.
    assert restarted.get_transaction_archive(slot).get_action_transaction("live")["transaction_state"] == "failed"


@pytest.mark.parametrize("after_publish", [False, True])
def test_process_death_at_commit_boundary(tmp_path, after_publish):
    # os._exit bypasses compensation, Python cleanup, and in-memory bookkeeping.
    script = r'''
import os, sys
from vnflight.bridge import SlotManager
manager = SlotManager(storage_dir=sys.argv[1])
slot = manager.assign("owned_fixture")
game = manager.get(slot)
game.submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="live", reset_generation=0))
original = os.replace
def crash(src, dst):
    if str(dst) == game._transaction_log_path:
        if sys.argv[2] == "True":
            original(src, dst)
        os._exit(73)
    return original(src, dst)
os.replace = crash
manager.free(slot)
raise AssertionError("commit boundary not reached")
'''
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path), str(after_publish)],
                            env=env, capture_output=True, timeout=15)
    assert result.returncode == 73, result.stderr.decode(errors="replace")
    index = [json.loads(line) for line in (tmp_path / "transaction_archives.jsonl").read_text().splitlines()]
    assert len(index) == 1
    row = index[0]
    recovered = GameState()
    recovered._transaction_log_path = row["journal_path"]
    recovered._load_transaction_journal()
    expected = "failed" if after_publish else "accepted"
    assert recovered.get_action_transaction("live")["transaction_state"] == expected
    restarted = SlotManager(storage_dir=str(tmp_path))
    archive = restarted.get_transaction_archive(row["slot_id"])
    assert (archive is not None) == after_publish
    if archive:
        assert archive.get_action_transaction("live")["transaction_state"] == "failed"
        assert archive.consume_command() is None


def test_directory_sync_failure_after_commit_does_not_reopen_slot(tmp_path, monkeypatch):
    from vnflight import bridge
    messages = []
    monkeypatch.setattr(bridge, 'diagnostic', lambda message, **kw: messages.append(message))
    manager, slot, game = live_slot(tmp_path)
    sync = JsonlStore.sync_directory

    def failed_directory(path):
        if path == game._transaction_log_path:
            raise OSError("owned directory sync failure")
        sync(path)

    monkeypatch.setattr(JsonlStore, "sync_directory", failed_directory)
    assert manager.free_with_status(slot) == (True, None)
    assert manager.get(slot) is None
    assert any('committed' in message for message in messages)
    assert SlotManager(storage_dir=str(tmp_path)).get_transaction_archive(slot) is not None


def test_archive_compaction_preserves_commit_evidence(tmp_path):
    manager, slot, game = live_slot(tmp_path)
    # An evicted record and event exist only on disk; copying the journal must
    # retain them along with the current transaction being terminalized.
    assert game._persist_transaction_snapshot(dict(action_nonce="old", action_id=0,
        revision=1, transaction_state="settled"))
    assert game._persist_transaction_event("old", dict(type="dialogue", text="retained", _seq=1))
    assert manager.free(slot)
    assert manager._compact_transaction_archive_index()
    recovered = SlotManager(storage_dir=str(tmp_path)).get_transaction_archive(slot)
    assert recovered.get_action_transaction("live")["transaction_state"] == "failed"
    assert recovered._act_transactions["old"]["events"][0]["text"] == "retained"
    assert recovered._transaction_seal_id == game._transaction_seal_id


@pytest.mark.parametrize('changed', [False, True])
def test_replacement_retries_reuse_stage_unless_live_state_changes(tmp_path, monkeypatch, changed):
    import shutil
    manager, slot, game = live_slot(tmp_path)
    copy, publish = shutil.copyfileobj, JsonlStore.publish
    copies = []
    def counted(source, target):
        copies.append(source.name)
        return copy(source, target)
    def blocked(source, target):
        raise PermissionError('owned reader prevents replacement')
    monkeypatch.setattr(shutil, 'copyfileobj', counted)
    with monkeypatch.context() as patch:
        patch.setattr(JsonlStore, 'publish', blocked)
        for _ in range(3):
            assert manager.free_with_status(slot) == (False, 'persistence_failed')
            assert restore(game).get_action_transaction('live')['transaction_state'] == 'accepted'
        assert len(copies) == 1
        assert len((tmp_path/'transaction_archives.jsonl').read_text().splitlines()) == 1
    if changed:
        assert game.consume_command()['nonce'] == 'live'
    assert manager.free(slot)
    assert len(copies) == (2 if changed else 1)
    assert not list(tmp_path.glob('.seal-*'))
    recovered = SlotManager(storage_dir=str(tmp_path)).get_transaction_archive(slot)
    assert recovered.get_action_transaction('live')['outcome_unconfirmed'] is changed


def test_staging_cleanup_preserves_live_unknown_and_unowned_files(tmp_path, monkeypatch):
    from vnflight import jsonl_store
    fd, name = JsonlStore.stage(tmp_path/'journal.jsonl')
    os.close(fd)
    unowned = tmp_path/'.seal-legacy'; unowned.write_text('unknown owner')
    JsonlStore.cleanup_stages(tmp_path)
    assert Path(name).exists() and unowned.exists()
    monkeypatch.setattr(jsonl_store, 'pid_state', lambda pid:'unknown')
    JsonlStore.cleanup_stages(tmp_path)
    assert Path(name).exists()
    monkeypatch.setattr(jsonl_store, 'pid_state', lambda pid:'dead')
    JsonlStore.cleanup_stages(tmp_path)
    assert not Path(name).exists() and unowned.exists()


def test_index_compaction_between_retries_reprepares_archive(tmp_path, monkeypatch):
    manager, slot, game = live_slot(tmp_path)
    prepared = []
    original = manager._persist_transaction_archive
    def prepare(*args):
        prepared.append(args[-1])
        return original(*args)
    monkeypatch.setattr(manager, '_persist_transaction_archive', prepare)
    with monkeypatch.context() as patch:
        patch.setattr(JsonlStore, 'publish', lambda *args: (_ for _ in ()).throw(PermissionError('reader')))
        assert not manager.free(slot)
    assert manager._compact_transaction_archive_index()
    assert manager.free(slot)
    assert len(prepared) == 2 and prepared[0] == prepared[1]
    # A journal-directory scan can recover a seal even when its index entry
    # was lost. Inspect the actual index, so that fallback cannot hide this bug.
    rows = [json.loads(line) for line in Path(manager._transaction_archive_path).read_text(encoding='utf-8').splitlines()]
    # Compaction keeps a retirement high-water record even if the only
    # index entry was prepared but had not committed yet.
    assert any(row.get('retired') and row['slot_id'] == slot for row in rows)
    assert any(row.get('seal_id') == prepared[-1] for row in rows)
    assert SlotManager(storage_dir=str(tmp_path)).get_transaction_archive(slot) is not None


def test_event_written_after_reuse_check_is_not_lost(tmp_path, monkeypatch):
    manager, slot, game = live_slot(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(JsonlStore, 'publish', lambda *args: (_ for _ in ()).throw(PermissionError('reader')))
        assert not manager.free(slot)
    commit = game._commit_terminal_journal
    def interleaved(*args):
        assert game._persist_transaction_event('live', dict(type='dialogue', text='late', _seq=9))
        return commit(*args)
    monkeypatch.setattr(game, '_commit_terminal_journal', interleaved)
    assert manager.free(slot)
    recovered = SlotManager(storage_dir=str(tmp_path)).get_transaction_archive(slot)
    assert any(e.get('text') == 'late' for e in recovered._act_transactions['live']['events'])


def test_live_stage_survives_executable_path_change(tmp_path, monkeypatch):
    from vnflight import jsonl_store
    identity={'pid':123,'created_at':456.,'executable':'/python',
              'linux_start_ticks':10,'linux_boot_id':'same-boot'}
    monkeypatch.setattr(jsonl_store, 'read_owned_process', lambda pid:dict(identity, pid=pid))
    monkeypatch.setattr(jsonl_store, 'pid_state', lambda pid:'alive')
    fd,name=JsonlStore.stage(tmp_path/'journal'); os.close(fd)
    identity['executable'] += ' (deleted)'
    identity['created_at'] += 100  # A wall-clock adjustment is not PID reuse.
    JsonlStore.cleanup_stages(tmp_path)
    assert Path(name).exists()
    identity['linux_start_ticks'] += 1
    JsonlStore.cleanup_stages(tmp_path)
    assert not Path(name).exists()


def test_free_retires_reservation_even_if_archive_maintenance_fails(tmp_path, monkeypatch):
    manager,slot,game=live_slot(tmp_path)
    finished=[]
    manager.authority=type('Authority', (), {'finish':lambda self,*args,**kw:finished.append(args)})()
    monkeypatch.setattr(manager, '_prune_transaction_archives',
        lambda: (_ for _ in ()).throw(TypeError('forced maintenance failure')))
    assert manager._free_with_status_guarded(slot) == (True, None)
    assert manager.get(slot) is None
    assert finished == [(game.registration_launch_id,)]
    assert game._log_file is None


def test_reset_commit_contains_terminal_outcomes_before_memory_install(tmp_path, monkeypatch):
    _, _, game = live_slot(tmp_path)
    original = game._persist_transaction_meta
    class ProcessDeath(BaseException):
        pass
    def die_after_commit(**kwargs):
        assert original(**kwargs)
        raise ProcessDeath()
    monkeypatch.setattr(game, '_persist_transaction_meta', die_after_commit)
    with pytest.raises(ProcessDeath):
        game.reset()
    recovered = restore(game)
    assert recovered.reset_generation == 1
    assert recovered.get_action_transaction('live')['transaction_state'] == 'failed'
    assert not recovered.get_action_transaction('live')['pending']
    records, _ = recovered._scan_transaction_journal('live')
    assert records['live']['transaction_state'] == 'failed'
    path = Path(game._transaction_log_path)
    rows = path.read_bytes().splitlines(keepends=True)
    commit = json.loads(rows[-1])
    assert commit['reset_generation'] == 1
    assert commit['terminal_snapshots'][0]['transaction_state'] == 'failed'
    # A torn last line cannot expose half of a reset, either.
    path.write_bytes(b''.join(rows[:-1]) + rows[-1][:len(rows[-1])//2])
    recovered = restore(game)
    assert recovered.reset_generation == 0
    assert recovered.get_action_transaction('live')['transaction_state'] == 'accepted'


def test_reset_plan_does_not_alias_nested_live_data(tmp_path, monkeypatch):
    _, _, game = live_slot(tmp_path)
    game._restoration_invalidations[('queued_load', 'old')] = {'nested': {'seen': []}}
    game._input_results['input'] = {'status': 'pending', 'nested': {'seen': []}}
    game._load_applied_receipts['known-load'] = {'command_nonce': 'load'}
    game._recent_command_nonces['load'] = {'dispatched': False}
    game.pending_commands.append({'name': 'load', 'nonce': 'load'})

    def snapshot(value):
        # Preserve every field, including tuple-keyed maps. Handles, locks and
        # the writer are intentionally shared owners, represented by identity.
        if isinstance(value, dict):
            return (type(value), tuple((snapshot(k), snapshot(v)) for k, v in value.items()))
        if isinstance(value, (list, tuple)):
            return (type(value), tuple(snapshot(item) for item in value))
        if isinstance(value, (set, frozenset)):
            return (type(value), frozenset(snapshot(item) for item in value))
        if value is None or isinstance(value, (str, bytes, bool, int, float)):
            return (type(value), value)
        return (type(value), id(value))

    # Reset reads receipt rows but must not deep-copy discarded histories.
    class Discarded(dict):
        def __deepcopy__(self, memo):
            pytest.fail('reset copied a buffer that it only discards')
    discarded = Discarded()
    game.transcript.append(discarded)
    game._log_buffer.append(discarded)
    game.requests_by_id['old'] = discarded
    game._delivered_command_result_nonces['old'] = discarded
    game._delivered_source_events[('old', 1)] = discarded
    before_fields = snapshot(vars(game))
    original = GameState._cancel_queued_commands_locked
    def mutate_nested(projection, *args, **kwargs):
        projection._act_transactions['live']['events'].append({'type':'owned probe'})
        projection._restoration_invalidations[('queued_load', 'old')]['nested']['seen'].append('probe')
        projection._input_results['input']['nested']['seen'].append('probe')
        return original(projection, *args, **kwargs)
    monkeypatch.setattr(GameState, '_cancel_queued_commands_locked', mutate_nested)
    fields, snapshots = game._plan_reset()
    assert snapshot(vars(game)) == before_fields
    assert game.reset_generation == 0 and fields['reset_generation'] == 1
    assert snapshots[0]['transaction_state'] == 'failed'
    assert fields['transcript'] == [] and fields['_log_buffer'] == []
    assert fields['requests_by_id'] == {}
    # A confirmed load is not retroactively reported as an undispatched one.
    assert ('queued_load', 'load') not in fields['_restoration_invalidations']


@pytest.mark.skipif(os.name != 'nt', reason='Windows file sharing')
def test_reader_releases_during_bounded_publication_retry(tmp_path, monkeypatch):
    from vnflight import jsonl_store

    manager, slot, game = live_slot(tmp_path)
    reader = open(game._transaction_log_path, 'rb')
    retries = []

    def release_on_retry(_delay):
        retries.append(_delay)
        if not reader.closed:
            reader.close()

    monkeypatch.setattr(jsonl_store.time, 'sleep', release_on_retry)
    try:
        assert manager.free_with_status(slot) == (True, None)
        assert len(retries) >= 1
    finally:
        reader.close()
