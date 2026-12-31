"""Gate cleanup signals only captured identities, never path matches."""
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.native_differential import processes as module
from vnflight import process_ownership
from optional_tools import needs_tool


def test_gate_entrypoints_cannot_bypass_process_factory():
    import ast
    root = Path(__file__).resolve().parents[1] / 'tools'
    files = [root / name for name in (
        'run_native_differential.py', 'run_preference_crash_native.py',
        'run_interaction_safety_native.py', 'run_quit_safety_native.py',
        'run_nested_interactions_native.py', 'run_nvl_scroll_native.py',
        'run_startup_compat_native.py', 'verify_launch_containment.py', 'run_fresh_eyes_gate.py')]
    # A tree without the release gate keeps only the standalone runner.
    files = [path for path in files if path.exists()]
    assert root / 'run_preference_crash_native.py' in files
    for path in files:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func)
            if name in {'subprocess.Popen', 'subprocess.run', 'subprocess.call',
                        'subprocess.check_call', 'subprocess.check_output',
                        'asyncio.create_subprocess_exec', 'asyncio.create_subprocess_shell',
                        'os.system', 'os.startfile'}:
                # Read-only repository metadata, never a game or launcher.
                assert (path.name == 'verify_launch_containment.py'
                        and name == 'subprocess.check_output'
                        and isinstance(node.args[0], ast.List)
                        and [ast.literal_eval(item) for item in node.args[0].elts[-2:]] == ['rev-parse', 'HEAD']), (path, node.lineno)


@pytest.mark.skipif(os.name != 'nt', reason='Windows pre-execution containment')
@pytest.mark.parametrize('method', ['Popen', 'run', 'call', 'check_call', 'check_output'])
def test_all_scoped_subprocess_helpers_use_the_job(method):
    report = {}
    ledger = module.ProcessLedger(report)
    target = SimpleNamespace(subprocess=subprocess)
    try:
        with ledger.contain_spawns(target):
            result = getattr(target.subprocess, method)([sys.executable, '-c', 'pass'])
            if method == 'Popen':
                result.wait(timeout=10)
        assert target.subprocess is subprocess
        assert len(report['spawned_processes']) == 1
        assert ledger.finish()['owned_process_cleanup_verified']
        expected_total = (
            2
            if os.name == 'nt' and sys.implementation.name == 'cpython' and sys.prefix != sys.base_prefix
            else 1
        )
        assert report['process_job']['total_processes'] == expected_total
    finally:
        ledger.finish()


def test_job_cleanup_reports_external_handoffs_without_claiming_or_killing_them(monkeypatch):
    report = {}
    ledger = module.ProcessLedger(report)
    ledger.job = SimpleNamespace(finish=lambda: None)
    ledger._census_before = {(12, 'before')}
    monkeypatch.setattr(module, 'processes', lambda: [
        dict(ProcessId=12, CreationDate='before'),
        dict(ProcessId=13, CreationDate='after', ExecutablePath='owned-handoff.exe')])
    monkeypatch.setattr(process_ownership, 'terminate_owned_process',
                        lambda _: pytest.fail('Census is not ownership'))
    result = ledger.finish()
    assert result['owned_process_cleanup_verified']
    assert result['scope'] == 'owned_roots_and_inherited_children'
    assert report['external_process_census']['diagnostic_only']
    assert report['external_process_census']['new_processes'][0]['pid'] == 13
    assert not ledger.identities


@pytest.mark.parametrize('when', ['initial', 'exit'])
def test_diagnostic_census_failure_does_not_change_cleanup_verdict(monkeypatch, when):
    report = {}
    ledger = module.ProcessLedger(report)
    def failed():
        raise TimeoutError('diagnostic query')
    monkeypatch.setattr(module, 'processes', failed)
    if when == 'initial':
        ledger._start_process_census()
    else:
        ledger._census_before = set()
    ledger.job = SimpleNamespace(finish=lambda: None)
    assert ledger.finish()['owned_process_cleanup_verified']
    assert not report['external_process_census']['ok']


