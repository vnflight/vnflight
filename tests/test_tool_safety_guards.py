"""Deletion and worker adoption must fail closed when a guard is removed."""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

from optional_tools import needs_tool
try:
    from tools import run_core_tests as runner
except ImportError:  # A tree without the release gate.
    runner = None
from tools.native_differential import desktop, engines
from vnflight import process_ownership as ownership


@pytest.mark.skipif(os.name != 'nt', reason='Windows process census model')
@pytest.mark.parametrize('case', ['spawn', 'child', 'foreign', 'grandchild', 'sibling',
                                  'system', 'reused_spawn', 'reused_child', 'nonmember'])
def test_worker_proof_requires_spawn_authority_and_job_membership(tmp_path, monkeypatch, case):
    records = {pid: dict(pid=pid, created_at=pid + 100, executable=sys.executable)
               for pid in (4, 10, 11, 12, 13, 14)}
    spawned = records[10]
    monkeypatch.setattr(ownership, 'read_owned_process', lambda pid: records[pid])
    monkeypatch.setattr(ownership, '_windows_toolhelp_entries', lambda: [
        dict(pid=pid, parent_pid=parent) for pid, parent in ((11, 10), (12, 11), (13, 9), (14, 99), (4, 0))])
    dead = {'reused_spawn': 10, 'reused_child': 11}.get(case)
    monkeypatch.setattr(ownership, 'owned_process_state',
                        lambda record: 'dead' if record['pid'] == dead else 'alive')
    reported = {'spawn': 10, 'child': 11, 'foreign': 14, 'grandchild': 12,
                'sibling': 13, 'system': 4}.get(case, 11)
    proof = tmp_path / 'desktop.json'
    proof.write_text(json.dumps(dict(expected='private', observed='private', pid=reported)))
    row = dict(output=str(tmp_path / 'run'), desktop={})
    adopted = []
    ledger = NS(spawns=[dict(pid=10, identity=spawned)], add=adopted.append,
                job=NS(proves_member=lambda identity: case != 'nonmember' and identity['pid'] in (10, 11, 12, 13)))
    if case in ('spawn', 'child'):
        engines.accept_worker_desktop(row, ledger, NS(pid=10), NS(name='private'))
        assert adopted == [records[reported]] and row['worker_identity'] == records[reported]
        assert proof.with_suffix('.accepted').read_text() == 'verified'
    else:
        with pytest.raises(ValueError, match='not the owned interpreter'):
            engines.accept_worker_desktop(row, ledger, NS(pid=10), NS(name='private'))
        assert not adopted and 'worker_identity' not in row
        assert not proof.with_suffix('.accepted').exists()


@pytest.mark.parametrize('timeout', ['nan', 'inf', '-inf', '0', '-1'])
def test_worker_deadline_is_finite_before_waiting(tmp_path, monkeypatch, timeout):
    monkeypatch.setenv('VNFLIGHT_NATIVE_DESKTOP', 'owned')
    monkeypatch.setenv('VNFLIGHT_NATIVE_DESKTOP_PROOF', str(tmp_path / 'proof.json'))
    monkeypatch.setenv('VNFLIGHT_NATIVE_WORKER_TIMEOUT', timeout)
    monkeypatch.setattr(desktop, 'current_desktop', lambda: 'owned')
    monkeypatch.setattr(desktop, 'time', NS(monotonic=lambda: 0,
        sleep=lambda _: pytest.fail('invalid deadline reached the wait loop')))
    with pytest.raises(ValueError, match='deadline'):
        desktop.verify_worker_desktop()


def test_worker_budget_is_passed_without_inheriting_another_run(tmp_path, monkeypatch):
    monkeypatch.setenv('VNFLIGHT_NATIVE_WORKER_TIMEOUT', '9999')
    assert engines.worker_environment(tmp_path / 'private', NS(name='owned'), tmp_path / 'proof', 125)[
        'VNFLIGHT_NATIVE_WORKER_TIMEOUT'] == '125'
    assert 'VNFLIGHT_NATIVE_WORKER_TIMEOUT' not in engines.worker_environment(tmp_path / 'shared')


def junction(link, target):
    result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@needs_tool('run_core_tests.py')
@pytest.mark.parametrize('case', ['readonly', 'hardlink', 'writable', 'reparse_file',
                                  'directory', 'outside', 'root_junction',
                                  'nested_junction', 'other_error', 'other_operation'])
