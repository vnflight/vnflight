import json
import os
from pathlib import Path

import pytest

from vnflight import archive_retention as retention
from vnflight.bridge import SlotManager


@pytest.mark.parametrize('damaged', [False, True])
def test_restart_keeps_overflow_archives_verifiable_and_retires_only_verified(tmp_path, monkeypatch, damaged):
    from vnflight.reservations import Busy
    monkeypatch.setattr(SlotManager, '_MAX_TRANSACTION_ARCHIVES', 2)
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    def archive(owner, name):
        slot = owner.assign(name)
        game = owner.get(slot)
        assert game.submit_command_with_ack(dict(name='act', args={'index': 1},
            nonce=name, reset_generation=0))[0]
        assert owner.free(slot)
        return slot, Path(game._transaction_log_path)
    old, journal = archive(manager, 'one')
    archive(manager, 'two')
    with monkeypatch.context() as fault:
        def busy():
            raise Busy()
        fault.setattr(manager, '_prune_transaction_archives', busy)
        archive(manager, 'three')
    if damaged:
        journal.write_bytes(journal.read_bytes() + b'not-json\n')
    before = journal.read_bytes()
    restored = SlotManager(storage_dir=str(tmp_path))
    old_result = restored.get_transaction_archive(old)
    assert (old_result is None) is damaged
    if not damaged:
        assert old_result.get_action_transaction('one')['transaction_state'] == 'failed'
    restored._prune_transaction_archives()
    assert journal.exists() is damaged
    if damaged:
        assert journal.read_bytes() == before
    index = tmp_path / 'transaction_archives.jsonl'
    ids = [json.loads(line)['slot_id'] for line in index.read_text().splitlines()]
    assert (old in ids) is damaged
    again = SlotManager(storage_dir=str(tmp_path))
    assert (old in again.transaction_archives) is damaged


def journal(root, name='transactions_fixture.jsonl', *, owner='dead', old=True):
    root.mkdir(exist_ok=True)
    target = root / name
    target.write_text('{"story":"keep until retention expires"}\n', encoding='utf-8')
    marker = Path(str(target) + '.owner')
    marker.write_text(json.dumps(dict(version=1, journal=name, owner=owner)), encoding='utf-8')
    for path in (target, marker):
        os.utime(path, (1 if old else 10000000,)*2)
    return target, marker


@pytest.mark.parametrize('case', ['expired', 'live', 'unknown', 'retained', 'recent', 'unmarked', 'malformed', 'foreign'])
def test_orphan_retention_needs_age_ownership_and_no_index(tmp_path, monkeypatch, case):
    monkeypatch.setattr(retention, 'owned_process_state', lambda identity: identity)
    target, marker = journal(tmp_path, owner=case if case in {'live', 'unknown'} else 'dead', old=case!='recent')
    if case == 'unmarked': marker.unlink()
    if case == 'malformed': marker.write_text('bad json', encoding='utf-8')
    if case == 'foreign':
        marker.write_text(json.dumps(dict(version=1, journal='../outside.jsonl', owner='dead')), encoding='utf-8')
        os.utime(marker, (1, 1))
    retained = [str(target)] if case == 'retained' else []
    assert retention.prune_orphan_journals(tmp_path, retained, now=10000001) == ([target.name] if case=='expired' else [])
    assert target.exists() == (case!='expired')


def test_damaged_archive_index_preserves_orphans(tmp_path, monkeypatch):
    monkeypatch.setattr(retention, 'owned_process_state', lambda _: 'dead')
    target, _ = journal(tmp_path)
    (tmp_path / 'transaction_archives.jsonl').write_text('not json\n', encoding='utf-8')
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    manager._prune_orphan_journals()
    assert target.exists()


def test_retired_transcript_is_lossless_and_releases_live_screens(tmp_path):
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign('fixture', 123)
    game = manager.get(slot)
    for text in ('first line', 'same line', 'same line'):
        game.push_event(dict(type='narration', text=text))
    before = game.get_state()['transcript']
    game.latest_screenshot = 'x' * 2000000
    game.current_screen = {'buttons': [{'label':'old'}] * 500}
    game.current_game_state = {'interactions': [{'label':'old'}] * 500}
    assert manager.free(slot)
    archive = manager.get_transaction_archive(slot)
    assert isinstance(archive.transcript, retention.ArchivedTranscript)
    # The bridge appends the reservation_ended row as the final row at free.
    retired = archive.get_state()['transcript']
    assert retired[:-1] == before
    assert retired[-1]['type'] == 'reservation_ended' and retired[-1]['process'] == 'unconfirmed'
    assert archive.get_transcript(last_n=2) == retired[-2:]
    assert archive.latest_screenshot is archive.current_screen is archive.current_game_state is None