def test_runtime_guard_catches_alias_getattr_and_os_popen_before_spawn():
    from tools.native_differential.spawn import process_guard
    from subprocess import Popen as renamed
    calls = [lambda: renamed([sys.executable, '-c', 'pass']),
             lambda: getattr(subprocess, 'Popen')([sys.executable, '-c', 'pass']),
             lambda: os.popen('must-not-run')]
    calls.append(lambda: os.execv('must-not-run', ['must-not-run']))
    if os.name == 'nt':
        import _winapi
        import multiprocessing
        calls.extend([
            lambda: _winapi.CreateProcess('must-not-run', 'must-not-run', None, None,
                                          False, 0, None, None, subprocess.STARTUPINFO()),
            lambda: multiprocessing.get_context('spawn').Process(target=os.getpid).start(),
        ])
    with process_guard():
        for call in calls:
            with pytest.raises(RuntimeError, match='process creation must use'):
                call()


def test_process_query_retries_only_timeout_once(monkeypatch):
    attempts = []
    def query(command, **kwargs):
        attempts.append(kwargs['timeout'])
        if len(attempts) == 1:
            raise subprocess.TimeoutExpired(command, kwargs['timeout'])
        return SimpleNamespace(stdout='[]')
    monkeypatch.setattr(module.subprocess, 'run', query)
    assert module.processes() == []
    assert attempts == [10, 30]


def test_path_census_does_not_authorize_termination(tmp_path, monkeypatch):
    editor = dict(pid=123, executable='notepad.exe', creation_time='original')
    monkeypatch.setattr(module, 'find_owned_processes', lambda _: [editor])
    monkeypatch.setattr(process_ownership, 'terminate_owned_process',
                        lambda _: pytest.fail('A path match must never authorize termination'))
    if os.name != 'nt':
        with pytest.raises(NotImplementedError): module.cleanup(tmp_path)
        return
    result = module.cleanup(tmp_path)
    assert result['diagnostic_only'] is True
    assert 'owned_process_cleanup_verified' not in result
    if os.name == 'nt':
        assert result['path_matches'] == [editor]


def test_ledger_attempts_every_exact_identity_and_keeps_death_evidence(monkeypatch):
    identities = [dict(pid=pid, created_at=123, executable='owned.exe') for pid in (1, 2)]
    report, called = {}, []
    ledger = module.ProcessLedger(report)
    for identity in identities: ledger.add(identity)
    stopped = set()
    monkeypatch.setattr(process_ownership, 'owned_process_state',
                        lambda row: 'dead' if row['pid'] in stopped else 'alive')
    def terminate(row):
        called.append(row['pid'])
        if row['pid'] == 1: return False
        stopped.add(row['pid'])
        return True
    monkeypatch.setattr(process_ownership, 'terminate_owned_process', terminate)
    result = ledger.finish()
    assert called == [1, 2] and result['remaining_pids'] == [1]
    assert not result['owned_process_cleanup_verified']
    assert report['process_exits'][0]['identity'] == identities[1]
    # A later inaccessible occupant of PID 2 does not undo recorded death.
    ledger.identities.remove(identities[0])
    monkeypatch.setattr(process_ownership, 'owned_process_state',
                        lambda _: pytest.fail('Do not re-probe a historical PID'))
    assert not ledger.finish()['owned_process_cleanup_verified']


def test_exited_spawn_never_queries_a_reused_pid(monkeypatch):
    report = {}
    ledger = module.ProcessLedger(report)
    child = SimpleNamespace(pid=123, returncode=0, poll=lambda: 0, wait=lambda **_: 0)
    monkeypatch.setattr(process_ownership, 'read_owned_process',
                        lambda _: pytest.fail('Exited Popen must not query a reused PID'))
    ledger.capture(child)
    assert not ledger.finish()['owned_process_cleanup_verified']
    assert report['spawned_processes'][0]['exit_code'] == 0
    assert report['spawned_processes'][0]['verified_dead_at'] > 0


