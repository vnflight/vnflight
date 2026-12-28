"""Real OS locks: independent slots, gated unlinking, and crash leftovers."""
import contextlib
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from vnflight import lib
from vnflight.lib import ClientState


URL = 'http://127.0.0.1:9500'


def lock_paths(directory, slot):
    key = hashlib.sha256(URL.encode()).hexdigest()[:24]
    scope = hashlib.sha256((URL + '/' + slot).encode()).hexdigest()
    return directory / ('cli-' + key + '.lock'), directory / ('cli-' + key + '-slot-' + scope + '.lock')


def slot_files(directory):
    return sorted(directory.glob('cli-*-slot-*.lock'))


@contextlib.contextmanager
def owned_holder(directory, slot):
    ready = directory / 'ready'
    script = '''
import sys
from pathlib import Path
from vnflight.lib import ClientState
with ClientState(sys.argv[1]).invocation(sys.argv[2], slot=sys.argv[3]):
    Path(sys.argv[4]).touch()
    sys.stdin.readline()
'''
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
    proc = subprocess.Popen([sys.executable, '-B', '-c', script, str(directory), URL, slot, str(ready)],
                            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding='utf-8', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        deadline = time.monotonic() + 20
        while not ready.exists():
            assert proc.poll() is None, proc.communicate()
            assert time.monotonic() < deadline, 'owned lock holder did not start'
            time.sleep(.01)
        yield proc
    finally:
        if proc.poll() is None:
            try:
                out, err = proc.communicate('\n', timeout=15)
                assert proc.returncode == 0, out + err
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
                raise
        else:
            proc.communicate()


def test_hash_stripe_collision_does_not_lock_an_unrelated_slot(tmp_path):
    assert hashlib.sha256((URL + '/18').encode()).hexdigest()[:2] == hashlib.sha256((URL + '/28').encode()).hexdigest()[:2]
    with ClientState(str(tmp_path)).invocation(URL, slot='18'):
        with ClientState(str(tmp_path)).invocation(URL, slot='28', timeout=0):
            assert len(slot_files(tmp_path)) == 2
            with pytest.raises(RuntimeError, match='Another CLI'):
                with ClientState(str(tmp_path)).invocation(URL, slot='/18/', timeout=0):
                    pytest.fail('same slot acquired twice')
    assert not slot_files(tmp_path)


def test_lock_files_do_not_accumulate_with_completed_slots(tmp_path):
    for index in range(1000):
        with ClientState(str(tmp_path)).invocation(URL, slot=str(index)):
            assert len(slot_files(tmp_path)) == 1
    assert not slot_files(tmp_path)
    assert len(list(tmp_path.glob('cli-*.lock'))) == 1  # The admission lock persists.


def test_cross_process_exclusion_and_independence(tmp_path):
    with owned_holder(tmp_path, '18'):
        with pytest.raises(RuntimeError, match='Another CLI'):
            with ClientState(str(tmp_path)).invocation(URL, slot='18', timeout=0):
                pytest.fail('another process admitted to the same slot')
        with ClientState(str(tmp_path)).invocation(URL, slot='28', timeout=0):
            assert len(slot_files(tmp_path)) == 2
        assert len(slot_files(tmp_path)) == 1
        with pytest.raises(RuntimeError, match='Another CLI'):
            with ClientState(str(tmp_path)).invocation(URL, timeout=0):
                pytest.fail('global operation passed a live slot')
    assert not slot_files(tmp_path)
    with ClientState(str(tmp_path)).invocation(URL, timeout=0):
        pass


def test_crashed_slot_file_is_reclaimed_without_a_pid_guess(tmp_path):
    with owned_holder(tmp_path, '18') as proc:
        proc.kill()  # Only the subprocess this fixture spawned.
        proc.communicate(timeout=10)
        assert slot_files(tmp_path)
    with ClientState(str(tmp_path)).invocation(URL, slot='28'):
        assert slot_files(tmp_path) == [lock_paths(tmp_path, '28')[1]]
    assert not slot_files(tmp_path)


def test_cleanup_does_not_wait_for_another_admission_holder(tmp_path, monkeypatch):
    gate, slot = lock_paths(tmp_path, '18')
    fd = None
    try:
        with monkeypatch.context() as patch:
            with ClientState(str(tmp_path)).invocation(URL, slot='18'):
                fd, _ = lib._acquire_launch_lockfile(gate, 0, timeout=0)
                assert fd is not None
                # Closing an invocation may leave a file for the next admission,
                # but must not wait while another admission owns the gate.
                patch.setattr(lib.time, 'sleep', lambda _: pytest.fail('cleanup waited for admission'))
        assert slot.exists()
    finally:
        lib._release_launch_lockfile(fd, gate)
    with ClientState(str(tmp_path)).invocation(URL, slot='28'):
        assert not slot.exists()
    assert not slot_files(tmp_path)


def test_empty_locked_slot_is_busy_instead_of_writing_through_the_lock(tmp_path):
    _, path = lock_paths(tmp_path, '18')
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        assert lib._try_launch_file_lock(fd)
        with pytest.raises(RuntimeError, match='Another CLI'):
            with ClientState(str(tmp_path)).invocation(URL, slot='18', timeout=0):
                pytest.fail('empty but owned slot was admitted')
        assert path.stat().st_size == 0
    finally:
        lib._release_launch_lockfile(fd, path)
    with ClientState(str(tmp_path)).invocation(URL, slot='18', timeout=0):
        pass
    assert not path.exists()


@pytest.mark.parametrize('shape', ['hardlink', 'directory', 'contents', 'other_bridge', 'unknown_name'])
def test_idle_cleanup_keeps_unowned_or_unrecognized_files(tmp_path, shape):
    _, path = lock_paths(tmp_path, '99')
    sentinel = tmp_path / 'sentinel'
    sentinel.write_bytes(b'\0')
    if shape == 'hardlink':
        os.link(sentinel, path)
    elif shape == 'directory':
        path.mkdir()
        (path / 'keep').write_bytes(b'keep')
    elif shape == 'contents':
        path.write_bytes(b'not a lock marker')
    elif shape == 'other_bridge':
        path = path.with_name(path.name.replace('cli-', 'cli-foreign-', 1))
        path.write_bytes(b'\0')
    else:
        path = path.with_name(path.name.split('-slot-')[0] + '-slot-unknown.lock')
        path.write_bytes(b'\0')
    before = path.stat()
    with ClientState(str(tmp_path)).invocation(URL, slot='18'):
        assert path.exists()
    assert path.stat().st_ino == before.st_ino
    assert sentinel.read_bytes() == b'\0'
    if path.is_file():
        assert path.read_bytes() == (b'not a lock marker' if shape == 'contents' else b'\0')


def test_cleanup_never_removes_a_replacement_lock_file(tmp_path, monkeypatch):
    _, path = lock_paths(tmp_path, '18')
    release = lib._release_launch_lockfile
    replaced = False
    slot_releases = 0

    def replace_after_close(fd, target):
        nonlocal replaced, slot_releases
        release(fd, target)
        if target == path:
            slot_releases += 1
            if slot_releases == 2:  # Between the sweep's identity check and unlink.
                replaced = True
                previous = path.stat()
                path.rename(tmp_path / 'original-lock')
                path.write_bytes(b'\0')
                os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))

    from vnflight import client_state
    with ClientState(str(tmp_path)).invocation(URL, slot='18'):
        monkeypatch.setattr(client_state, '_release_launch_lockfile', replace_after_close)
    assert replaced
    assert path.read_bytes() == b'\0'
    assert path.stat().st_ino != (tmp_path / 'original-lock').stat().st_ino