def test_pruning_an_archive_removes_its_owner_sidecars(tmp_path):
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign('fixture', 123)
    game = manager.get(slot)
    journal = Path(game._transaction_log_path)
    marker = Path(str(journal) + '.owner')
    lock = Path(str(marker) + '.lock')
    assert not marker.exists() and not lock.exists()
    game.push_event(dict(type='narration', text='Final unread line'))
    # Only a run with an action owns a sealed transaction journal.
    assert game.submit_command_with_ack({
        'name': 'act', 'args': {'index': 1}, 'nonce': 'act', 'reset_generation': 0,
    })[0]
    assert manager.free(slot)
    assert marker.exists() and not lock.exists()
    manager._MAX_TRANSACTION_ARCHIVES = 0
    manager._prune_transaction_archives()
    assert not any(path.exists() for path in (journal, marker, lock))


def test_junction_root_does_not_authorize_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(retention, 'owned_process_state', lambda _: 'dead')
    outside = tmp_path / 'outside'
    target, _ = journal(outside)
    link = tmp_path / 'link'
    if os.name == 'nt':
        from test_tool_safety_guards import junction
        junction(link, outside)
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        assert retention.prune_orphan_journals(link, [], now=10000001) == []
        assert target.exists()
    finally:
        if os.name == 'nt': os.rmdir(link)
        else: link.unlink()


@pytest.mark.parametrize('mode', [0o700, 0o755, 0o777])
def test_registration_and_first_write_do_not_require_private_note_directory(tmp_path, mode):
    from vnflight.bridge import GameState
    tmp_path.chmod(mode)
    game = GameState(storage_dir=str(tmp_path))
    game.configure_identity(1, 'owned-fixture', os.getpid())
    journal = Path(game._transaction_log_path)
    marker = Path(str(journal) + '.owner')
    assert not marker.exists()
    assert game._persist_transaction_meta()
    assert journal.exists() and marker.exists()
    assert not Path(str(marker) + '.lock').exists()
    if os.name != 'nt':
        assert marker.stat().st_mode & 0o077 == 0
        assert tmp_path.stat().st_mode & 0o777 == mode


def test_optional_note_failure_cannot_fail_registration_or_journal(tmp_path, monkeypatch):
    from vnflight import owned_notes
    from vnflight.bridge import GameState
    monkeypatch.setattr(owned_notes.JsonlStore, 'stage', lambda path: (_ for _ in ()).throw(PermissionError('read-only note')))
    game = GameState(storage_dir=str(tmp_path))
    game.configure_identity(1, 'owned-fixture', os.getpid())
    assert game._persist_transaction_meta()
    assert Path(game._transaction_log_path).is_file()
    assert not Path(game._transaction_log_path + '.owner').exists()


def test_unavailable_platform_census_is_only_a_missing_cleanup_hint(tmp_path, monkeypatch):
    target = tmp_path / 'transactions_fixture.jsonl'
    target.write_text('{}\n', encoding='utf-8')
    def unavailable(pid):
        raise RuntimeError('platform census unavailable')
    monkeypatch.setattr(retention, '_journal_writer_identity', unavailable)
    assert retention.note_journal_owner(target) is False
    assert target.read_text(encoding='utf-8') == '{}\n'


def test_missing_writer_identity_is_not_cached_forever(tmp_path, monkeypatch):
    retention._journal_writer_identity.cache_clear()
    path = tmp_path / 'transactions_retry.jsonl'
    path.write_text('{}\n', encoding='utf-8')
    from vnflight.process_ownership import read_owned_process
    owner = read_owned_process(os.getpid())
    values = iter([None, owner])
    monkeypatch.setattr(retention, 'read_owned_process', lambda pid: next(values))
    try:
        assert retention.note_journal_owner(path) is False
        assert retention.note_journal_owner(path) is True
        assert json.loads(Path(str(path)+'.owner').read_text())['owner'] == owner
    finally:
        retention._journal_writer_identity.cache_clear()