def test_late_registration_is_captured(tmp_path):
    identity = dict(pid=123, created_at=123, executable='owned.exe')
    report = {}
    ledger = module.ProcessLedger(report)
    runtime = SimpleNamespace(refresh=lambda: {'reservations': {'slot': {'process': identity}}})
    ledger.session(runtime)
    ledger.session(runtime)
    assert report['owned_processes'] == [identity]


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('original_error', [None, 'AssertionError(guard failed)'])
def test_teardown_failure_preserves_result_and_attempts_other_resources(tmp_path, monkeypatch, original_error):
    import json
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools'))
    from tools import run_native_differential as runner
    steps = []
    def broken(_): raise TimeoutError('CIM unavailable')
    monkeypatch.setattr(runner, 'cleanup', broken)
    monkeypatch.setattr(runner, 'read_marks', lambda _: {'actual': 'marks'})
    identity = dict(pid=123, created_at=123, executable='owned.exe')
    monkeypatch.setattr(process_ownership, 'read_owned_process', lambda _: identity)
    run = runner.Run(tmp_path, {}, 'native', 'binding_retarget')
    child = SimpleNamespace(pid=123, returncode=None, poll=lambda: None,
                            terminate=lambda: steps.append('terminate'))
    def wait(**_):
        steps.append('wait')
        child.returncode = 1
    child.wait = wait
    run.process = child
    run.network_probe = SimpleNamespace(shutdown=lambda: steps.append('shutdown'),
                                        server_close=lambda: steps.append('close'))
    run.network_thread = SimpleNamespace(join=lambda **_: steps.append('join'), is_alive=lambda: False)
    if original_error:
        run.record['error'] = original_error
        run.teardown()
    else:
        with pytest.raises(RuntimeError, match='Teardown failed'): run.teardown()
    saved = json.loads((tmp_path / 'result.json').read_text())
    assert steps == ['terminate', 'wait', 'shutdown', 'close', 'join']
    assert saved['cleanup']['owned_process_cleanup_verified'] is False
    assert saved['marks'] == {'actual': 'marks'}
    assert any(row['step'] == 'process_census' for row in saved['teardown_errors'])
    assert saved['process_exits'][0]['identity'] == identity
    if original_error: assert saved['error'] == original_error


@pytest.mark.skipif(os.name != 'nt', reason='Windows retained process handles')
def test_cleanup_stops_only_spawned_child_and_preserves_log_reader(tmp_path):
    report = {}
    ledger = module.ProcessLedger(report)
    owned = ledger.spawn([sys.executable, '-c', 'import time; time.sleep(60)', str(tmp_path)],
                         creationflags=subprocess.CREATE_NO_WINDOW)
    reader = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', str(tmp_path)],
                              creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        assert ledger.finish()['owned_process_cleanup_verified']
        assert owned.poll() is not None and reader.poll() is None
        assert reader.pid in {row['pid'] for row in module.cleanup(tmp_path)['path_matches']}
        assert reader.poll() is None
    finally:
        ledger.finish()
        if reader.poll() is None: reader.terminate()
        reader.wait(timeout=30)


