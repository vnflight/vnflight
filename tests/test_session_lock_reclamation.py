"""Lock retirement excludes both live owners and writers waiting to be admitted."""
import contextlib
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from vnflight import credentials as credentials, session_runtime as runtime
from test_operator_session_retention import dead_bridge_identity, seed, URL


def marker(path):
    return Path(str(path) + '.lock')


def test_idle_marker_retires_but_admission_is_stable(tmp_path):
    path = tmp_path / 'gone.json'
    for _ in range(3):
        with credentials.session_lock(path):
            assert not credentials.prune_session_lock(path)
        assert credentials.prune_session_lock(path)
        assert not marker(path).exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ['.credential-admission.lock']


@pytest.mark.parametrize('kind', ['document', 'empty', 'foreign', 'directory', 'hardlink'])
def test_unverified_or_live_lock_files_stay(tmp_path, kind):
    path = tmp_path / 'keep.json'
    with credentials.session_lock(path):
        pass
    target = marker(path)
    if kind == 'document':
        path.write_text('a live document')
    elif kind == 'empty':
        target.write_bytes(b'')
    elif kind == 'foreign':
        target.write_bytes(b'foreign marker')
    elif kind == 'directory':
        target.unlink()
        target.mkdir()
    elif kind == 'hardlink':
        os.link(target, tmp_path / 'other.lock')
    before = target.read_bytes() if target.is_file() else None
    assert credentials.prune_session_lock(path) is False
    assert target.exists()
    if before is not None:
        assert target.read_bytes() == before


def test_retirement_unlinks_only_while_it_owns_admission(tmp_path, monkeypatch):
    path = tmp_path / 'gone.json'
    with credentials.session_lock(path):
        pass
    native_unlink = Path.unlink
    observed = []
    def checked_unlink(target, *args, **kwargs):
        if target == marker(path):
            with pytest.raises(credentials.SessionLockTimeout):
                with credentials._session_file_lock(tmp_path / '.credential-admission', 0):
                    pytest.fail('retirement does not own admission')
            observed.append(True)
        return native_unlink(target, *args, **kwargs)
    monkeypatch.setattr(Path, 'unlink', checked_unlink)
    assert credentials.prune_session_lock(path)
    assert observed == [True]


def test_mutation_opens_its_lock_only_under_admission(tmp_path, monkeypatch):
    path = tmp_path / 'new.json'
    native_open = os.open
    observed = []
    def checked_open(target, *args, **kwargs):
        if Path(target) == marker(path):
            with pytest.raises(credentials.SessionLockTimeout):
                with credentials._session_file_lock(tmp_path / '.credential-admission', 0):
                    pytest.fail('writer opens a disposable inode outside admission')
            observed.append(True)
        return native_open(target, *args, **kwargs)
    monkeypatch.setattr(os, 'open', checked_open)
    with credentials.session_lock(path):
        pass
    assert observed == [True]


def test_lock_only_families_are_reclaimed_after_interrupted_retirement(tmp_path, dead_bridge_identity):
    _, paths = seed(tmp_path, 'interrupted', dead_bridge_identity)
    for path in paths:
        path.unlink()
    assert all(marker(path).exists() for path in paths)
    assert runtime.prune_operator_sessions(tmp_path, credentials.CredentialBinding(URL, 'current')) == []
    assert not any(marker(path).exists() for path in paths)


def test_waiting_process_reopens_after_retirement(tmp_path):
    path = tmp_path / 'session.json'
    ready = tmp_path / 'attempted'
    release = tmp_path / 'retry'
    script = '''
import sys, time
from pathlib import Path
from vnflight import credentials as c
path, ready, release = map(Path, sys.argv[1:])
native_sleep = c.time.sleep
attempts = 0
def pause(seconds):
    global attempts
    attempts += 1
    ready.write_text(str(attempts))
    deadline = time.monotonic() + 15
    while not release.exists():
        if time.monotonic() > deadline:
            raise RuntimeError('fixture did not release waiting writer')
        native_sleep(.01)
    native_sleep(min(seconds, .01))
c.time.sleep = pause
with c.session_lock(path):
    path.write_text('writer acquired the current inode')
'''
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
    process = None
    try:
        with credentials.session_lock(path):
            process = subprocess.Popen([sys.executable, '-B', '-c', script, str(path), str(ready), str(release)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            deadline = time.monotonic() + 15
            while not ready.exists():
                assert process.poll() is None, process.communicate()
                assert time.monotonic() < deadline
                time.sleep(.01)
        assert credentials.prune_session_lock(path)
        # Occupy the replacement inode before letting the waiting writer retry.
        with credentials.session_lock(path):
            release.touch()
            deadline = time.monotonic() + 15
            while True:
                assert process.poll() is None, process.communicate()
                assert time.monotonic() < deadline
                if ready.read_text().strip() not in ('', '1'):
                    break
                time.sleep(.01)
            assert not path.exists()
        output, errors = process.communicate(timeout=15)
        assert process.returncode == 0, (output, errors)
        assert path.read_text() == 'writer acquired the current inode'
        assert not credentials.prune_session_lock(path)
    finally:
        release.touch()
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.communicate()


def test_interrupted_admission_release_does_not_leak_the_session_lock(tmp_path, monkeypatch):
    path = tmp_path / 'session.json'
    original = credentials._session_file_lock
    @contextlib.contextmanager
    def interrupt(target, *args, **kwargs):
        with original(target, *args, **kwargs) as descriptor:
            yield descriptor
        if Path(target).name == '.credential-admission':
            raise KeyboardInterrupt('injected after acquisition')
    with monkeypatch.context() as patch:
        patch.setattr(credentials, '_session_file_lock', interrupt)
        with pytest.raises(KeyboardInterrupt):
            with credentials.session_lock(path):
                pytest.fail('admission failed before entering operation')
    with credentials.session_lock(path, timeout=0):
        pass


def test_replaced_lock_is_not_removed(tmp_path, monkeypatch):
    path = tmp_path / 'missing.json'
    with credentials.session_lock(path):
        pass
    original = credentials._session_file_lock
    @contextlib.contextmanager
    def replace_on_close(target, *args, **kwargs):
        with original(target, *args, **kwargs) as descriptor:
            yield descriptor
        if Path(target) == path:
            replacement = tmp_path / 'replacement'
            replacement.write_bytes(b'0')
            os.replace(replacement, marker(path))
    monkeypatch.setattr(credentials, '_session_file_lock', replace_on_close)
    assert not credentials.prune_session_lock(path)
    assert marker(path).read_bytes() == b'0'


def test_linked_admission_file_never_authorizes_a_writer(tmp_path):
    protected = tmp_path / 'protected'
    protected.write_bytes(b'foreign')
    os.link(protected, tmp_path / '.credential-admission.lock')
    with pytest.raises(credentials.CredentialError):
        with credentials.session_lock(tmp_path / 'new.json'):
            pytest.fail('unverified coordination file admitted a writer')
    assert protected.read_bytes() == b'foreign'
    assert not marker(tmp_path / 'new.json').exists()


def test_reserved_coordination_path_is_refused_without_waiting(tmp_path):
    with pytest.raises(credentials.CredentialError, match='Reserved'):
        with credentials.session_lock(tmp_path / '.credential-admission', timeout=0):
            pytest.fail('coordination file became a session')
