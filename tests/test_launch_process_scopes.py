"""Recovery distinguishes a game using Python from its still-running launcher."""
import os
from pathlib import Path
import subprocess
import sys
import queue
import threading
import time

import pytest

from vnflight import launch_execution as execution
from vnflight.launch_isolation import plan_launch
from vnflight.process_ownership import read_owned_process
from vnflight.credentials import CredentialError
from test_launch_execution import LaunchSession


@pytest.mark.parametrize('python', [False, True])
@pytest.mark.parametrize('private', [False, True])
def test_project_census_uses_absolute_final_launch_argument(tmp_path, monkeypatch, python, private):
    sdk = tmp_path / 'sdk'
    (sdk / 'renpy').mkdir(parents=True)
    executable = sdk / ('renpy.py' if python else 'renpy.exe')
    executable.touch()
    project = tmp_path / 'owned'
    (project / 'game').mkdir(parents=True)
    options = dict(project_root=tmp_path)
    if private:
        options.update(save_slot='owned', project_container=tmp_path / 'private',
                       multipersistent_directory=tmp_path / 'private/mp')
    plan = plan_launch('sdk/' + executable.name + ' owned', **options)
    final = plan.get('copy_project', str(project))
    assert final in plan['parts']
    assert 'owned' not in plan['parts']
    scopes = plan['census_scopes']
    assert scopes[0] == dict(roots=[str(sdk.resolve())], project=final)
    assert len(scopes) == (2 if python else 1)
    if python:
        assert scopes[1]['project'] == final
        assert str(Path(sys.executable).resolve().parent) in scopes[1]['roots']
    monkeypatch.chdir(tmp_path.parent)
    assert all(s['project'] is None or os.path.isabs(s['project']) for s in scopes)


@pytest.mark.parametrize('suffix', ['.exe', '.py', '.sh'])
def test_in_place_sdk_keeps_runtime_and_filters_every_census_scope(tmp_path, suffix):
    sdk, project = tmp_path/'sdk', tmp_path/'project'
    (sdk/'renpy').mkdir(parents=True)
    (project/'game').mkdir(parents=True)
    launcher = sdk/('renpy' + suffix)
    launcher.touch()
    plan = plan_launch('"{}" "{}"'.format(launcher, project), install_root=project,
                       handoff='environment')
    assert 'adoption_roots' not in plan
    assert all(scope['project'] == str(project.resolve()) for scope in plan['census_scopes'])


def test_declared_interpreter_does_not_make_its_global_runtime_an_unscoped_census(tmp_path, monkeypatch):
    interpreter, project = tmp_path/'python/python.exe', tmp_path/'owned'
    interpreter.parent.mkdir()
    interpreter.touch()
    (project/'game').mkdir(parents=True)
    script = project/'owned.py'
    script.touch()
    plan = plan_launch('"{}" "{}"'.format(interpreter, script), install_root=project,
                       handoff='environment')
    calls = []
    def census(roots, project=None):
        calls.append((roots, project))
        # Only the recovering CLI is alive, in the shared interpreter directory.
        return 'alive' if str(interpreter.parent.resolve()) in roots and project is None else 'dead'
    monkeypatch.setattr(execution, 'runtime_process_state', census)
    assert execution._native_state(plan) == 'dead'
    assert calls == [([str(project.resolve())], None)]


@pytest.mark.parametrize('same', [True, False])
def test_linux_exec_or_child_is_adopted_when_verified_not_by_executable(tmp_path, monkeypatch, same):
    captured = dict(pid=24680, created_at=100.0, executable='/bin/bash', linux_start_ticks=100,
                    linux_boot_id='owned-boot', linux_uid=1000)
    registered = dict(captured, executable='/owned-sdk/lib/linux/renpy',
                      linux_start_ticks=100 if same else 101)
    session = LaunchSession(tmp_path/'session.json', 'one')
    session.document['reservations']['one']['process'] = captured
    monkeypatch.setattr(execution, 'owned_process_state', lambda record: 'alive')
    status = dict(game_pid=registered['pid'], game_process=registered, registered_at=1000,
                  process_verified=True)
    assert execution.registered_plan_process(session, 'one', status) == (registered, 'alive')
    with pytest.raises(CredentialError, match='did not verify'):
        execution.registered_plan_process(session, 'one', dict(status, process_verified=False))