def test_readonly_cleanup_never_changes_unowned_or_shared_attributes(tmp_path, monkeypatch, case):
    root = tmp_path / 'vnftest-owned'
    parent = root / 'nested'
    parent.mkdir(parents=True)
    path = (tmp_path if case == 'outside' else parent) / 'object'
    path.write_bytes(b'owned disposable fixture')
    if case == 'hardlink':
        os.link(path, tmp_path / 'outside-hardlink')
    original_lstat = Path.lstat
    original_mode = path.stat().st_mode
    calls = []
    def unlink(target):
        calls.append(Path(target))
    monkeypatch.setattr(runner, 'os', NS(name='nt', unlink=unlink, remove=unlink))
    def info(target):
        observed = original_lstat(target)
        flags = getattr(observed, 'st_file_attributes', 0)
        mode = observed.st_mode
        if target == path:
            flags = 0 if case == 'writable' else stat.FILE_ATTRIBUTE_READONLY
            if case == 'reparse_file':
                flags |= stat.FILE_ATTRIBUTE_REPARSE_POINT
            if case == 'directory':
                mode = stat.S_IFDIR | stat.S_IRUSR
        if ((case == 'root_junction' and target == root)
                or (case == 'nested_junction' and target == parent)):
            flags |= stat.FILE_ATTRIBUTE_REPARSE_POINT
        return NS(st_mode=mode, st_nlink=observed.st_nlink, st_file_attributes=flags)
    monkeypatch.setattr(Path, 'lstat', info)
    changed = []
    monkeypatch.setattr(Path, 'chmod', lambda target, mode: changed.append((target, mode)))
    error = OSError('not a permissions error') if case == 'other_error' else PermissionError('read only')
    operation = lambda target: None
    if case != 'other_operation':
        operation = unlink
    if case == 'readonly':
        runner._remove_readonly_worker_file(root, operation, path, (type(error), error, None))
        assert changed == [(path, original_mode | stat.S_IWUSR)] and calls == [path]
    else:
        with pytest.raises(type(error)) as caught:
            runner._remove_readonly_worker_file(root, operation, path, (type(error), error, None))
        assert caught.value is error and changed == [] and calls == []
    assert path.read_bytes() == b'owned disposable fixture'
    if case == 'hardlink':
        assert (tmp_path / 'outside-hardlink').stat().st_mode == original_mode


@needs_tool('run_core_tests.py')
@pytest.mark.parametrize('case', ['success', 'failed', 'outside_temp', 'wrong_name',
                                  'root_junction', 'nested_junction', 'partial_error'])
def test_temp_cleanup_boundaries_and_failed_runs(tmp_path, monkeypatch, case):
    if 'junction' in case and os.name != 'nt':
        pytest.skip('Windows junction semantics')
    temporary = tmp_path / 'temp'
    temporary.mkdir()
    root = (tmp_path if case == 'outside_temp' else temporary) / (
        'other-folder' if case == 'wrong_name' else 'vnftest-owned')
    root.mkdir()
    # The junction target is ALSO inside temp: the reparse guard, not the parent
    # guard, must be what refuses removal of a replaced root.
    target = temporary / 'vnftest-target'
    target.mkdir()
    sentinel = target / 'keep.txt'
    sentinel.write_text('owned sentinel')
    output = tmp_path / 'reports'
    output.mkdir()
    monkeypatch.setattr(runner, 'tempfile', NS(mkdtemp=lambda **kw: str(root), gettempdir=lambda: str(temporary)))
    monkeypatch.setenv('HYPOTHESIS_STORAGE_DIRECTORY', str(tmp_path / 'absent'))
    original_rmtree = shutil.rmtree
    removals = []
    def remove(path, **kwargs):
        removals.append(Path(path))
        # Unsafe guard mutations are observed, never allowed to delete data.
        if case in ('outside_temp', 'wrong_name', 'root_junction', 'failed'):
            pytest.fail('cleanup attempted an unowned or failed-run directory')
        if case == 'partial_error':
            (root / 'temp').rmdir()
            raise PermissionError('remaining fixture file held open')
        original_rmtree(path, **kwargs)
    monkeypatch.setattr(runner, 'shutil', NS(copytree=shutil.copytree, rmtree=remove))
    code = 1 if case == 'failed' else 0
    class Worker:
        def __init__(self, command, cwd, env, **kw):
            report = dict(exit_code=code, collected=['owned::case'], started=['owned::case'],
                          finished=['owned::case'], collection_errors=[],
                          reports=[dict(nodeid='owned::case', outcome='failed' if code else 'passed')])
            Path(env['VNFLIGHT_TEST_REPORT']).write_text(json.dumps(report))
            if case == 'root_junction':
                original_rmtree(root)
                junction(root, target)
            elif case == 'nested_junction':
                junction(root / 'temp' / 'link', target)
        def wait(self):
            return code
    monkeypatch.setattr(runner, 'subprocess', NS(Popen=Worker, STDOUT=subprocess.STDOUT))
    try:
        result = runner.run_pytest('owned', [], output, ['owned::case'])
        assert sentinel.read_text() == 'owned sentinel'
        expected = ('removed' if case in ('success', 'nested_junction') else
                    'incomplete' if case == 'partial_error' else 'retained')
        assert result['temporary_cleanup'] == expected
        assert removals == ([root] if expected in ('removed', 'incomplete') else [])
    finally:
        # Unlink the junction itself before pytest's fixture cleanup. No walk.
        if case == 'root_junction' and os.path.lexists(root):
            os.rmdir(root)