@needs_tool('run_native_differential.py')
def test_editor_in_run_folder_is_only_diagnostic(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools'))
    from tools import run_native_differential as runner
    checked = []
    monkeypatch.setattr(runner, 'cleanup', lambda root: checked.append(root) or
                        dict(diagnostic_only=True, path_matches=[dict(pid=123, executable='C:/Windows/notepad.exe')]))
    monkeypatch.setattr(runner, 'read_marks', lambda _: {})
    run = runner.Run(tmp_path, {'executable':str(tmp_path/'sdk/renpy.exe')}, 'native', 'binding_retarget')
    run.process_ledger.job = SimpleNamespace(finish=lambda: None)
    run.teardown()
    assert checked == [tmp_path]
    assert run.record['cleanup']['owned_process_cleanup_verified'] is True
    assert run.record['process_census']['path_matches'][0]['pid'] == 123


def test_preference_runner_records_every_phase_exit(tmp_path, monkeypatch):
    import json
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools'))
    from tools import run_preference_crash_native as runner
    next_pid = iter(range(120, 124))
    class Child:
        def __init__(self, argv, *, env, **_):
            self.pid, self.returncode = next(next_pid), None
            phase = env['VNF_PREF_PHASE']
            mark = 'after-persist-live' if phase == 'crash' else phase
            (tmp_path/(mark+'.json')).write_text(json.dumps(dict(afm_enable=phase == 'crash',
                afm_time=6 if phase == 'crash' else 0, text_cps=41)))
        def poll(self): return self.returncode
        def wait(self, **_): self.returncode = 0; return 0
        def terminate(self): pytest.fail('All fixture phases exited before cleanup')
    def spawn(ledger, *args, **kwargs):
        ledger.job = SimpleNamespace(finish=lambda: None, wait_empty=lambda **_: None,
                                    proves_member=lambda _: False)
        child = Child(*args, **kwargs)
        ledger.capture(child)
        return child
    monkeypatch.setattr(runner.ProcessLedger, 'spawn', spawn)
    monkeypatch.setattr(runner, 'cleanup', lambda _: dict(diagnostic_only=True, path_matches=[]))
    monkeypatch.setattr(process_ownership, 'read_owned_process',
                        lambda pid: dict(pid=pid, created_at=123, executable='owned.exe'))
    result = runner.run(tmp_path, dict(executable=str(tmp_path/'sdk/renpy.exe')))
    assert len(result['owned_processes']) == len(result['process_exits']) == len(result['spawned_processes']) == 4
    assert all(row['verified_dead_at'] > 0 for row in result['process_exits'])
    if os.name == 'nt':
        assert result['passed'] and result['cleanup']['owned_process_cleanup_verified']
    else:
        assert result['passed'] is False
        assert result['cleanup'] == dict(
            owned_process_cleanup_verified=False, remaining_pids=[],
            scope='owned_roots_and_inherited_children',
            errors=['Native gate descendant verification is supported only on Windows'])


def test_containment_captures_launcher_bridge_children_and_registration(monkeypatch):
    def identity(pid): return dict(pid=pid, created_at=123, executable='owned.exe')
    report = {}
    ledger = module.ProcessLedger(report)
    runtime = SimpleNamespace(refresh=lambda: {'reservations': {'game': {'process': identity(4)}}})
    slot = dict(_bridge_owner=identity(1), _launch_owner=identity(2),
                _launch_children={3:identity(3)}, _credential_runtime=runtime)
    ledger.live_slot(slot)
    # The slot's host may now clear its live slot records; evidence remains intact.
    slot.clear()
    monkeypatch.setattr(process_ownership, 'owned_process_state', lambda _: 'dead')
    assert not ledger.finish()['owned_process_cleanup_verified']
    assert {row['identity']['pid'] for row in report['process_exits']} == {1, 2, 3, 4}


@needs_tool('run_native_differential.py', 'run_interaction_safety_native.py', 'run_quit_safety_native.py', 'run_nested_interactions_native.py', 'run_nvl_scroll_native.py', 'run_startup_compat_native.py')
@pytest.mark.skipif(os.name != 'nt', reason='Windows safety-runner subprocess ownership')
@pytest.mark.parametrize('module_name,class_name', [
    ('run_interaction_safety_native','SafetyRun'),
    ('run_quit_safety_native','QuitRun'),
    ('run_nested_interactions_native','NestedRun'),
    ('run_nvl_scroll_native','ScrollRun'),
    ('run_startup_compat_native','StartupRun'),
])
def test_safety_runner_cli_contains_actual_child_tree(tmp_path, monkeypatch, module_name, class_name):
    import importlib
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'tools'))
    native = importlib.import_module('run_native_differential')
    safety = importlib.import_module('run_interaction_safety_native')
    runner = getattr(importlib.import_module(module_name),class_name)
    # Keep the real CLI spawn/JSON path, replacing only its executable script.
    core = tmp_path/'owned core'
    (core/'dist').mkdir(parents=True)
    (core/'dist/vnflight.py').write_text(
        "import json,subprocess,sys\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        "print(json.dumps(dict(pid=child.pid,success=True)))\n",encoding='utf-8')
    monkeypatch.setattr(native,'CORE',core)
    monkeypatch.setattr(safety,'CORE',core)
    root = tmp_path/'run'
    root.mkdir()
    run = runner(root,{},'cli','interaction_safety')
    identity = None
    try:
        result = run.cli('state')
        identity = process_ownership.read_owned_process(result['pid'])
        assert run.process_ledger.job is not None, 'CLI override bypassed the gate ledger'
        assert run.process_ledger.job.proves_member(identity)
        run.process_ledger.add(identity)
        assert run.record['spawned_processes']
        assert run.process_ledger.finish()['owned_process_cleanup_verified']
        assert process_ownership.owned_process_state(identity) == 'dead'
        assert run.record['process_job']['total_processes'] >= 2
    finally:
        run.process_ledger.finish()
        if identity is not None: process_ownership.terminate_owned_process(identity)


@pytest.mark.skipif(os.name != 'nt', reason='Windows bootstrap child ownership')
def test_exited_bootstrap_child_is_owned_but_log_reader_is_not(tmp_path):
    marker = tmp_path/'child.pid'
    code = ("import pathlib,subprocess,sys; "
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
            "marker=pathlib.Path(sys.argv[1]); staged=marker.with_suffix('.tmp'); "
            "staged.write_text(str(p.pid)); staged.replace(marker)")
    report = {}
    ledger = module.ProcessLedger(report)
    parent = ledger.spawn([sys.executable, '-c', code, str(marker)], creationflags=subprocess.CREATE_NO_WINDOW)
    reader = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', str(tmp_path)],
                              creationflags=subprocess.CREATE_NO_WINDOW)
    child_identity = None
    try:
        # File existence can become visible while the publisher still holds
        # the rename handle on Windows. Its exit proves publication finished
        # and is the exited-bootstrap state this test is meant to exercise.
        assert parent.wait(timeout=10) == 0
        child_identity = process_ownership.read_owned_process(int(marker.read_text()))
        assert ledger.finish()['owned_process_cleanup_verified']
        assert report['process_job']['total_processes'] >= 2
        assert report['process_job']['active_processes'] == 0
        assert process_ownership.owned_process_state(child_identity) == 'dead'
        assert reader.poll() is None
    finally:
        ledger.finish()
        if child_identity is not None: process_ownership.terminate_owned_process(child_identity)
        for child in (parent, reader):
            if child.poll() is None: child.terminate()
            child.wait(timeout=30)