def test_every_slot_unlink_holds_admission(tmp_path, monkeypatch):
    gate, abandoned = lock_paths(tmp_path, '99')
    abandoned.write_bytes(b'\0')
    removed = []
    unlink = Path.unlink

    def require_admission(path, *args, **kwargs):
        if path.parent == tmp_path and '-slot-' in path.name:
            fd = os.open(gate, os.O_RDWR)
            try:
                assert not lib._try_launch_file_lock(fd), 'slot unlinked without admission'
            finally:
                os.close(fd)
            removed.append(path)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', require_admission)
    with ClientState(str(tmp_path)).invocation(URL, slot='18'):
        assert not abandoned.exists()
    assert removed == [abandoned, lock_paths(tmp_path, '18')[1]]


def test_interrupted_admission_release_never_unlinks_without_a_new_gate(tmp_path, monkeypatch):
    gate, slot = lock_paths(tmp_path, '18')
    release = lib._release_launch_lockfile
    unlink = Path.unlink
    interrupted = False

    def interrupt_after_release(fd, target):
        nonlocal interrupted
        release(fd, target)
        if target == gate and not interrupted:
            interrupted = True
            raise RuntimeError('injected interruption after releasing admission')

    def require_admission(path, *args, **kwargs):
        if path == slot:
            fd = os.open(gate, os.O_RDWR)
            try:
                assert not lib._try_launch_file_lock(fd), 'interrupted cleanup lost admission'
            finally:
                os.close(fd)
        return unlink(path, *args, **kwargs)

    from vnflight import client_state
    monkeypatch.setattr(client_state, '_release_launch_lockfile', interrupt_after_release)
    monkeypatch.setattr(Path, 'unlink', require_admission)
    with pytest.raises(RuntimeError, match='injected interruption'):
        with ClientState(str(tmp_path)).invocation(URL, slot='18'):
            pytest.fail('an interrupted admission entered the operation')
    assert not slot.exists()


