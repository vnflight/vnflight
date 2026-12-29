"""Parallel native scheduling preserves evidence and contains failed workers."""
from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.native_differential import engines, cache
from optional_tools import needs_tool
try:
    from tools import validation_gate
except ImportError:  # A tree without the release gate.
    validation_gate = None


def child_report(name):
    return dict(passed=True, engines={name: {'marks': [1, 2]}}, tested_content={'fixture': 'exact'},
                failures=[], native_cache={'enabled': True, 'hits': 2, 'misses': 3})


def test_two_workers_offered_the_same_port_do_not_share_it(tmp_path, monkeypatch):
    offers = iter((50001, 50001, 50001, 50002))

    class Socket:
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def bind(self, address): assert address == ('127.0.0.1', 0)
        def getsockname(self): return '127.0.0.1', next(offers)

    monkeypatch.setattr(engines, 'socket', SimpleNamespace(socket=Socket))
    chosen = []
    monkeypatch.setenv('VNFLIGHT_NATIVE_PORT_CLAIMS', str(tmp_path))
    for _worker in range(2):
        chosen.append(engines.reserve_port())
    assert chosen == [50001, 50002]


@pytest.mark.skipif(os.name != 'nt', reason='Windows host load counters')
def test_host_sampling_records_cpu_and_memory_without_affecting_verdict(tmp_path):
    import time
    from tools.native_differential.metrics import HostLoad
    sampler = HostLoad(tmp_path)
    first = sampler.sample()
    time.sleep(.05)
    second = sampler.sample()
    assert 'error' not in first and 'error' not in second
    assert 0 <= second['cpu_percent'] <= 100
    assert 0 < second['memory_free_bytes'] <= second['memory_total_bytes']
    assert 0 <= second['memory_percent'] <= 100


def test_worker_handshake_uses_configured_budget_during_slow_peer_start(tmp_path, monkeypatch):
    from tools.native_differential import desktop
    proof = tmp_path / 'desktop.json'
    monkeypatch.setenv('VNFLIGHT_NATIVE_DESKTOP', 'owned-fixture')
    monkeypatch.setenv('VNFLIGHT_NATIVE_DESKTOP_PROOF', str(proof))
    monkeypatch.setenv('VNFLIGHT_NATIVE_WORKER_TIMEOUT', '120')
    monkeypatch.setattr(desktop, 'current_desktop', lambda: 'owned-fixture')
    now = [0]
    def wait(_duration):
        now[0] += 1
        if now[0] == 32:  # The coordinator is provisioning another worker.
            proof.with_suffix('.accepted').write_text('verified')
    monkeypatch.setattr(desktop, 'time', SimpleNamespace(monotonic=lambda: now[0], sleep=wait))
    desktop.verify_worker_desktop()
    assert now[0] == 32 and json.loads(proof.read_text())['pid'] == os.getpid()


@needs_tool('validation_gate.py')
@pytest.mark.skipif(os.name != 'nt', reason='Windows file sharing lock')
def test_locked_desktop_proof_is_not_accepted_until_it_can_be_verified(tmp_path, monkeypatch):
    import ctypes
    from ctypes import wintypes
    from vnflight import process_ownership
    proof = tmp_path / 'desktop.json'
    proof.write_text(json.dumps(dict(expected='owned', observed='owned', pid=42)))
    row = dict(output=str(tmp_path / 'run'), desktop={})
    identity = dict(pid=42)
    adopted, added = [], []
    def adopt(spawned, pid):
        adopted.append((spawned, pid))
        return identity
    monkeypatch.setattr(process_ownership, 'adopt_spawned_process', adopt)
    ledger = SimpleNamespace(spawns=[dict(pid=42, identity=identity)], add=added.append,
                             job=SimpleNamespace(proves_member=lambda value: value is identity))
    child, desktop = SimpleNamespace(pid=42), SimpleNamespace(name='owned')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    handle = kernel.CreateFileW(str(proof), 0x80000000, 0, None, 3, 0, None)
    assert handle != ctypes.c_void_p(-1).value
    try:
        engines.accept_worker_desktop(row, ledger, child, desktop)
        assert not adopted and not added and 'worker_identity' not in row
        assert not proof.with_suffix('.accepted').exists()
        assert row['desktop']['proof_read_retries'] == 1
    finally:
        assert kernel.CloseHandle(handle)
    engines.accept_worker_desktop(row, ledger, child, desktop)
    assert adopted == [(identity, 42)] and added == [identity]
    assert row['worker_identity'] == identity
    assert row['desktop']['proof']['sha256'] == validation_gate.digest(proof)
    assert proof.with_suffix('.accepted').read_text() == 'verified'