@pytest.mark.skipif(os.name != 'nt', reason='Windows parent lifetime ownership')
def test_descendant_birth_must_be_inside_held_parent_lifetime(monkeypatch):
    from contextlib import contextmanager
    ledger = module.ProcessLedger({})
    ledger.children = [(SimpleNamespace(pid=1, _handle=1), {})]
    lifetimes = {1:(100,200), 2:(90,None), 3:(210,None), 4:(150,None), 5:(150,None)}
    monkeypatch.setattr(module, 'processes', lambda: [dict(ProcessId=pid, ParentProcessId=1) for pid in (2,3,4,5)])
    monkeypatch.setattr(module, '_windows_lifetime', lambda handle: lifetimes[handle])
    monkeypatch.setattr(module, '_windows_parent', lambda handle: 99 if handle == 4 else 1)
    closed = []
    @contextmanager
    def handle(pid):
        try: yield None, pid
        finally: closed.append(pid)
    monkeypatch.setattr(process_ownership, '_owned_windows_handle', handle)
    monkeypatch.setattr(process_ownership, '_owned_windows_identity',
                        lambda kernel, handle, pid: dict(pid=pid, created_at=123, executable='owned.exe'))
    try:
        assert ledger._capture_descendants() == 1
        assert [row['pid'] for row in ledger.identities] == [5]
        assert closed == [2,3,4]
    finally:
        for context, _ in ledger.descendants.values(): context.__exit__(None,None,None)


def test_standalone_preference_runner_can_resolve_identity_helper():
    tools = Path(__file__).resolve().parents[1]/'tools'
    probe = ("import sys; sys.path.insert(0,sys.argv[1]); "
             "import run_preference_crash_native as runner; "
             "runner.ProcessLedger({}).add(dict(pid=123,created_at=123,executable='owned.exe'))")
    subprocess.run([sys.executable, '-I', '-c', probe, str(tools)], check=True, timeout=10,
                   capture_output=True, text=True)