def test_unreadable_lock_marker_is_retained(tmp_path, monkeypatch):
    _, path = lock_paths(tmp_path, '18')
    with ClientState(str(tmp_path)).invocation(URL, slot='18'):
        def unavailable(*args):
            raise OSError('injected marker read failure')
        monkeypatch.setattr(lib.os, 'read', unavailable)
    assert path.read_bytes() == b'\0'


def test_cleanup_scan_error_does_not_erase_an_operation_result(tmp_path, monkeypatch):
    _, path = lock_paths(tmp_path, '18')
    with ClientState(str(tmp_path)).invocation(URL, slot='18'):
        def unavailable(*args):
            raise OSError('injected directory listing failure')
        monkeypatch.setattr(Path, 'glob', unavailable)
    assert path.read_bytes() == b'\0'


def test_idle_cleanup_does_not_follow_a_directory_alias(tmp_path):
    _, alias = lock_paths(tmp_path, '99')
    target = tmp_path / 'protected'
    target.mkdir()
    sentinel = target / 'keep'
    sentinel.write_bytes(b'keep')
    if os.name == 'nt':
        subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(alias), str(target)],
                       check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        alias.symlink_to(target, target_is_directory=True)
    try:
        with ClientState(str(tmp_path)).invocation(URL, slot='18'):
            assert alias.exists()
        assert sentinel.read_bytes() == b'keep'
    finally:
        if os.name == 'nt':
            alias.rmdir()
        else:
            alias.unlink()


def test_data_root_aliases_share_the_same_admission_and_slot_lock(tmp_path):
    root = tmp_path / 'storage'
    root.mkdir()
    alias = tmp_path / 'alias'
    if os.name == 'nt':
        subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(alias), str(root)],
                       check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        alias.symlink_to(root, target_is_directory=True)
    try:
        with ClientState(str(root)).invocation(URL, slot='18'):
            with pytest.raises(RuntimeError, match='Another CLI'):
                with ClientState(str(alias)).invocation(URL, slot='18', timeout=0):
                    pytest.fail('alias bypassed the slot lock')
            with ClientState(str(alias)).invocation(URL, slot='28', timeout=0):
                pass
        assert not slot_files(root)
    finally:
        if os.name == 'nt':
            alias.rmdir()
        else:
            alias.unlink()


def test_repeated_cross_process_handoffs_never_overlap(tmp_path):
    script = '''
import os, sys
from pathlib import Path
from vnflight.lib import ClientState
root = Path(sys.argv[1])
for _ in range(30):
    with ClientState(str(root)).invocation(sys.argv[2], slot='18', timeout=20):
        fd = os.open(root / 'in-critical-section', os.O_CREAT | os.O_EXCL | os.O_RDWR)
        os.close(fd)
        (root / 'in-critical-section').unlink()
'''
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
    processes = []
    try:
        for _ in range(4):
            processes.append(subprocess.Popen([sys.executable, '-B', '-c', script, str(tmp_path), URL],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)))
        for proc in processes:
            out, err = proc.communicate(timeout=40)
            assert proc.returncode == 0, out + err
        assert not slot_files(tmp_path)
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
