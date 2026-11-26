"""Retire managed credential documents only after their exact owner has died."""
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from vnflight import session_runtime as runtime
from vnflight.credentials import (CredentialBinding, new_session, operator_session_path,
                                 session_lock, update_session, write_private_document)
from vnflight.process_ownership import read_owned_process, owned_process_state


URL = 'http://127.0.0.1:9873'


@pytest.fixture
def dead_bridge_identity():
    process = subprocess.Popen([sys.executable, '-B', '-c', 'import sys; sys.stdin.read()'],
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                identity = read_owned_process(process.pid)
                break
            except OSError:
                assert process.poll() is None
                assert time.monotonic() < deadline
                time.sleep(.01)
        process.communicate(b'', timeout=10)
        assert process.returncode == 0
        assert owned_process_state(identity) == 'dead'
        yield identity
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()


def seed(directory, identity, owner, *, rows=None, url=URL):
    binding = CredentialBinding(url, identity)
    path = operator_session_path(directory, binding)
    document = new_session(binding)
    document['reservations'] = rows or {}
    document['active_reservation'] = next(iter(document['reservations']), None)
    update_session(path, lambda _: None, initial=document)
    admin = path.with_suffix('.admin.json')
    note = path.with_suffix('.bridge.json')
    write_private_document(admin, dict(role='admin', token='fixture-admin',
        bridge_url=url, bridge_launch_id=identity))
    write_private_document(note, dict(version=1, bridge_url=url, bridge_launch_id=identity, process=owner))
    return binding, (path, admin, note)


def record(status='ended', **extra):
    return dict(game_id='owned-fixture', slot_id=1, slot_token='fixture-slot', status=status, **extra)


def test_persisting_new_bridge_prunes_dead_empty_operator_sessions(tmp_path, dead_bridge_identity):
    _, empty = seed(tmp_path, 'old-empty', dead_bridge_identity)
    _, ended = seed(tmp_path, 'old-ended', dead_bridge_identity, rows={'launch': record()})
    journals = tmp_path / 'bridge' / 'logs'
    journals.mkdir(parents=True)
    (journals / 'keep.journal').write_bytes(b'recovery evidence')
    binding = CredentialBinding(URL, 'current')
    runtime.persist_operator_bridge(tmp_path, binding, 'fixture-current-admin')
    assert not any(path.exists() for path in empty)
    assert all(path.exists() for path in ended)
    assert operator_session_path(tmp_path, binding).exists()
    assert (journals / 'keep.journal').read_bytes() == b'recovery evidence'
    assert not any(Path(str(path) + '.lock').exists() for path in empty)
    assert all(Path(str(path) + '.lock').exists() for path in ended)
    assert (empty[0].parent / '.credential-admission.lock').exists()


@pytest.mark.parametrize('obligation', ['pending', 'claimed', 'process', 'launch_file', 'install_claim'])
def test_retention_preserves_unfinished_cleanup(tmp_path, dead_bridge_identity, obligation):
    row = record()
    if obligation in ('pending', 'claimed'):
        row['status'] = obligation
    elif obligation == 'process':
        row['process'] = dead_bridge_identity
    elif obligation == 'launch_file':
        row['launch_file'] = dict(path=str(tmp_path / 'launch.json'), game_launch_id='launch')
    else:
        row['launch_resources'] = dict(claim=str(tmp_path / 'claim'), storage_roots={})
    _, paths = seed(tmp_path, 'needs-cleanup', dead_bridge_identity, rows={'launch': row})
    before = [path.read_bytes() for path in paths]
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == []
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize('state', ['alive', 'unknown', 'mismatch'])
def test_retention_requires_proven_dead_exact_owner(tmp_path, dead_bridge_identity, monkeypatch, state):
    _, paths = seed(tmp_path, 'not-proven-dead', dead_bridge_identity)
    monkeypatch.setattr(runtime, 'owned_process_state', lambda _: state)
    before = [path.read_bytes() for path in paths]
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == []
    assert [path.read_bytes() for path in paths] == before


def test_actual_live_bridge_owner_and_current_binding_are_preserved(tmp_path, dead_bridge_identity):
    _, live = seed(tmp_path, 'live', read_owned_process(os.getpid()))
    binding, current = seed(tmp_path, 'current', dead_bridge_identity)
    _, other = seed(tmp_path, 'other-url', dead_bridge_identity, url='http://127.0.0.1:9874')
    assert runtime.prune_operator_sessions(tmp_path, binding) == []
    assert all(path.exists() for path in live + current + other)


@pytest.mark.parametrize('bad', ['owner_binding', 'admin_binding', 'principal', 'json', 'hardlink', 'missing_session'])
def test_retention_keeps_unverified_documents(tmp_path, dead_bridge_identity, bad):
    _, paths = seed(tmp_path, 'unverified', dead_bridge_identity)
    path, admin, note = paths
    if bad in ('owner_binding', 'admin_binding'):
        changed = note if bad == 'owner_binding' else admin
        document = json.loads(changed.read_text())
        document['bridge_launch_id'] = 'another'
        write_private_document(changed, document)
    elif bad == 'principal':
        document = json.loads(path.read_text())
        document['principal'] = 'agent'
        write_private_document(path, document)
    elif bad == 'json':
        note.write_text('{bad', encoding='utf-8')
    elif bad == 'hardlink':
        os.link(path, tmp_path / 'protected-session')
    else:
        path.unlink()
    before = {item: item.read_bytes() for item in paths if item.exists()}
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == []
    assert {item: item.read_bytes() for item in paths if item.exists()} == before


def test_busy_session_is_not_retired(tmp_path, dead_bridge_identity):
    _, paths = seed(tmp_path, 'busy', dead_bridge_identity)
    with session_lock(paths[0]):
        assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == []
    assert all(path.exists() for path in paths)
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == ['busy']


def test_partial_retirement_retries_without_losing_its_proof(tmp_path, dead_bridge_identity, monkeypatch):
    _, (path, admin, note) = seed(tmp_path, 'retry', dead_bridge_identity)
    unlink = Path.unlink

    def locked_admin(target, *args, **kwargs):
        if target == admin:
            raise PermissionError('injected antivirus lock')
        return unlink(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', locked_admin)
        assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == []
    assert not path.exists()
    assert json.loads(note.read_text())['session_retired'] is True
    assert admin.exists()
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == ['retry']
    assert not any(item.exists() for item in (path, admin, note))


def test_retirement_rechecks_a_session_after_an_incomplete_cleanup(tmp_path, dead_bridge_identity):
    _, paths = seed(tmp_path, 'changed', dead_bridge_identity)
    note = json.loads(paths[2].read_text())
    note['session_retired'] = True
    write_private_document(paths[2], note)
    update_session(paths[0], lambda document: document['reservations'].update(launch=record('claimed')))
    before = [path.read_bytes() for path in paths]
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == []
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize('changed', ['root', 'lock'])
def test_retirement_preserves_files_if_the_locked_directory_changes(
        tmp_path, dead_bridge_identity, monkeypatch, changed):
    _, paths = seed(tmp_path, 'replacement', dead_bridge_identity)
    before = [path.read_bytes() for path in paths]
    state = runtime.owned_process_state
    lstat = Path.lstat
    replaced = False
    target = tmp_path if changed == 'root' else Path(str(paths[0]) + '.lock')

    def notice_replacement(identity):
        nonlocal replaced
        result = state(identity)
        replaced = True
        return result

    def different_identity(path, *args, **kwargs):
        info = lstat(path, *args, **kwargs)
        if replaced and path == target:
            fields = list(info)
            fields[1] += 1
            from types import SimpleNamespace
            values = {name: getattr(info, name) for name in dir(info) if name.startswith('st_')}
            values['st_ino'] = fields[1]
            return SimpleNamespace(**values)
        return info

    monkeypatch.setattr(runtime, 'owned_process_state', notice_replacement)
    monkeypatch.setattr(Path, 'lstat', different_identity)
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == []
    assert replaced
    assert [path.read_bytes() for path in paths] == before


def test_ended_session_keeps_its_historical_result_authority(tmp_path, dead_bridge_identity):
    from vnflight.credentials import load_session, session_credentials
    from vnflight.reservations import ReservationAuthority

    binding, paths = seed(tmp_path, 'historical', dead_bridge_identity, rows={'launch': record()})
    authority = ReservationAuthority('current', 'fixture-admin')
    authority.restore_archive_authority(bridge_launch_id=binding.bridge_launch_id,
        game_launch_id='launch', slot_id=1, token_hash=hashlib.sha256(b'fixture-slot').hexdigest())
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == []
    credential = session_credentials(load_session(paths[0]), 'launch')['slot']
    access = authority.authorize('GET', '/1/transaction?bridge_launch_id=historical&game_launch_id=launch',
                                 [('X-Slot-Token', credential.token)])
    assert access.historical and access.bridge_launch_id == 'historical'
    assert all(path.exists() for path in paths)


def test_scan_is_bounded_and_refuses_a_link_below_the_configured_root(tmp_path, dead_bridge_identity):
    bindings = [seed(tmp_path, 'old-' + str(i), dead_bridge_identity)[0] for i in range(3)]
    assert len(runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current'), max_checks=1)) == 1
    assert sum(operator_session_path(tmp_path, binding).exists() for binding in bindings) == 2
    endpoint = operator_session_path(tmp_path, bindings[0]).parent
    moved = tmp_path / 'protected-endpoint'
    endpoint.rename(moved)
    if os.name == 'nt':
        subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(endpoint), str(moved)],
                       check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        endpoint.symlink_to(moved, target_is_directory=True)
    try:
        before = {path.name: path.read_bytes() for path in moved.glob('*.json')}
        assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == []
        assert {path.name: path.read_bytes() for path in moved.glob('*.json')} == before
    finally:
        if os.name == 'nt':
            endpoint.rmdir()
        else:
            endpoint.unlink()


def test_bounded_scans_eventually_reach_older_eligible_sessions(tmp_path, dead_bridge_identity):
    _, eligible = seed(tmp_path, 'old-eligible', dead_bridge_identity)
    os.utime(eligible[2], (1, 1))
    retained = []
    for index in range(10):
        _, paths = seed(tmp_path, 'unverified-' + str(index), None)
        retained.extend(paths)
    current = CredentialBinding(URL, 'current')
    removed = []
    for _ in range(12):
        batch = runtime.prune_operator_sessions(tmp_path, current, max_checks=1)
        assert len(batch) <= 1
        removed.extend(batch)
        if removed:
            break
    assert removed == ['old-eligible']
    assert not any(path.exists() for path in eligible)
    assert all(path.exists() for path in retained)


@pytest.mark.parametrize('guard', ['busy', 'malformed', 'hardlink', 'directory'])
def test_scan_preserves_credentials_when_its_cursor_is_unavailable(tmp_path, dead_bridge_identity, guard):
    _, paths = seed(tmp_path, 'eligible', dead_bridge_identity)
    cursor = paths[0].parent / '.session-retirement.json'
    current = CredentialBinding(URL, 'current')
    before = [path.read_bytes() for path in paths]
    if guard == 'busy':
        with session_lock(cursor):
            assert runtime.prune_operator_sessions(tmp_path, current) == []
    else:
        if guard == 'malformed':
            cursor.write_text('{invalid', encoding='utf-8')
        elif guard == 'hardlink':
            target = tmp_path / 'keep-cursor'
            target.write_bytes(b'foreign')
            os.link(target, cursor)
        else:
            cursor.mkdir()
        assert runtime.prune_operator_sessions(tmp_path, current) == []
    assert [path.read_bytes() for path in paths] == before
    if guard == 'hardlink':
        assert target.read_bytes() == b'foreign'


def test_cursor_write_failure_does_not_hide_completed_retirement(tmp_path, dead_bridge_identity, monkeypatch):
    _, paths = seed(tmp_path, 'retired', dead_bridge_identity)
    write = runtime.write_private_document

    def storage_full(path, document, **kwargs):
        if Path(path).name == '.session-retirement.json':
            raise OSError('injected full disk')
        return write(path, document, **kwargs)

    monkeypatch.setattr(runtime, 'write_private_document', storage_full)
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == ['retired']
    assert not any(path.exists() for path in paths)


def test_stopping_owned_operator_bridge_keeps_identity_for_retirement(tmp_path, dead_bridge_identity, monkeypatch):
    binding, paths = seed(tmp_path, 'stopped', dead_bridge_identity)
    selected = runtime.SessionRuntime(paths[0], json.loads(paths[0].read_text()), 'operator', None, tmp_path)
    monkeypatch.setattr(runtime, 'probe_bridge', lambda _: None)
    runtime.stop_session_bridge(selected)
    assert paths[2].exists()
    assert runtime.prune_operator_sessions(tmp_path, CredentialBinding(URL, 'current')) == [binding.bridge_launch_id]
