"""Real stop CLI must retain an unregistered wrapper handoff's ownership.

The owned Python processes only wait for fixture markers; no engine is started.
HTTP reservations, process identity checks, claims and session files are real.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from credential_helpers import agent_environment, provision, shim_request
from test_input_retirement_http import bridge
from vnflight import launch_execution as execution, process_ownership as ownership
from vnflight.credentials import CredentialError
from vnflight.launch_isolation import plan_launch
from vnflight.session_runtime import open_session
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


WORKER = '''import json, os, pathlib, subprocess, sys, time
base = pathlib.Path(__file__).parent
kind = os.environ['OWNED_STOP_FIXTURE_KIND']
if kind == 'wrapper' and '--child' not in sys.argv:
    child = subprocess.Popen([sys.executable, '-B', __file__, sys.argv[1], '--child'],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    # The child signals ready on its own; publish its pid only when complete.
    (base / 'child.tmp').write_text(json.dumps({'pid': child.pid}))
    (base / 'child.tmp').replace(base / 'child.json')
    marker = 'exit-wrapper'
else:
    marker = 'stop-child'
    (base / 'ready').touch()
until = time.monotonic() + 180
while time.monotonic() < until and not (base / marker).exists():
    time.sleep(.02)
'''


# Only isolate the claim directory and the census population. The native
# Toolhelp/identity/CIM readers remain real; ambient processes are not fixtures.
# Unknown-census cases inject only that observation, never process ownership.
CLI_BOOTSTRAP = '''import json, os, pathlib, sys
from vnflight import cli, launch_execution as execution, process_ownership as ownership
claim_dir, members, mode = sys.argv[1:4]
execution._install_claim_directory = lambda: pathlib.Path(claim_dir)
if os.name == 'nt':
    native_rows = ownership._windows_process_rows
    fixture_pids = set(json.loads(members)) | {os.getpid()}
    ownership._windows_process_rows = lambda: (
        row for row in native_rows() if row['pid'] in fixture_pids)
if mode == 'unknown':
    execution._native_state = lambda claim: 'unknown'
elif mode == 'denied':
    def denied(claim):
        raise PermissionError('fixture cleanup census denied')
    execution._native_state = denied
elif mode == 'late-unknown':
    observations = iter(('dead', 'unknown'))
    execution._native_state = lambda claim: next(observations)
sys.argv = ['vnflight'] + sys.argv[4:]
raise SystemExit(cli.main())
'''


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.02)
    assert predicate(), 'Owned fixture did not reach its expected state'


@pytest.fixture
def owned_launch(bridge, tmp_path, monkeypatch):
    claims = tmp_path / 'claims'
    monkeypatch.setattr(execution, '_install_claim_directory', lambda: claims)
    fixture_pids = {os.getpid()}
    if os.name == 'nt':
        native_rows = ownership._windows_process_rows
        monkeypatch.setattr(ownership, '_windows_process_rows', lambda: (
            row for row in native_rows() if row['pid'] in fixture_pids))
    sessions, launches = [], []

    def session(directory):
        peer = provision(bridge, 'owned-stop-handoff', claim=False)
        environment = agent_environment(peer, directory, os.environ)
        # Resolve the actually imported product, including parent-red runs.
        import vnflight
        environment['PYTHONPATH'] = os.pathsep.join((
            str(Path(vnflight.__file__).resolve().parent.parent),
            os.environ.get('PYTHONPATH', '')))
        environment['PYTHONDONTWRITEBYTECODE'] = '1'
        runtime = open_session(environment=environment, principal='agent')
        identity = peer.credential.binding.game_launch_id
        runtime.mutate(lambda doc: doc['reservations'][identity].update(status='pending'))
        sessions.append(runtime.path)
        return SimpleNamespace(peer=peer, environment=environment, runtime=runtime,
                               identity=identity)

    def start(kind):
        sdk, project = tmp_path / 'sdk', tmp_path / 'project'
        (sdk / 'renpy').mkdir(parents=True)
        (project / 'game').mkdir(parents=True)
        script = sdk / 'renpy.py'
        script.write_text(WORKER, encoding='utf-8')
        launch = session(tmp_path / 'agent')
        launch.sdk, launch.process, launch.child = sdk, None, None
        launches.append(launch)
        launch.plan = plan_launch('"{}" "{}"'.format(script, project),
            install_root=project, handoff='environment',
            environment={'OWNED_STOP_FIXTURE_KIND': kind})

        def spawn(argv, env):
            launch.process = subprocess.Popen(argv, env=dict(launch.environment, **env),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            fixture_pids.add(launch.process.pid)
            captured = ownership.read_owned_process(launch.process.pid)
            execution.record_plan_spawn(launch.runtime, launch.identity, captured)
            return launch.process.pid, ''

        execution.execute_plan(launch.plan, launch.runtime, launch.identity, spawn)
        wait_until(lambda: (sdk / 'ready').exists())
        if kind == 'wrapper':
            wait_until(lambda: (sdk / 'child.json').exists())
            child_pid = json.loads((sdk / 'child.json').read_text())['pid']
            launch.child = ownership.read_owned_process(child_pid)
            fixture_pids.add(child_pid)
            (sdk / 'exit-wrapper').touch()
            launch.process.wait(timeout=5)
        launch.record = launch.runtime.refresh()['reservations'][launch.identity]
        launch.claim = Path(launch.record['launch_resources']['claim'])
        launch.session = session

        def stop(mode='real'):
            result = subprocess.run([sys.executable, '-B', '-c', CLI_BOOTSTRAP,
                str(claims), json.dumps(sorted(fixture_pids)), mode,
                '--yes', '--json', '--session-file', str(launch.runtime.path),
                'stop', launch.identity], env=launch.environment, cwd=tmp_path,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding='utf-8', timeout=30,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            assert not result.stderr, result.stderr
            return result.returncode, json.loads(result.stdout)

        launch.stop = stop
        return launch

    try:
        yield start
    finally:
        for launch in launches:
            (launch.sdk / 'stop-child').touch()
            (launch.sdk / 'exit-wrapper').touch()
            if launch.process is not None:
                launch.process.communicate(timeout=5)
                assert launch.process.poll() is not None
            if launch.child is not None:
                wait_until(lambda: ownership.owned_process_state(launch.child) == 'dead')
        # Session envelopes contain ephemeral credentials, not test evidence.
        for path in sessions:
            Path(path).unlink(missing_ok=True)


def assert_retained(launch):
    saved = launch.runtime.refresh()['reservations'][launch.identity]
    assert saved['status'] == 'ended' and saved['cleanup_pending'] is True
    assert saved['process'] == launch.record['process']
    assert saved['launch_resources']['claim'] == str(launch.claim)
    assert launch.claim.exists()


def assert_retired(launch):
    saved = launch.runtime.refresh()['reservations'][launch.identity]
    assert saved['status'] == 'ended' and 'process' not in saved
    assert saved['launch_resources']['claim'] is None
    assert not launch.claim.exists()
    assert launch.runtime.reservation_status(launch.identity)[1]['state'] == 'ended'


@pytest.mark.parametrize('census', ['real', 'unknown'])
def test_cli_dead_wrapper_releases_slot_but_retains_live_handoff_claim(owned_launch, census):
    launch = owned_launch('wrapper')
    assert ownership.owned_process_state(launch.record['process']) == 'dead'
    assert ownership.owned_process_state(launch.child) == 'alive'
    recovery = execution.claim_recovery(execution._read_install_claim(launch.claim),
                                        owner_cleanup=True)
    assert recovery['reclaimable'] is False and recovery['blockers']['runtime'] == 'alive'

    code, result = launch.stop(census)
    # The handoff may outlive the stop: the one unconfirmed stop result.
    assert code == 3 and result['success'] is False
    assert result['reason'] == 'stop_cleanup_unconfirmed' and result['stop_phase'] == 'after_signal'
    assert len(result['warnings']) == 1 and 'claim' in result['warnings'][0]
    assert ownership.owned_process_state(launch.child) == 'alive'
    assert_retained(launch)
    assert launch.runtime.reservation_status(launch.identity)[1]['state'] == 'ended'

    second = launch.session(launch.sdk.parent / 'second-agent')
    spawned = []
    with pytest.raises(CredentialError, match='claimed|claim|exclusive'):
        execution.execute_plan(launch.plan, second.runtime, second.identity,
            lambda *args: spawned.append(args))
    assert spawned == [] and ownership.owned_process_state(launch.child) == 'alive'

    (launch.sdk / 'stop-child').touch()
    wait_until(lambda: ownership.owned_process_state(launch.child) == 'dead')
    code, result = launch.stop()
    assert code == 0 and result['success'] is True
    assert_retired(launch)
    code, result = launch.stop()
    assert code == 0 and result['success'] is True


def test_cli_registered_direct_process_stops_with_exact_identity_despite_unknown_census(owned_launch):
    launch = owned_launch('direct')
    peer = launch.peer
    code, registered = shim_request(peer, 'POST', peer.bridge_url + '/slots/assign', dict(
        game_id=peer.fixture_game_id, game_pid=launch.process.pid,
        launch_id=launch.identity, shim_instance=peer.fixture_shim_instance,
        shim_protocol_version=SHIM_PROTOCOL_VERSION))
    assert code == 200, registered
    code, status = launch.runtime.reservation_status(launch.identity)
    assert code == 200 and status['game_process'] == launch.record['process']
    assert status['process_verified'] is True
    execution.confirm_plan_process(launch.runtime, launch.identity, status['game_process'])
    launch.runtime.mutate(lambda doc: doc['reservations'][launch.identity].update(status='claimed'))

    code, result = launch.stop('unknown')
    assert code == 0 and result['success'] is True
    assert ownership.owned_process_state(launch.record['process']) == 'dead'
    assert_retired(launch)


@pytest.mark.parametrize('census', ['unknown', 'denied'])
def test_cli_reports_unknown_cleanup_as_warning_after_slot_release(owned_launch, census):
    launch = owned_launch('wrapper')
    (launch.sdk / 'stop-child').touch()
    wait_until(lambda: ownership.owned_process_state(launch.child) == 'dead')
    code, result = launch.stop(census)
    # An unverifiable claim census cannot confirm the exit.
    assert code == 3 and result['success'] is False
    assert result['reason'] == 'stop_cleanup_unconfirmed' and result['stop_phase'] == 'after_signal'
    assert len(result['warnings']) == 1 and 'claim' in result['warnings'][0]
    assert_retained(launch)
    assert launch.runtime.reservation_status(launch.identity)[1]['state'] == 'ended'
    code, result = launch.stop()
    assert code == 0 and result['success'] is True
    assert_retired(launch)


@pytest.mark.real_connection_owner
def test_registration_naming_a_foreign_process_is_refused_and_stop_spares_it(owned_launch):
    # The shim holds this launch's secret but names a process it is not: a
    # compatibility layer's own process ID, or a wrong report. The bridge
    # refuses, and stop never signals that process.
    foreign = subprocess.Popen(
        ['C:/Windows/System32/PING.EXE', '-n', '120', '127.0.0.1'] if os.name == 'nt' else ['sleep', '120'],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        launch = owned_launch('direct')
        peer = launch.peer
        code, refused = shim_request(peer, 'POST', peer.bridge_url + '/slots/assign', dict(
            game_id=peer.fixture_game_id, game_pid=foreign.pid, launch_id=launch.identity,
            shim_instance=peer.fixture_shim_instance, shim_protocol_version=SHIM_PROTOCOL_VERSION))
        assert code == 403 and refused['error'] == 'registration_process_unverified', refused
        assert 'does not belong to the reported game process' in refused['remediation']
        code, status = launch.runtime.reservation_status(launch.identity)
        assert code == 200 and status['state'] != 'claimed' and 'game_process' not in status
        launch.stop()
        assert foreign.poll() is None
    finally:
        if foreign.poll() is None:
            foreign.kill()
            foreign.wait(timeout=30)