@pytest.mark.skipif(os.name != 'nt', reason='Windows inherited job membership')
@pytest.mark.parametrize('entry', ['native', 'cli', 'plugin'])
def test_job_stops_grandchild_after_both_intermediates_exit(tmp_path, entry):
    import time
    marker = tmp_path/'grandchild.pid'
    leaf = 'import time; time.sleep(60)'
    middle = ('import pathlib,subprocess,sys; p=subprocess.Popen([sys.executable,"-c",'+repr(leaf)+']); '
              'marker=pathlib.Path('+repr(str(marker))+'); staged=marker.with_suffix(".tmp"); '
              'staged.write_text(str(p.pid)); staged.replace(marker)')
    root = 'import subprocess,sys; subprocess.run([sys.executable,"-c",'+repr(middle)+'],check=True)'
    command = [sys.executable, '-c', root]
    report = {}
    ledger = module.ProcessLedger(report)
    grandchild = None
    try:
        if entry == 'cli':
            ledger.run(command, timeout=10)
        elif entry == 'plugin':
            plugin = SimpleNamespace(subprocess=subprocess)
            with ledger.contain_spawns(plugin):
                helper = plugin.subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW)
            assert plugin.subprocess is subprocess
            helper.wait(timeout=10)
        else:
            ledger.spawn(command, creationflags=subprocess.CREATE_NO_WINDOW).wait(timeout=10)
        deadline = time.monotonic()+10
        while not marker.exists() and time.monotonic()<deadline: time.sleep(.02)
        grandchild = process_ownership.read_owned_process(int(marker.read_text()))
        assert process_ownership.owned_process_state(grandchild) == 'alive'
        assert ledger.finish()['owned_process_cleanup_verified']
        assert process_ownership.owned_process_state(grandchild) == 'dead'
        assert report['process_job']['total_processes'] >= 3
        assert report['process_job']['active_processes'] == 0
        assert report['process_job']['closed'] is True
    finally:
        ledger.finish()
        if grandchild is not None: process_ownership.terminate_owned_process(grandchild)


@pytest.mark.skipif(os.name != 'nt', reason='Windows kill-on-close job')
def test_job_owner_crash_does_not_leave_payload_running(tmp_path):
    import time
    marker, trigger = tmp_path/'child.pid', tmp_path/'exit-now'
    core = Path(__file__).resolve().parents[1]
    source = ("import sys,os,pathlib,time; sys.path[:0]=[sys.argv[1]+'/src',sys.argv[1]+'/tools']; "
              "from native_differential.processes import ProcessLedger; ledger=ProcessLedger({}); "
              "child=ledger.spawn([sys.executable,'-c','import time; time.sleep(60)']); "
              "marker=pathlib.Path(sys.argv[2]); staged=marker.with_suffix('.tmp'); "
              "staged.write_text(str(child.pid)); staged.replace(marker); "
              "exec('while not pathlib.Path(sys.argv[3]).exists(): time.sleep(.02)'); os._exit(0)")
    owner = subprocess.Popen([sys.executable, '-c', source, str(core), str(marker), str(trigger)],
                             creationflags=subprocess.CREATE_NO_WINDOW)
    identity = None
    try:
        deadline = time.monotonic()+10
        while not marker.exists() and time.monotonic()<deadline: time.sleep(.02)
        identity = process_ownership.read_owned_process(int(marker.read_text()))
        trigger.write_text('owned fixture exit')
        owner.wait(timeout=10)
        deadline = time.monotonic()+10
        while process_ownership.owned_process_state(identity) != 'dead' and time.monotonic()<deadline:
            time.sleep(.02)
        assert process_ownership.owned_process_state(identity) == 'dead'
    finally:
        if owner.poll() is None: owner.terminate()
        owner.wait(timeout=30)
        if identity is not None: process_ownership.terminate_owned_process(identity)


@pytest.mark.skipif(os.name != 'nt', reason='Real MCP Windows process factory')
def test_real_mcp_stdio_joins_populated_gate_job_before_server_execution(tmp_path):
    import asyncio
    import anyio
    from mcp import ClientSession, StdioServerParameters
    import mcp.client.stdio as stdio
    import time
    report = {}
    ledger = module.ProcessLedger(report)
    marker = tmp_path/'grandchild.pid'
    leaf, middle = tmp_path/'leaf.py', tmp_path/'middle.py'
    leaf.write_text("import os,pathlib,sys,time\nmarker=pathlib.Path(sys.argv[1])\n"
                    "staged=marker.with_suffix('.tmp')\nstaged.write_text(str(os.getpid()))\n"
                    "staged.replace(marker)\ntime.sleep(60)\n")
    middle.write_text("import subprocess,sys\nsubprocess.Popen([sys.executable,sys.argv[1],sys.argv[2]],"
                      "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n")
    server = tmp_path/'owned_mcp_server.py'
    server.write_text("import subprocess,sys\nfrom mcp.server.fastmcp import FastMCP\n"
        "server=FastMCP('owned-job-probe')\n@server.tool()\ndef spawn_descendant() -> bool:\n"
        "    subprocess.run([sys.executable," + repr(str(middle)) + "," + repr(str(leaf)) + ","
        + repr(str(marker)) + "],check=True,timeout=10,stdin=subprocess.DEVNULL,"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        "    return True\nserver.run()\n")
    original = stdio._create_platform_compatible_process
    async def exercise():
        parameters = StdioServerParameters(command=sys.executable,args=[str(server)],env=dict(os.environ))
        with (tmp_path/'mcp-stderr.txt').open('w') as errors:
            with anyio.fail_after(30):
                async with ledger.mcp_client(parameters,errlog=errors) as (reader,writer):
                    assert stdio._create_platform_compatible_process is original
                    async with ClientSession(reader,writer) as session:
                        await session.initialize()
                        result = await session.call_tool('spawn_descendant',{})
                        assert not result.isError
                        deadline = time.monotonic()+10
                        while not marker.exists() and time.monotonic()<deadline: await anyio.sleep(.02)
                        identity = process_ownership.read_owned_process(int(marker.read_text()))
                        ledger.add(identity)
                        assert ledger.job.proves_member(identity)
        return identity
    try:
        # Reproduce the native gate: this Job already had CLI members before MCP.
        ledger.run([sys.executable,'-c','pass'],timeout=10)
        identity = asyncio.run(exercise())
        assert process_ownership.owned_process_state(identity) == 'alive'
        assert ledger.finish()['owned_process_cleanup_verified']
        assert process_ownership.owned_process_state(identity) == 'dead'
        assert report['process_job']['total_processes'] >= 4
    finally:
        ledger.finish()
        assert stdio._create_platform_compatible_process is original