@pytest.mark.skipif(os.name != 'nt', reason='Windows SDK child census')
@pytest.mark.parametrize('matching_project', [True, False])
def test_sdk_child_census_blocks_only_its_project(tmp_path, monkeypatch, matching_project):
    from vnflight import process_ownership as ownership
    sdk, project = tmp_path/'sdk', tmp_path/'project'
    (sdk/'renpy').mkdir(parents=True)
    (project/'game').mkdir(parents=True)
    launcher = sdk/'renpy.exe'
    launcher.touch()
    child = sdk/'lib/windows-i686/renpy.exe'
    child.parent.mkdir(parents=True)
    child.touch()
    plan = plan_launch('"{}" "{}"'.format(launcher, project), install_root=project)
    identity = dict(pid=12345, created_at=100.0, executable=str(child))
    monkeypatch.setattr(ownership, '_windows_process_rows', lambda: [identity])
    monkeypatch.setattr(ownership, 'read_owned_process', lambda pid: dict(identity))
    argument = project if matching_project else tmp_path/'other-project'
    monkeypatch.setattr(ownership, '_windows_command_lines', lambda pids: {12345: '"{}" "{}"'.format(child, argument)})
    assert execution._native_state(plan) == ('alive' if matching_project else 'dead')


@pytest.mark.parametrize('native,interpreter,expected', [
    ('dead', 'dead', 'dead'), ('dead', 'alive', 'alive'),
    ('alive', 'dead', 'alive'), ('unknown', 'dead', 'unknown'),
    ('dead', 'unknown', 'unknown'), ('unknown', 'alive', 'alive')])
def test_independent_scopes_preserve_native_survivors_and_uncertainty(tmp_path, monkeypatch,
                                                                   native, interpreter, expected):
    scopes = [dict(roots=[str(tmp_path/'sdk')], project=None),
              dict(roots=[str(tmp_path/'python')], project=str(tmp_path/'game'))]
    calls = []
    def census(roots, project):
        calls.append((roots, project))
        return native if roots == scopes[0]['roots'] else interpreter
    monkeypatch.setattr(execution, 'runtime_process_state', census)
    assert execution._native_state(dict(census_scopes=scopes)) == expected
    assert calls == [(s['roots'], s['project']) for s in scopes]


@pytest.mark.parametrize('scopes', [None, [], {}, [{}], [dict(roots=[], project=None)],
    [dict(roots=['relative'], project=None)], [dict(roots=['/'], project='relative')]])
def test_missing_or_damaged_scope_never_proves_a_game_dead(scopes, monkeypatch):
    monkeypatch.setattr(execution, 'runtime_process_state', lambda *a: pytest.fail('invalid census'))
    assert execution._native_state(dict(census_scopes=scopes)) == 'unknown'


def test_scopes_are_persisted_in_claim_and_recovery_sidecar(tmp_path, monkeypatch):
    monkeypatch.setattr(execution, '_install_claim_directory', lambda: tmp_path/'claims')
    sdk = tmp_path/'sdk'
    (sdk/'game').mkdir(parents=True)
    script = sdk/'start.py'
    script.touch()
    plan = plan_launch('"' + str(script) + '"')
    session = LaunchSession(tmp_path/'session.json', 'one')
    path = execution._acquire_install_claim(plan, session, 'one')
    import json
    claim = execution._read_install_claim(path)
    sidecar = json.loads(execution._scope_path(path).read_text(encoding='utf-8'))
    for record in (claim, sidecar):
        assert record['census_scopes'] == plan['census_scopes']
        assert 'adoption_roots' not in record
    assert claim['census_scopes'][1]['project'] == str(script)


