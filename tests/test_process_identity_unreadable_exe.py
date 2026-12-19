"""Linux identity when /proc/<pid>/exe is denied (another user namespace).

A simulated procfs: the stat and boot files are readable, the exe link
raises EACCES as it does across bubblewrap user namespaces. No real
process is ever signalled.
"""
import os
import types

import pytest

from vnflight import launch_execution as execution
from vnflight import process_ownership as ownership
from vnflight.credentials import CredentialError
from test_launch_execution import LaunchSession

PID, TICKS, BOOT, BTIME = 24680, 5000, 'owned-boot', 1000


class FakeProc:
    def __init__(self):
        self.files = {}
        self.killed = []
        self.start(TICKS)

    def start(self, ticks):
        fields = ['S'] + ['0'] * 18 + [str(ticks)] + ['0'] * 10
        self.files['/proc/{}/stat'.format(PID)] = '{} (renpy) {}'.format(PID, ' '.join(fields))

    def exit(self):
        self.files.pop('/proc/{}/stat'.format(PID), None)


@pytest.fixture
def proc(monkeypatch):
    fake = FakeProc()
    fake.files['/proc/stat'] = 'cpu 0\nbtime {}\n'.format(BTIME)
    fake.files['/proc/sys/kernel/random/boot_id'] = BOOT + '\n'

    class FakePath:
        def __init__(self, path):
            self.path = str(path).replace('\\', '/')

        def is_dir(self):
            return self.path == '/proc'

        def read_text(self, errors=None):
            try:
                return fake.files[self.path]
            except KeyError:
                raise FileNotFoundError(self.path) from None

        def stat(self):
            if '/proc/{}/stat'.format(PID) not in fake.files:
                raise FileNotFoundError(self.path)
            return types.SimpleNamespace(st_uid=1000)

    def readlink(path):
        if '/proc/{}/stat'.format(PID) not in fake.files:
            raise FileNotFoundError(path)
        raise PermissionError(13, 'Permission denied', path)

    def kill(pid, sig):
        assert pid == PID
        fake.killed.append(sig)
        fake.exit()

    fake_os = types.SimpleNamespace(name='posix', readlink=readlink, kill=kill,
                                    sysconf=lambda name: 100, getpid=os.getpid, path=os.path)
    monkeypatch.setattr(ownership, 'os', fake_os)
    monkeypatch.setattr(ownership, 'Path', FakePath)
    monkeypatch.setattr(ownership, 'signal', types.SimpleNamespace(SIGTERM=15, SIGKILL=9))
    return fake


def test_capture_succeeds_without_a_readable_executable(proc):
    owned, lifetime = ownership.capture_registered_process(PID)
    assert owned == dict(pid=PID, created_at=BTIME + TICKS / 100, executable=None,
                         linux_start_ticks=TICKS, linux_uid=1000, linux_boot_id=BOOT)
    assert lifetime == dict(pid=PID, platform='linux', birth=TICKS, boot=BOOT)
    assert ownership._valid_owned_record(owned, persisted=True)
    assert ownership.owned_process_state(owned) == 'alive'


def test_a_record_without_executable_needs_the_linux_identity():
    windows = dict(pid=PID, created_at=1.0, executable=None)
    assert not ownership._valid_owned_record(windows)
    assert not ownership._valid_owned_record(windows, persisted=True)
    linux = dict(windows, linux_start_ticks=TICKS, linux_boot_id=BOOT, linux_uid=1000)
    assert ownership._valid_owned_record(linux)
    assert not ownership._valid_owned_record(dict(linux, executable=''), persisted=True)


def test_registration_of_the_captured_launcher_is_adopted(proc, tmp_path, monkeypatch):
    launcher = dict(pid=PID, created_at=BTIME + TICKS / 100, executable='/sdk/renpy.sh',
                    linux_start_ticks=TICKS, linux_boot_id=BOOT, linux_uid=1000)
    registered, _ = ownership.capture_registered_process(PID)
    session = LaunchSession(tmp_path / 'session.json', 'one')
    session.document['reservations']['one']['process'] = launcher
    monkeypatch.setattr(execution, 'owned_process_state', ownership.owned_process_state)
    status = dict(game_pid=PID, game_process=registered, registered_at=BTIME + TICKS / 100 + 5,
                  process_verified=True)
    assert execution.registered_plan_process(session, 'one', status) == (registered, 'alive')


@pytest.mark.parametrize('executable', [None, '/elsewhere/other-program'])
def test_verified_registration_is_adopted_with_or_without_executable(tmp_path, monkeypatch, executable):
    launcher = dict(pid=PID, created_at=100.0, executable='/sdk/renpy.sh',
                    linux_start_ticks=TICKS, linux_boot_id=BOOT, linux_uid=1000)
    registered = dict(launcher, executable=executable, linux_start_ticks=TICKS + 1)
    session = LaunchSession(tmp_path / 'session.json', 'one')
    session.document['reservations']['one']['process'] = launcher
    monkeypatch.setattr(execution, 'owned_process_state', lambda record: 'alive')
    status = dict(game_pid=PID, game_process=registered, registered_at=1000, process_verified=True)
    assert execution.registered_plan_process(session, 'one', status) == (registered, 'alive')
    for verified in (None, False):
        with pytest.raises(CredentialError, match='no process adopted'):
            execution.registered_plan_process(session, 'one', dict(status, process_verified=verified))


def test_stop_signals_the_owned_process(proc):
    owned, _ = ownership.capture_registered_process(PID)
    assert ownership.terminate_owned_process(owned) is True
    assert proc.killed == [15]


def test_stop_never_signals_a_reused_pid(proc):
    owned, _ = ownership.capture_registered_process(PID)
    proc.start(TICKS - 1)  # Not this incarnation: identity mismatch.
    assert ownership.terminate_owned_process(owned) is False
    proc.start(TICKS + 1)  # A successor: the owned process is gone.
    assert ownership.terminate_owned_process(owned) is True
    assert proc.killed == []