@pytest.mark.parametrize('corrupt', [False, True])
def test_archives_load_on_first_read_and_verify_the_journal_seal(tmp_path, monkeypatch, corrupt):
    from vnflight.bridge import GameState
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign('archived')
    game = manager.get(slot)
    game.push_event(dict(type='context', context='in_game'))
    game.set_pending_request(dict(type='choice_request', id='menu', choices=['Left', 'Right']))
    assert game.submit_command_with_ack(dict(name='act', args={'index':1}, nonce='owned', reset_generation=0))[0]
    assert manager.free(slot)
    path = Path(game._transaction_log_path)
    if corrupt:
        rows = [json.loads(row) for row in path.read_text().splitlines()]
        rows = [row for row in rows if row.get('journal_type') != 'act_transaction_seal']
        path.write_text(''.join(json.dumps(row)+'\n' for row in rows))
    original = GameState._load_transaction_journal
    calls = []
    def load(state):
        calls.append(state._transaction_log_path)
        return original(state)
    monkeypatch.setattr(GameState, '_load_transaction_journal', load)
    restored = SlotManager(storage_dir=str(tmp_path))
    assert not calls, 'Bridge startup must not parse retained journals'
    archive = restored.get_transaction_archive(slot)
    assert len(calls) == 1
    assert (archive is None) is corrupt
    assert restored.get_transaction_archive(slot) is archive
    assert len(calls) == 1
    if not corrupt:
        assert archive.get_action_transaction('owned')['transaction_state'] == 'failed'
    assert path.exists()


@pytest.mark.parametrize('pruning', [False, True])
def test_stalled_archive_read_is_bounded_and_does_not_hold_manager_lock(tmp_path, monkeypatch, pruning):
    import threading
    from vnflight.bridge import GameState
    from vnflight.reservations import Busy
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign('archived')
    manager.get(slot).submit_command_with_ack(dict(name='act', args={'index': 1}, nonce='live', reset_generation=0))
    assert manager.free(slot)
    restored = SlotManager(storage_dir=str(tmp_path))
    entered, release = threading.Event(), threading.Event()
    original = GameState._load_transaction_journal
    def blocked(state):
        entered.set()
        assert release.wait(5)
        return original(state)
    monkeypatch.setattr(GameState, '_load_transaction_journal', blocked)
    try:
        if pruning:
            import time
            restored._MAX_TRANSACTION_ARCHIVES = 0
            start = time.monotonic()
            restored._prune_transaction_archives()
            assert time.monotonic() - start < .25
            assert slot in restored.transaction_archives
        else:
            with pytest.raises(Busy):
                restored.get_transaction_archive(slot)
        assert entered.wait(1)
        assert restored._lock.acquire(timeout=.1)
        restored._lock.release()
        # A retry joins the same reader rather than starting another one.
        assert restored._archive_loads[slot]['started']
    finally:
        release.set()
        assert restored._archive_loads[slot]['ready'].wait(3)


@pytest.mark.parametrize('committed', [False, True])
def test_pruning_verifies_a_restarted_archive_before_deleting_it(tmp_path, monkeypatch, committed):
    from vnflight.jsonl_store import JsonlStore
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    slot = manager.assign('old')
    game = manager.get(slot)
    game.submit_command_with_ack(dict(name='act', args={'index': 1}, nonce='old', reset_generation=0))
    with monkeypatch.context() as fault:
        if not committed:
            def interrupted(*args, **kwargs):
                raise PermissionError('Seal publication failed after index write')
            fault.setattr(JsonlStore, 'publish', interrupted)
        assert manager.free(slot) is committed
    path = Path(game._transaction_log_path)
    before = path.read_bytes()
    restored = SlotManager(storage_dir=str(tmp_path))
    restored._MAX_TRANSACTION_ARCHIVES = 1
    new = restored.assign('new')
    restored.get(new).submit_command_with_ack(dict(name='act', args={'index': 1}, nonce='new', reset_generation=0))
    assert restored.free(new)
    # Pruning starts verification without making the successful free wait.
    restored.get_transaction_archive(slot)
    restored._prune_transaction_archives()
    assert path.exists() is not committed
    if not committed:
        assert path.read_bytes() == before


def test_retired_slot_marker_does_not_block_orphan_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(retention, "owned_process_state", lambda _: "dead")
    manager = SlotManager(storage_dir=str(tmp_path), load_archives=False)
    manager._MAX_TRANSACTION_ARCHIVES = 2
    for i in range(3):
        slot = manager.assign("fixture%d" % i)
        game = manager.get(slot)
        game.push_event(dict(type="narration", text="test"))
        if i == 0:
            assert game.submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="act",
                                                     reset_generation=0))[0]
        assert manager.free(slot)
    orphan, _ = journal(tmp_path, "transactions_orphan.jsonl")
    SlotManager(storage_dir=str(tmp_path))
    assert not orphan.exists()