def test_unreadable_desktop_proof_still_expires_and_cleans_up(tmp_path, monkeypatch):
    now, finished = [0.0], []
    monkeypatch.setattr(engines, 'time', SimpleNamespace(
        monotonic=lambda: now[0], time=lambda: now[0] + 1,
        sleep=lambda duration: now.__setitem__(0, now[0] + duration)))
    monkeypatch.setattr(engines.HostLoad, 'sample', lambda self: {})
    original_read = Path.read_bytes
    def locked_read(path):
        if path.name == 'desktop.json':
            raise PermissionError('fixture sharing lock')
        return original_read(path)
    monkeypatch.setattr(Path, 'read_bytes', locked_read)
    from contextlib import nullcontext
    class Desktop:
        name = 'owned'
        def __init__(self, record): self.record = record
        def creation(self): return nullcontext()
        def close(self): self.record['closed'] = True
    class Ledger:
        def __init__(self, row): self.row = row
        def spawn(self, command, **kw):
            Path(kw['env']['VNFLIGHT_NATIVE_DESKTOP_PROOF']).write_text('{}')
            return SimpleNamespace(pid=42, poll=lambda: None)
        def finish(self):
            finished.append(self.row)
            return dict(owned_process_cleanup_verified=True)
    monkeypatch.setattr(engines, 'WindowsDesktop', Desktop)
    monkeypatch.setattr(engines, 'ProcessLedger', Ledger)
    output = tmp_path / 'locked'
    with pytest.raises(TimeoutError):
        engines.run_engines(tmp_path / 'unused.py', {'a': {}, 'b': {}}, output,
                            workers=1, timeout=.3, desktop='private')
    schedule = json.loads((output / 'workers.json').read_text())
    assert not schedule['passed'] and set(schedule['jobs']) == {'a'}
    row = schedule['jobs']['a']
    assert len(finished) == 1 and row['timed_out'] and row['cancelled']
    assert row['desktop']['closed'] and row['desktop']['proof_read_retries'] >= 1
    assert row['cleanup']['owned_process_cleanup_verified']
    assert 'worker_identity' not in row
    assert not (output / 'worker-a/desktop.accepted').exists()


@pytest.mark.skipif(os.name != 'nt', reason='Windows console creation policy')
def test_census_helper_has_no_console_window(monkeypatch):
    import subprocess
    import sys
    from tools.native_differential import processes

    def observe_console(command, **options):
        # Exercise the census helper's actual process-creation options against
        # Windows. The probe substitutes only the census body, not the options.
        code = ('import ctypes,json; k=ctypes.WinDLL("kernel32"); '
                'k.GetConsoleWindow.restype=ctypes.c_void_p; '
                'print(json.dumps([{"console_window":int(k.GetConsoleWindow() or 0)}]))')
        return subprocess.run([sys.executable, '-c', code], **options)

    monkeypatch.setattr(processes, 'subprocess', SimpleNamespace(
        run=observe_console, CREATE_NO_WINDOW=subprocess.CREATE_NO_WINDOW,
        TimeoutExpired=subprocess.TimeoutExpired))
    assert processes.processes() == [{'console_window': 0}]


@pytest.mark.parametrize('fault', ['missing', 'wrong_engine', 'failed', 'error', 'content'])
def test_merge_refuses_missing_failed_or_mismatched_evidence(fault):
    reports = {n: child_report(n) for n in ('a', 'b')}
    if fault == 'missing': del reports['b']
    if fault == 'wrong_engine': reports['b']['engines'] = {'a': {}}
    if fault == 'failed': reports['b']['passed'] = False
    if fault == 'error': reports['b']['error'] = 'cleanup failed'
    if fault == 'content': reports['b']['tested_content']['fixture'] = 'changed'
    with pytest.raises(ValueError):
        engines.combine_reports({'a': {}, 'b': {}}, reports)


