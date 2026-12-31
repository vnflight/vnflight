"""A bounded Windows argv census never grants authority to a reused PID."""
import json
import os
import subprocess

import pytest

from vnflight import process_ownership as ownership

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows native census')


@pytest.fixture
def census(tmp_path, monkeypatch):
    executable = tmp_path/'runtime/python.exe'
    executable.parent.mkdir()
    executable.touch()
    project = tmp_path/'game/start.py'
    identity = dict(pid=12345, created_at=100.0, executable=str(executable))
    rows = [dict(identity, name='python.exe', parent_pid=90)]
    calls = []
    commands = {identity['pid']: '"{}" "{}"'.format(executable, project)}
    monkeypatch.setattr(ownership, '_windows_process_rows', lambda: iter(rows))
    monkeypatch.setattr(ownership, 'read_owned_process', lambda pid: dict(identity))
    def query(pids):
        calls.append(pids)
        return dict(commands)
    monkeypatch.setattr(ownership, '_windows_command_lines', query)
    def state():
        return ownership.runtime_process_state([executable.parent], str(project))
    return dict(identity=identity, rows=rows, commands=commands, calls=calls,
                state=state, root=executable.parent, project=project)


def test_all_candidate_arguments_share_one_query(census, monkeypatch):
    identities = {}
    census['rows'].clear()
    for pid in range(100, 154):
        record = dict(census['identity'], pid=pid)
        identities[pid] = record
        census['rows'].append(dict(record, name='python.exe', parent_pid=90))
        census['commands'][pid] = '"{}" other.py'.format(record['executable'])
    monkeypatch.setattr(ownership, 'read_owned_process', lambda pid: identities[pid])
    assert census['state']() == 'dead'
    assert census['calls'] == [list(range(100, 154))]


@pytest.mark.parametrize('change', ['missing', 'denied', 'reused', 'changed_executable', 'malformed_argv'])
def test_incomplete_or_reused_live_row_stays_unknown(census, monkeypatch, change):
    if change == 'missing':
        census['commands'].clear()
    elif change == 'denied':
        def denied(pid):
            raise PermissionError('native identity unavailable')
        monkeypatch.setattr(ownership, 'read_owned_process', denied)
    elif change == 'reused':
        monkeypatch.setattr(ownership, 'read_owned_process',
            lambda pid: dict(census['identity'], created_at=101.0))
    elif change == 'changed_executable':
        monkeypatch.setattr(ownership, 'read_owned_process',
            lambda pid: dict(census['identity'], executable='C:/other/python.exe'))
    else:
        census['commands'][12345] = '"unfinished'
    assert census['state']() == 'unknown'


@pytest.mark.parametrize('query_fails', [False, True])
def test_only_native_exit_proof_discards_a_missing_cim_row(census, monkeypatch, query_fails):
    census['commands'].clear()
    if query_fails:
        def timeout(pids):
            raise subprocess.TimeoutExpired('census', 15)
        monkeypatch.setattr(ownership, '_windows_command_lines', timeout)
    assert census['state']() == 'unknown'
    def exited(pid):
        raise ProcessLookupError(pid)
    monkeypatch.setattr(ownership, 'read_owned_process', exited)
    assert census['state']() == 'dead'


def test_proven_live_candidate_wins_over_unknown_rows(census, monkeypatch):
    census['rows'].insert(0, dict(census['identity'], pid=12344))
    monkeypatch.setattr(ownership, 'read_owned_process',
        lambda pid: dict(census['identity'], pid=pid))
    assert census['state']() == 'alive'


def test_unreadable_native_identity_is_not_ignored(census):
    census['rows'][:] = [dict(pid=12345, name='python.exe')]
    assert census['state']() == 'unknown'
    assert census['calls'] == []


def test_no_argv_query_for_unscoped_or_empty_runtime(census):
    assert ownership.runtime_process_state([census['root']]) == 'alive'
    census['rows'].clear()
    assert census['state']() == 'dead'
    assert census['calls'] == []


@pytest.mark.parametrize('payload, expected', [
    ('', {}), ('[]', {}),
    (json.dumps(dict(ProcessId=10, CommandLine='python đường.py')), {10: 'python đường.py'}),
    (json.dumps([dict(ProcessId=10, CommandLine=None), dict(ProcessId=11, CommandLine='python 日本.py')]),
     {10: None, 11: 'python 日本.py'}),
])
def test_batch_decoder_and_bounded_single_subprocess(monkeypatch, payload, expected):
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return payload
    monkeypatch.setattr(ownership.subprocess, 'check_output', run)
    assert ownership._windows_command_lines([10, 11]) == expected
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert 'ProcessId = 10 OR ProcessId = 11' in argv[-1]
    assert kwargs['timeout'] == 15
    assert kwargs['encoding'] == 'utf-8'
    assert kwargs['creationflags'] == subprocess.CREATE_NO_WINDOW