def test_live_unregistered_python_blocks_then_crashed_claim_reclaims(tmp_path, monkeypatch, fixture_census_pids):
    monkeypatch.setattr(execution, '_install_claim_directory', lambda: tmp_path/'claims')
    # Exercise the native census for the real fixture processes. An unrelated
    # process can vanish or deny access mid-scan, correctly yielding unknown.
    if os.name == 'nt':
        from vnflight import process_ownership as ownership
        native_rows = ownership._windows_process_rows
        monkeypatch.setattr(ownership, '_windows_process_rows',
            lambda: (row for row in native_rows() if row['pid'] in fixture_census_pids))
    sdk = tmp_path/'sdk'
    (sdk/'game').mkdir(parents=True)
    script = sdk/'owned.py'
    script.write_text('import sys\nprint("ready", flush=True)\nsys.stdin.readline()\n', encoding='utf-8')
    plan = plan_launch('"' + str(script) + '"')
    # Our current Python must not make this empty install appear alive.
    assert execution._native_state(dict(plan, creator=read_owned_process(os.getpid()))) == 'dead'
    session = LaunchSession(tmp_path/'session.json', 'crashed')
    path = execution._acquire_install_claim(plan, session, 'crashed')
    child = subprocess.Popen(plan['parts'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    fixture_census_pids.add(child.pid)
    try:
        ready = queue.Queue()
        reader = threading.Thread(target=lambda: ready.put(child.stdout.readline()), daemon=True)
        reader.start()
        assert ready.get(timeout=10).strip() == 'ready'
        reader.join(timeout=1)
        identity = read_owned_process(child.pid)
        claim = execution._read_install_claim(path)
        claim.update(phase='spawning', launcher=identity)
        execution._write_claim(path, claim)
        assert execution._native_state(claim) == 'alive'
        assert not execution.claim_reclaimable(claim, owner_cleanup=True)
        child.communicate('\n', timeout=10)
        assert child.returncode == 0
        # Simulate a crashed launcher too, without stubbing the runtime census.
        claim['creator'] = identity
        execution._write_claim(path, claim)
        assert execution.claim_reclaimable(claim)
        execution.reclaim_claim(Path(path).stem)
        assert not Path(path).exists()
    finally:
        if child.poll() is None:
            child.communicate('\n', timeout=10)


@pytest.mark.skipif(sys.platform != 'linux', reason='native Linux exec identity')
def test_sdk_exec_registers_the_incarnation_captured_before_handoff(tmp_path):
    import shlex
    sdk, project = tmp_path/'sdk', tmp_path/'owned'
    (sdk/'renpy').mkdir(parents=True)
    (project/'game').mkdir(parents=True)
    launcher = sdk/'renpy.sh'
    worker = project/'worker.py'
    worker.write_text('import sys\nprint("registered", flush=True)\nsys.stdin.readline()\n', encoding='utf-8')
    launcher.write_text('#!/bin/sh\nprintf "spawned\\n"\nread answer\nexec {} {} "$1"\n'.format(
        shlex.quote(sys.executable), shlex.quote(str(worker))), encoding='utf-8')
    launcher.chmod(0o700)
    plan = plan_launch('"{}" "{}"'.format(launcher, project), install_root=project,
                       handoff='environment')
    session = LaunchSession(tmp_path/'session.json', 'one')
    child = subprocess.Popen(plan['parts'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    ready = queue.Queue()
    def observe():
        for line in child.stdout:
            ready.put(line.strip())
    reader = threading.Thread(target=observe, daemon=True)
    reader.start()
    try:
        assert ready.get(timeout=10) == 'spawned'
        captured = read_owned_process(child.pid)
        session.document['reservations']['one']['process'] = captured
        child.stdin.write('\n')
        child.stdin.flush()
        assert ready.get(timeout=10) == 'registered'
        registered = read_owned_process(child.pid)
        assert captured['executable'] != registered['executable']
        assert captured['linux_start_ticks'] == registered['linux_start_ticks']
        assert execution.registered_plan_process(session, 'one', dict(
            game_pid=child.pid, game_process=registered, registered_at=time.time(),
            process_verified=True)) == (registered, 'alive')
        child.stdin.write('\n')
        child.stdin.flush()
        child.wait(timeout=10)
        assert child.returncode == 0
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=30)
        reader.join(timeout=1)


@pytest.mark.parametrize('denials,then,expected', [
    (1, 'other', 'dead'), (3, 'gone', 'dead'), (2, 'game', 'alive'), (None, None, 'unknown'),
])
def test_linux_census_rereads_a_process_that_briefly_denies_its_exe(monkeypatch, tmp_path, denials, then, expected):
    """A starting or exiting process denies its exe link for a moment; only a lasting denial is unknown."""
    import os
    from pathlib import Path
    from types import SimpleNamespace as NS
    from vnflight import process_ownership as p
    reads, sleeps = [], []

    class Entry:
        name = '12'

        def __truediv__(self, part):
            return NS(read_bytes=lambda: b'new-process\0') if part == 'cmdline' else self

        def stat(self):
            return NS(st_uid=1000)

    def readlink(_value):
        reads.append(1)
        if denials is None or len(reads) <= denials:
            raise PermissionError()
        if then == 'gone':
            raise FileNotFoundError()
        return str((tmp_path if then == 'game' else tmp_path.parent / 'elsewhere') / 'program')

    proc = NS(is_dir=lambda: True, iterdir=lambda: iter([Entry()]))
    monkeypatch.setattr(p, 'os', NS(name='posix', path=os.path, fsdecode=os.fsdecode,
                                    readlink=readlink, getuid=lambda: 1000))
    monkeypatch.setattr(p, 'Path', lambda value: proc if value == '/proc' else Path(value))
    monkeypatch.setattr(p, 'time', NS(sleep=sleeps.append))
    assert p.runtime_process_state([tmp_path]) == expected
    assert len(sleeps) == (denials if denials is not None else p._CENSUS_REREADS)
    assert sum(sleeps) < 0.2