def test_completion_observed_after_deadline_cannot_turn_timeout_into_success(tmp_path, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(engines.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(engines.time, 'sleep', lambda duration: now.__setitem__(0, now[0]+duration))
    monkeypatch.setattr(engines.HostLoad, 'sample', lambda self: {})
    class Ledger:
        def __init__(self, row):
            self.job = SimpleNamespace(wait_empty=lambda **kw: None)
        def spawn(self, command, **kw):
            output = Path(command[command.index('--output')+1])
            output.mkdir()
            (output/'summary.json').write_text(json.dumps(child_report('a')))
            # It exits after its .1s budget, before the next .2s coordinator poll.
            return SimpleNamespace(poll=lambda: 0 if now[0] >= .15 else None)
        def finish(self):
            return {'owned_process_cleanup_verified': True}
    monkeypatch.setattr(engines, 'ProcessLedger', Ledger)
    output = tmp_path/'late'
    with pytest.raises(TimeoutError):
        engines.run_engines(tmp_path/'unused.py', {'a': {}}, output, workers=1, timeout=.1)
    report = json.loads((output/'summary.json').read_text())
    schedule = json.loads((output/'workers.json').read_text())
    assert not report['passed'] and schedule['jobs']['a']['timed_out']


@pytest.fixture
def worker_script(tmp_path):
    path = tmp_path / 'worker.py'
    path.write_text('import sys\nsys.path.insert(0, '+repr(str(Path(engines.__file__).parents[1]))+')\n'+'''
import argparse, ctypes, json, os, subprocess, sys, time
from pathlib import Path
from native_differential.desktop import verify_worker_desktop, current_desktop
from native_differential.engines import reserve_port
verify_worker_desktop()
p=argparse.ArgumentParser()
p.add_argument('--engines'); p.add_argument('--output'); p.add_argument('--engine-worker', action='store_true')
p.add_argument('--mode', default='pass'); p.add_argument('--barrier'); p.add_argument('--participants', type=int, default=2)
a=p.parse_args()
name,=json.loads(Path(a.engines).read_text())
root=Path(a.output); root.mkdir()
if a.barrier:
    barrier=Path(a.barrier); barrier.mkdir(exist_ok=True)
    (barrier/name).write_text('ready')
    # The coordinator already bounds the whole worker. A shorter barrier
    # silently assumes six private desktops can all start within 15 seconds.
    deadline=time.monotonic()+float(os.environ.get('VNFLIGHT_NATIVE_WORKER_TIMEOUT', '30'))
    while len(list(barrier.iterdir())) < a.participants:
        if time.monotonic()>deadline: raise RuntimeError('Workers did not overlap')
        time.sleep(.05)
if a.mode=='hang' or (a.mode=='fail_a' and name!='a'):
    # The peer must remain active until a fails. Letting both finish made this
    # cleanup test depend on which private-desktop subprocess started faster.
    child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'],
                           creationflags=subprocess.CREATE_NO_WINDOW)
    assert child.poll() is None
    ready=root/'descendant-ready.json'
    staged=ready.with_suffix('.tmp')
    staged.write_text(json.dumps(dict(pid=child.pid)))
    staged.replace(ready)
    time.sleep(90)
kernel=ctypes.WinDLL('kernel32')
kernel.GetConsoleWindow.restype=ctypes.c_void_p
report=dict(passed=True, engines={name:dict(profile=os.environ['APPDATA'], temp=os.environ['TEMP'],
            worker_timeout=os.environ.get('VNFLIGHT_NATIVE_WORKER_TIMEOUT'),
            port=reserve_port(), console_window=int(kernel.GetConsoleWindow() or 0))},
            tested_content={'fixture':'exact'}, failures=[])
if os.environ.get('VNFLIGHT_NATIVE_DESKTOP'):
    code='import sys;sys.path.insert(0,'+repr(sys.path[0])+');from native_differential.desktop import current_desktop;print(current_desktop())'
    descendant=subprocess.run([sys.executable,'-c',code],check=True,capture_output=True,text=True,
                              creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
    report['engines'][name]['desktop']=current_desktop()
    report['engines'][name]['descendant_desktop']=descendant
    assert descendant==os.environ['VNFLIGHT_NATIVE_DESKTOP']
if a.mode=='wrong': report['engines']={'wrong':{}}
(root/'summary.json').write_text(json.dumps(report))
if a.mode=='tamper_proof':
    proof=Path(os.environ['VNFLIGHT_NATIVE_DESKTOP_PROOF'])
    proof.write_text(json.dumps(json.loads(proof.read_text()), indent=4))
if a.mode=='exit_failure' or (a.mode=='fail_a' and name=='a'): sys.exit(7)
''', encoding='utf-8')
    return path


@needs_tool('validation_gate.py')
@pytest.mark.skipif(os.name != 'nt', reason='Native workers require Windows Job Objects')
@pytest.mark.parametrize('workers', [2, 6])
def test_real_workers_overlap_and_seal_the_same_child_evidence(worker_script, tmp_path, workers):
    output = tmp_path / 'parallel'
    manifest = {chr(ord('a') + i): {} for i in range(workers)}
    assert engines.run_engines(worker_script, manifest, output,
        workers=workers, timeout=120,
        arguments=['--barrier', str(tmp_path/'barrier'), '--participants', str(workers)]) == 0
    report = json.loads((output/'summary.json').read_text())
    validation_gate.validate_engine_execution(report, required=True, workers=workers)
    rows = report['engines']
    for field in ('profile', 'temp', 'desktop'):
        assert len({row[field] for row in rows.values()}) == workers
    # Every worker claimed its own port in the one folder they all share.
    ports = {str(row['port']) for row in rows.values()}
    assert len(ports) == workers and ports == {p.name for p in (output/'ports').iterdir()}
    assert all(r['desktop'] == r['descendant_desktop'] for r in rows.values())
    assert all(r['console_window'] == 0 for r in rows.values())
    schedule = json.loads((output/'workers.json').read_text())
    assert schedule['max_active'] == workers
    assert all(r['process_job']['active_processes'] == 0 for r in schedule['jobs'].values())
    assert schedule['desktop_mode'] == 'private'
    assert all(r['desktop']['closed'] for r in schedule['jobs'].values())
    with pytest.raises(ValueError, match='count differs'):
        validation_gate.validate_engine_execution(report, workers=1)
    changed = deepcopy(report)
    del changed['engine_execution']
    with pytest.raises(ValueError, match='Missing native worker schedule'):
        validation_gate.validate_engine_execution(changed, required=True)
    forged = deepcopy(schedule)
    forged['jobs']['a']['cleanup']['owned_process_cleanup_verified'] = False
    forged_path = output/'unverified-cleanup.json'
    forged_path.write_text(json.dumps(forged))
    changed = deepcopy(report)
    changed['engine_execution'] = dict(path=str(forged_path), sha256=validation_gate.digest(forged_path))
    with pytest.raises(ValueError, match='Unverified native worker cleanup'):
        validation_gate.validate_engine_execution(changed)
    forged = deepcopy(schedule)
    forged['jobs']['a']['desktop']['closed'] = False
    forged_path.write_text(json.dumps(forged))
    changed['engine_execution']['sha256'] = validation_gate.digest(forged_path)
    with pytest.raises(ValueError, match='desktop cleanup'):
        validation_gate.validate_engine_execution(changed)
    changed = deepcopy(report)
    changed['engines']['a'] = rows['b']
    with pytest.raises(ValueError, match='differs'):
        validation_gate.validate_engine_execution(changed)
    child = Path(schedule['jobs']['a']['summary']['path'])
    child.write_text('{}')
    with pytest.raises(ValueError, match='report changed'):
        validation_gate.validate_engine_execution(report)


@pytest.mark.skipif(os.name != 'nt', reason='Native workers require Windows Job Objects')
@pytest.mark.parametrize('mode', ['exit_failure', 'wrong', 'tamper_proof'])
def test_passing_child_flag_cannot_hide_failure_or_wrong_engine(worker_script, tmp_path, mode):
    output = tmp_path/'failed'
    with pytest.raises((RuntimeError, ValueError)):
        engines.run_engines(worker_script, {'a': {}, 'b': {}}, output,
                            workers=1, timeout=120, arguments=['--mode', mode], desktop='private')
    report = json.loads((output/'summary.json').read_text())
    schedule = json.loads((output/'workers.json').read_text())
    assert not report['passed'] and not schedule['passed']
    assert set(schedule['jobs']) == {'a'}
    assert not schedule['jobs']['a']['passed']
    assert schedule['jobs']['a']['cleanup']['owned_process_cleanup_verified']


@needs_tool('validation_gate.py')
@pytest.mark.skipif(os.name != 'nt', reason='Windows venv interpreter launcher')
def test_venv_workers_capture_the_interpreter_and_reject_foreign_proof(worker_script, tmp_path, monkeypatch):
    import venv
    root = tmp_path / 'venv'
    venv.EnvBuilder(with_pip=False).create(root)
    # Do not replace process-wide sys.executable; only the scheduler uses this.
    monkeypatch.setattr(engines, 'sys', SimpleNamespace(executable=str(root / 'Scripts/python.exe')))
    output = tmp_path / 'venv-workers'
    assert engines.run_engines(worker_script, {'a': {}, 'b': {}}, output,
        workers=2, timeout=120, arguments=['--barrier', str(tmp_path / 'barrier')]) == 0
    report = json.loads((output / 'summary.json').read_text())
    assert all(row['worker_timeout'] == '120' for row in report['engines'].values())
    assert all(row['console_window'] == 0 for row in report['engines'].values())
    validation_gate.validate_engine_execution(report, required=True, workers=2)
    schedule = json.loads((output / 'workers.json').read_text())
    for row in schedule['jobs'].values():
        assert row['worker_identity']['pid'] != row['spawned_processes'][0]['pid']
        assert any(member['identity'] == row['worker_identity'] for member in row['job_process_members'])
        assert row['cleanup']['owned_process_cleanup_verified']
    row = schedule['jobs']['a']
    proof_path = Path(row['desktop']['proof']['path'])
    proof = json.loads(proof_path.read_text())
    schedule_path = output / 'workers.json'
    for pid in (os.getpid(), row['spawned_processes'][0]['pid']):
        # Even another owned Job member is not the reporting interpreter.
        proof['pid'] = pid
        proof_path.write_text(json.dumps(proof))
        row['desktop']['proof']['sha256'] = validation_gate.digest(proof_path)
        schedule_path.write_text(json.dumps(schedule))
        report['engine_execution']['sha256'] = validation_gate.digest(schedule_path)
        with pytest.raises(ValueError, match='desktop differs'):
            validation_gate.validate_engine_execution(report, required=True, workers=2)


@pytest.mark.skipif(os.name != 'nt', reason='Native workers require Windows Job Objects')
@pytest.mark.parametrize('desktop', ['shared', 'private'])
def test_timeout_stops_descendants_and_does_not_launch_next_engine(worker_script, tmp_path, desktop, monkeypatch):
    output = tmp_path/'timeout'
    ready = output/'worker-a/run/descendant-ready.json'
    real_time = engines.time
    timeout = 30
    crossed = [False]

    def deadline_clock():
        # Keep the real startup bound, but trigger the timeout only after this
        # fixture has a live descendant to clean up. Four wall seconds could
        # expire during desktop authentication, testing only the root process.
        crossed[0] = crossed[0] or ready.is_file()
        return real_time.monotonic() + (timeout + 1 if crossed[0] else 0)

    # Only the coordinator sees the injected deadline. Process ownership,
    # desktop handshakes, cleanup and the worker retain their real clocks.
    monkeypatch.setattr(engines, 'time', SimpleNamespace(
        monotonic=deadline_clock, sleep=real_time.sleep, time=real_time.time))
    with pytest.raises(TimeoutError):
        engines.run_engines(worker_script, {'a': {}, 'b': {}}, output,
                            workers=1, timeout=timeout, arguments=['--mode', 'hang'], desktop=desktop)
    assert crossed[0] and ready.is_file(), 'The descendant must exist before injecting its cleanup timeout'
    assert type(json.loads(ready.read_text())['pid']) is int  # Diagnostic only; never kill by this PID.
    report = json.loads((output/'summary.json').read_text())
    schedule = json.loads((output/'workers.json').read_text())
    assert not report['passed'] and set(schedule['jobs']) == {'a'}
    row = schedule['jobs']['a']
    assert row['timed_out'] and row['cancelled']
    assert row['process_job']['total_processes'] >= 2
    assert row['process_job']['active_processes'] == 0
    assert row['cleanup']['owned_process_cleanup_verified']
    if desktop == 'private':
        assert row['desktop']['closed']


@pytest.mark.skipif(os.name != 'nt', reason='Native workers require Windows Job Objects')
def test_failed_parallel_worker_cleans_its_peer_and_stops_admission(worker_script, tmp_path):
    output = tmp_path/'fail-fast'
    with pytest.raises(RuntimeError):
        engines.run_engines(worker_script, {'a': {}, 'b': {}, 'c': {}}, output,
            workers=2, timeout=120, arguments=['--mode', 'fail_a', '--barrier', str(tmp_path/'barrier')])
    schedule = json.loads((output/'workers.json').read_text())
    assert not schedule['passed'] and set(schedule['jobs']) == {'a', 'b'}
    assert schedule['jobs']['b']['cancelled']
    assert all(r['cleanup']['owned_process_cleanup_verified'] for r in schedule['jobs'].values())
    assert all(r['process_job']['active_processes'] == 0 for r in schedule['jobs'].values())
    assert all(r['desktop']['closed'] for r in schedule['jobs'].values())


@pytest.mark.parametrize('workers', range(2, 7))
def test_shared_desktop_concurrency_is_refused_before_starting(tmp_path, workers):
    with pytest.raises(ValueError, match='private desktops'):
        engines.run_engines(tmp_path/'unused.py', {'a': {}, 'b': {}}, tmp_path/'out',
                            workers=workers, timeout=120, desktop='shared')
    assert not (tmp_path/'out').exists()


@pytest.mark.parametrize('workers', [0, 7, True, 2.0])
def test_invalid_worker_limits_cannot_create_output(tmp_path, workers):
    with pytest.raises(ValueError, match='worker limits'):
        engines.run_engines(tmp_path/'unused.py', {'a': {}}, tmp_path/'out',
                            workers=workers, timeout=120)
    assert not (tmp_path/'out').exists()


@pytest.mark.skipif(os.name != 'nt', reason='Native cache records the Windows display driver')
def test_private_profile_cache_key_ignores_only_provisioned_storage_paths(tmp_path, monkeypatch):
    import platform
    import socket
    import sys
    from tools.native_differential import spawn

    def unavailable_wmi(*args):
        raise OSError('injected Windows WMI failure')

    # Leave the real stdlib shell fallback intact: the production audit must
    # reject it before creation, even when platform information is not cached.
    monkeypatch.setattr(platform, '_platform_cache', {})
    monkeypatch.setattr(platform, '_uname_cache', None)
    if hasattr(platform, '_wmi_query'):
        monkeypatch.setattr(platform, '_wmi_query', unavailable_wmi)
        legacy_platform = platform.platform
    else:
        legacy_platform = platform._syscmd_ver
    with spawn.process_guard(), pytest.raises(RuntimeError, match='Gate process creation'):
        legacy_platform()

    def renderer(*args, **kwargs):
        assert spawn._factory_call.get()
        return SimpleNamespace(stdout='{"video": [{"DriverVersion": "fixed"}]}')

    # A module-local stub must not replace subprocess.run used by the real
    # stdlib fallback above or by host_identity if the regression returns.
    monkeypatch.setattr(cache, 'subprocess', SimpleNamespace(run=renderer))
    monkeypatch.setattr(cache, 'host_identity', spawn.guard_process_creation(cache.host_identity))
    first = engines.worker_environment(tmp_path/'first')
    second = engines.worker_environment(tmp_path/'second')
    for key, value in first.items(): monkeypatch.setenv(key, value)
    a = cache.host_identity(private_worker=True)
    version = sys.getwindowsversion()
    assert a['platform'] == dict(
        system='Windows', version=list(version.platform_version),
        compatibility_version=[version.major, version.minor, version.build],
        platform=version.platform, service_pack=version.service_pack,
        service_pack_major=version.service_pack_major,
        service_pack_minor=version.service_pack_minor,
        suite_mask=version.suite_mask, product_type=version.product_type)
    assert a['machine'] == socket.gethostname()
    for key, value in second.items(): monkeypatch.setenv(key, value)
    b = cache.host_identity(private_worker=True)
    assert a == b
    monkeypatch.setenv('RENPY_RENDERER', 'different')
    assert cache.host_identity(private_worker=True) != a
    monkeypatch.delenv('RENPY_RENDERER')
    monkeypatch.setenv('VNFLIGHT_NATIVE_DESKTOP', 'owned-test-desktop')
    assert cache.host_identity(private_worker=True) != a
    monkeypatch.setenv('APPDATA', str(tmp_path/'player-profile'))
    with pytest.raises(ValueError, match='not isolated'):
        cache.host_identity(private_worker=True)