@pytest.mark.parametrize('payload', ['null', 'true', '{', '{}',
    '[{"ProcessId":10,"CommandLine":"x"},{"ProcessId":10,"CommandLine":"y"}]',
    '[{"ProcessId":99,"CommandLine":"x"}]', '[{"ProcessId":10,"CommandLine":12}]'])
def test_batch_decoder_refuses_unbound_or_malformed_rows(monkeypatch, payload):
    monkeypatch.setattr(ownership.subprocess, 'check_output', lambda *a, **kw: payload)
    with pytest.raises(ValueError):
        ownership._windows_command_lines([10])


@pytest.mark.parametrize('target', ['source', 'built'])
@pytest.mark.parametrize('born', [95.0, 100.5, 101.5], ids=['stable', 'reused-during-walk', 'reused-after-walk'])
def test_toolhelp_snapshot_cutoff_rejects_pid_reused_during_walk(monkeypatch, target, born):
    import ctypes
    from pathlib import Path
    import runpy
    from types import SimpleNamespace
    from unittest.mock import Mock

    epoch = 11644473600
    if target == 'source':
        capture = ownership.capture_launched_children
    else:
        built_path = Path(__file__).resolve().parents[1] / 'dist' / 'vnflight.py'
        capture = runpy.run_path(str(built_path))['capture_launched_children']
    ns = capture.__globals__
    now = [100.0]
    kernel = Mock()

    def snapshot(*_args):
        now[0] = 100.1
        return 123

    def first(_handle, out):
        now[0] = 101.0
        out._obj.pid, out._obj.parent, out._obj.name = 101, 100, 'engine.exe'
        return True

    def identity(pid):
        assert pid == 101
        now[0] = 102.0
        return dict(pid=101, created_at=epoch + born, executable=r'C:\test\engine.exe')

    kernel.CreateToolhelp32Snapshot.side_effect = snapshot
    kernel.Process32FirstW.side_effect = first
    kernel.Process32NextW.return_value = False
    proxy = SimpleNamespace(**dict(vars(ctypes), WinDLL=lambda *a, **k: kernel, get_last_error=lambda: 18))
    monkeypatch.setitem(ns, 'ctypes', proxy)
    monkeypatch.setitem(ns, '_WIN32_OWNERSHIP_KERNEL', None)
    monkeypatch.setitem(ns, 'time', SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setitem(ns, 'read_owned_process', identity)
    monkeypatch.setitem(ns, 'owned_process_state', lambda _rec: 'alive')
    root = dict(pid=100, created_at=epoch + 90.0, executable=r'C:\test\launcher.exe')
    found = capture(root, handle_held=True)
    assert [row['pid'] for row in found] == ([101] if born == 95.0 else [])


@pytest.mark.parametrize('failure', ['identity_query', 'terminate'])
@pytest.mark.parametrize('exit_signal', ['exited', 'timeout', 'failed'])
def test_stop_waits_for_exact_exit_after_query_or_signal_refusal(monkeypatch, failure, exit_signal):
    from contextlib import contextmanager
    import sys

    child = subprocess.Popen(
        [sys.executable, '-c', 'import sys; sys.stdin.buffer.readline()'],
        stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        record = ownership.read_owned_process(child.pid)
        original = ownership._owned_windows_handle
        waits = []
        signal_calls = []
        opened = []

        class ExitInterval:
            def __init__(self, kernel):
                self.kernel = kernel

                def query(*args):
                    return False

                def terminate(*args):
                    signal_calls.append(args)
                    assert failure == 'terminate', 'Uncertain identity must never receive a signal'
                    return False

                def wait(held, timeout):
                    if timeout:
                        waits.append(timeout)
                        assert 0 < timeout <= ownership._STOP_EXIT_WAIT_MS
                        if exit_signal == 'timeout':
                            return 258
                        if exit_signal == 'failed':
                            return 0xFFFFFFFF
                        child.stdin.write(b'\n')
                        child.stdin.flush()
                    return kernel.WaitForSingleObject(held, timeout)

                if failure == 'identity_query':
                    self.QueryFullProcessImageNameW = query
                self.TerminateProcess = terminate
                self.WaitForSingleObject = wait

            def __getattr__(self, name):
                return getattr(self.kernel, name)

        @contextmanager
        def handle(pid, terminate=False):
            opened.append(pid)
            with original(pid, terminate=terminate) as (kernel, held):
                yield ExitInterval(kernel), held

        monkeypatch.setattr(ownership, '_owned_windows_handle', handle)
        assert ownership.terminate_owned_process(record) is (exit_signal == 'exited')
        assert len(waits) == 1 and opened == [child.pid]
        assert len(signal_calls) == (1 if failure == 'terminate' else 0)
        if exit_signal == 'exited':
            assert child.wait(timeout=5) == 0
        else:
            assert child.poll() is None
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)
        child.stdin.close()