@pytest.mark.skipif(os.name != 'nt', reason='Windows exact Job membership')
def test_empty_job_proves_registered_descendant_exit_without_reused_pid_query(tmp_path, monkeypatch):
    import time
    report = {}
    ledger = module.ProcessLedger(report)
    marker = tmp_path/'child.pid'
    source = ("import subprocess,sys,pathlib,time; "
              "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
              "marker=pathlib.Path(sys.argv[1]); staged=marker.with_suffix('.tmp'); "
              "staged.write_text(str(child.pid)); staged.replace(marker); time.sleep(60)")
    try:
        ledger.spawn([sys.executable,'-c',source,str(marker)],creationflags=subprocess.CREATE_NO_WINDOW)
        deadline = time.monotonic()+10
        while not marker.exists() and time.monotonic()<deadline: time.sleep(.02)
        identity = process_ownership.read_owned_process(int(marker.read_text()))
        ledger.add(identity)
        assert any(row['identity'] == identity for row in report['job_process_members'])
        # Same PID/job, wrong creation identity cannot establish membership.
        assert not ledger.job.proves_member(dict(identity,created_at=identity['created_at']+1))
        monkeypatch.setattr(process_ownership,'owned_process_state',
                            lambda _: pytest.fail('Protected successor PID must not be queried'))
        monkeypatch.setattr(process_ownership,'terminate_owned_process',
                            lambda _: pytest.fail('Job membership already proves exit'))
        assert ledger.finish()['owned_process_cleanup_verified']
        assert any(row['identity'] == identity and row['method'] == 'verified_job_empty'
                   for row in report['process_exits'])
    finally:
        ledger.finish()


@pytest.mark.skipif(os.name != 'nt', reason='Windows exact Job membership')
def test_empty_job_does_not_prove_unrelated_record_dead(monkeypatch):
    report = {}
    ledger = module.ProcessLedger(report)
    outsider = subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],
                                creationflags=subprocess.CREATE_NO_WINDOW)
    identity = process_ownership.read_owned_process(outsider.pid)
    try:
        ledger.spawn([sys.executable,'-c','import time;time.sleep(60)'],
                     creationflags=subprocess.CREATE_NO_WINDOW)
        ledger.add(identity)
        assert not any(row['identity'] == identity for row in report['job_process_members'])
        with monkeypatch.context() as patch:
            patch.setattr(process_ownership,'owned_process_state',lambda _: 'unknown')
            patch.setattr(process_ownership,'terminate_owned_process',lambda _: False)
            result = ledger.finish()
        assert not result['owned_process_cleanup_verified']
        assert result['remaining_pids'] == [outsider.pid]
        assert outsider.poll() is None
    finally:
        if identity in ledger.identities: ledger.identities.remove(identity)
        ledger.finish()
        if outsider.poll() is None: outsider.terminate()
        outsider.wait(timeout=30)


@pytest.mark.skipif(os.name != 'nt', reason='Windows contained CLI pipes')
@pytest.mark.parametrize('cleanup_error', [False, True])
def test_timed_out_cli_reaps_descendant_that_holds_output_pipe(cleanup_error, monkeypatch):
    import time
    report = {}
    ledger = module.ProcessLedger(report)
    if cleanup_error:
        job = ledger._ensure_job()
        finish = job.finish
        def finish_then_fail():
            finish()
            raise OSError('secondary cleanup failure')
        monkeypatch.setattr(job, 'finish', finish_then_fail)
    source = ("import subprocess,sys,time; "
              "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
              "print('child started',flush=True); time.sleep(60)")
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            ledger.run([sys.executable,'-c',source],capture_output=True,text=True,timeout=2)
        assert time.monotonic()-started < 15
        assert report['process_job']['total_processes'] >= 2
        assert report['process_job']['active_processes'] == 0
        if cleanup_error:
            assert 'secondary cleanup failure' in report['process_cleanup_errors'][0]
            monkeypatch.setattr(job, 'finish', finish)
        assert ledger.finish()['owned_process_cleanup_verified']
    finally:
        if cleanup_error: monkeypatch.setattr(job, 'finish', finish)
        ledger.finish()


@pytest.mark.skipif(os.name != 'nt', reason='Windows suspended root assignment')
def test_failed_job_assignment_never_executes_payload(tmp_path, monkeypatch):
    import ctypes
    marker = tmp_path/'must-not-exist'
    ledger = module.ProcessLedger({})
    job = ledger._ensure_job()
    def refuse(*_):
        ctypes.set_last_error(5)
        return False
    monkeypatch.setattr(job.api, 'AssignProcessToJobObject', refuse)
    try:
        with pytest.raises(OSError):
            ledger.spawn([sys.executable, '-c', 'import pathlib,sys;pathlib.Path(sys.argv[1]).touch()', str(marker)])
        assert not marker.exists()
    finally:
        ledger.finish()


@pytest.mark.skipif(os.name != 'nt', reason='Windows safe candidate discovery')
def test_denied_candidate_does_not_hide_later_owned_child(monkeypatch):
    from contextlib import contextmanager
    ledger = module.ProcessLedger({})
    ledger.children = [(SimpleNamespace(pid=1, _handle=1), {})]
    monkeypatch.setattr(module, 'processes', lambda: [dict(ProcessId=pid, ParentProcessId=1) for pid in (2,3)])
    monkeypatch.setattr(module, '_windows_lifetime', lambda handle: (100,None))
    monkeypatch.setattr(module, '_windows_parent', lambda handle: 1)
    @contextmanager
    def handle(pid):
        if pid == 2: raise PermissionError(5,'denied')
        yield None,pid
    monkeypatch.setattr(process_ownership, '_owned_windows_handle', handle)
    monkeypatch.setattr(process_ownership, '_owned_windows_identity',
                        lambda kernel, handle, pid: dict(pid=pid, created_at=123, executable='owned.exe'))
    try:
        assert ledger._capture_descendants() == 1
        assert [row['pid'] for row in ledger.identities] == [3]
        assert ledger.report['process_discovery_warnings'][0]['pid'] == 2
    finally:
        for context,_ in ledger.descendants.values(): context.__exit__(None,None,None)


def test_preference_cleanup_preserves_original_phase_error(tmp_path, monkeypatch):
    import json
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'tools'))
    from tools import run_preference_crash_native as runner
    def fail_wait(**_): raise ValueError('original phase failure')
    def fail_finish(): raise OSError('secondary cleanup failure')
    child = SimpleNamespace(pid=123, returncode=0, poll=lambda:0, wait=fail_wait)
    def spawn(ledger, *_, **__):
        (tmp_path/'baseline.json').write_text('{}')
        ledger.job = SimpleNamespace(finish=fail_finish)
        return child
    monkeypatch.setattr(runner.ProcessLedger, 'spawn', spawn)
    monkeypatch.setattr(runner, 'cleanup', lambda _: dict(diagnostic_only=True,path_matches=[]))
    with pytest.raises(ValueError, match='original phase failure'):
        runner.run(tmp_path, dict(executable='owned.exe'))
    report = json.loads((tmp_path/'summary.json').read_text())
    assert 'original phase failure' in report['error']
    assert report['cleanup']['owned_process_cleanup_verified'] is False
