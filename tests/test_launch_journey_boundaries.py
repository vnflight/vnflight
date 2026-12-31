"""A failed launch must not start a disabled handoff or hide its cleanup slot."""
import argparse
import json
import time

import pytest

from test_session_launch import launch_fixture
from test_session_runtime import running_bridge, sleepers
from vnflight import cli, lib, session_runtime
from vnflight.credentials import CredentialError


def install_store(tmp_path, *, always_on, command='steam://rungameid/1'):
    (tmp_path / 'Owned/game').mkdir(parents=True)
    (tmp_path / 'Owned/owned.exe').touch()
    (tmp_path / 'vnflight.rpy').write_text('# owned shim\n' + lib._ALWAYS_ON_FROM + '\n', encoding='utf-8')
    (tmp_path / 'vnflight.json').write_text(json.dumps({'games': {'owned': {
        'name': 'Owned fixture', 'game_dir': 'Owned', 'launch': command}}}), encoding='utf-8')
    args = argparse.Namespace(game='owned', games_dir=str(tmp_path), yes=True,
        always_on=always_on, no_mods=True, create_game_dir=False, json=False, quiet=False)
    assert cli.cmd_install_shim(args, None) == 0
    return tmp_path / 'Owned/game'


@pytest.mark.parametrize('command', ['steam://rungameid/1', '"steam://rungameid/1"', 'goggalaxy://openGameView/1'])
@pytest.mark.parametrize('always_on', [False, True])
def test_store_activation_is_checked_before_bridge_creation(tmp_path, command, always_on):
    install_store(tmp_path, always_on=always_on, command=command)
    if always_on:
        assert session_runtime.prepare_session_launch('owned', str(tmp_path))['store_launch']
    else:
        with pytest.raises(CredentialError, match='install-shim owned --always-on'):
            session_runtime.prepare_session_launch('owned', str(tmp_path))


def test_store_activation_requires_a_matching_receipt(tmp_path):
    game = install_store(tmp_path, always_on=True)
    (game / lib.INSTALL_RECEIPT_NAME).unlink()
    with pytest.raises(CredentialError, match='always-on'):
        session_runtime.prepare_session_launch('owned', str(tmp_path))


def test_a_store_launch_save_slot_names_the_owner_of_shared_saves(tmp_path):
    # A store client cannot be handed private storage: the save slot names
    # whose saves these are in the game's own folder, not a refusal.
    install_store(tmp_path, always_on=True)
    prepared = session_runtime.prepare_session_launch('owned', str(tmp_path), isolated=True)
    assert prepared['owner_only'] and prepared['store_launch']
    env, parts, _debug = session_runtime.prepare_launch_options(
        prepared, 'http://127.0.0.1:9', save_slot='Agent-A', isolation_root=str(tmp_path / 'data'))
    assert env['VNFLIGHT_SAVE_OWNER'] == 'agent-a' and 'VNFLIGHT_SAVE_SLOT' not in env
    assert 'RENPY_PATH_TO_SAVES' not in env
    # Without a save slot nothing names an owner; the shim uses its default.
    prepared = session_runtime.prepare_session_launch('owned', str(tmp_path))
    assert not prepared['owner_only']
    env, parts, _debug = session_runtime.prepare_launch_options(prepared, 'http://127.0.0.1:9')
    assert 'VNFLIGHT_SAVE_OWNER' not in env


def test_environment_launch_can_keep_explicit_activation_off(tmp_path):
    install_store(tmp_path, always_on=False, command='Owned/owned.exe')
    assert not session_runtime.prepare_session_launch('owned', str(tmp_path))['store_launch']


def test_failed_postspawn_launch_returns_its_slot_and_cleanup_identity(launch_fixture):
    fx = launch_fixture
    fx.mode = 'bad_protocol'
    diagnostics = {}
    ok, message, slot = fx.launch(diagnostics=diagnostics)
    identity, record = fx.runtime.selected()
    assert not ok and 'registration failed' in message
    assert slot == record['slot_id'] and diagnostics['slot_id'] == slot
    assert diagnostics['partial_launch'] is True
    assert diagnostics['launch_id'] == identity
    assert fx.process.poll() is None
    assert record['process'] and record['launch_resources']['claim']


def _crash_after_spawn(fx, monkeypatch):
    original = lib._launch_subprocess
    def crash(*args, **kwargs):
        pid, error = original(*args, **kwargs)
        fx.process.kill()  # Exact child created and retained by this test fixture.
        fx.process.wait(timeout=30)
        return pid, error
    monkeypatch.setattr(lib, '_launch_subprocess', crash)
    return original


def test_crashed_owned_launch_is_reported_without_waiting_for_registration(launch_fixture, monkeypatch):
    fx = launch_fixture
    fx.mode = 'no_claim'
    _crash_after_spawn(fx, monkeypatch)
    # The crash hook waits for the child to exit. Measure the registration
    # loop against its own clock, independent of OS census and cleanup costs.
    before = fx.clock.monotonic()
    diagnostics = {}
    ok, message, slot = fx.launch(connect_timeout=30, diagnostics=diagnostics)
    assert fx.clock.monotonic() - before < 10
    assert not ok
    assert 'exited before registering' in message and 'log' in message
    assert 'stale shim' not in message


def test_a_launch_that_saw_its_game_exit_finishes_the_cleanup(launch_fixture, monkeypatch):
    """The launch saw its process and claim census dead: it finishes the
    cleanup then, so neither stop nor the next launch is left with a claim
    that a later census may never confirm."""
    from vnflight import launch_execution
    fx = launch_fixture
    # Both launches share this bridge: a slow first one must not end its idle life.
    fx.server.shutdown_grace_seconds = 300
    fx.mode = 'no_claim'
    original = _crash_after_spawn(fx, monkeypatch)
    diagnostics = {}
    ok, message, slot = fx.launch(connect_timeout=30, diagnostics=diagnostics)
    identity, record = fx.runtime.selected()
    assert not ok and slot is None and 'partial_launch' not in diagnostics
    assert 'were released' in message and 'use stop' not in message and '..' not in message
    assert record['status'] == 'ended' and not record.get('cleanup_pending')
    assert 'process' not in record and not (record.get('launch_resources') or {}).get('claim')
    # A later census that cannot read every process row no longer matters.
    monkeypatch.setattr(launch_execution, 'runtime_process_state', lambda *a, **k: 'unknown')
    monkeypatch.setattr(lib, '_launch_subprocess', original)
    fx.mode = 'ready'
    ok, message, slot = fx.launch(connect_timeout=30)
    assert ok and slot is not None, message


def test_an_unconfirmed_launch_cleanup_is_left_to_stop(launch_fixture, monkeypatch):
    """The census proved the exit, but stop's own check, a moment later,
    cannot (a process it cannot read started in between): the launch keeps
    the slot and says to stop; the row already carries the unverified
    obligation an operator can abandon. A census that cannot prove the exit
    in the first place leaves the launch waiting for a possible runtime
    child instead (test_dead_wrapper_is_not_proof_its_child_game_exited)."""
    from vnflight import launch_execution
    fx = launch_fixture
    fx.mode = 'no_claim'
    _crash_after_spawn(fx, monkeypatch)
    monkeypatch.setattr(launch_execution, 'stopped_plan_cleanup_uncertain', lambda *a, **k: True)
    diagnostics = {}
    ok, message, slot = fx.launch(connect_timeout=30, diagnostics=diagnostics)
    identity, record = fx.runtime.selected()
    assert not ok and slot == record['slot_id'] and diagnostics['partial_launch'] is True
    assert 'exited before registering' in message and 'use stop' in message
    assert record.get('cleanup_pending') is True


def test_dead_wrapper_is_not_proof_its_child_game_exited(launch_fixture, monkeypatch):
    from vnflight import launch_execution
    fx = launch_fixture
    fx.mode = 'no_claim'
    original = lib._launch_subprocess
    def wrapper_exit(*args, **kwargs):
        pid, error = original(*args, **kwargs)
        fx.process.kill()
        fx.process.wait(timeout=30)
        return pid, error
    monkeypatch.setattr(lib, '_launch_subprocess', wrapper_exit)
    # The same cleanup authority used by stop says a handoff may still be alive.
    # A dead captured launcher alone must never override that result.
    monkeypatch.setattr(launch_execution, 'check_plan_cleanup', lambda *a, **kw: False)
    ok, message, slot = fx.launch(connect_timeout=.2)
    assert not ok and slot is not None and 'may still be starting' in message
    assert 'exited before registering' not in message


def _direct_python_exe() -> str:
    """Single-process runtime binary on Windows CPython venvs (no extra launcher stub)."""
    import os
    import sys

    if os.name == "nt" and sys.implementation.name == "cpython" and sys.prefix != sys.base_prefix:
        return sys._base_executable
    return sys.executable


def _direct_python_env() -> dict:
    import os
    import sys

    env = dict(os.environ)
    if os.name == "nt" and sys.implementation.name == "cpython" and sys.prefix != sys.base_prefix:
        env["__PYVENV_LAUNCHER__"] = sys.executable
    return env


_ENGINE_LAUNCHER = (
    "import os, subprocess, sys\n"
    "_exe = sys._base_executable if (os.name == 'nt' and sys.implementation.name == 'cpython' and sys.prefix != sys.base_prefix) else sys.executable\n"
    "_env = dict(os.environ, __PYVENV_LAUNCHER__=sys.executable) if _exe != sys.executable else None\n"
    "engine = subprocess.Popen([_exe, '-c', 'import time; time.sleep(120)'],\n"
    "                          env=_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "print(engine.pid, flush=True)\n"
    "sys.stdin.readline()\n")


def test_the_engine_a_launcher_started_is_stopped_with_it(launch_fixture, monkeypatch, fixture_census_pids):
    """A Ren'Py 6.99 renpy.exe starts the engine and exits. A game that never
    registers runs on as that child: stop must end it, and launch work again."""
    import subprocess
    from vnflight import launch_execution
    from vnflight.process_ownership import (capture_spawned_process, owned_process_state,
                                            read_owned_process, terminate_owned_process)
    fx = launch_fixture
    fx.server.shutdown_grace_seconds = 600  # Stop leaves the bridge empty until the relaunch.
    fx.mode = 'no_claim'
    spawned = {}
    # A process this test starts beside the launcher: never the launch's.
    bystander = subprocess.Popen([_direct_python_exe(), '-c', 'import time; time.sleep(120)'],
                                 env=_direct_python_env(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    fixture_census_pids.add(bystander.pid)

    def launcher(parts, **kwargs):
        process = subprocess.Popen([_direct_python_exe(), '-c', _ENGINE_LAUNCHER],
                                   env=_direct_python_env(),
                                   stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                   start_new_session=True)  # As _launch_subprocess starts it on POSIX.
        kwargs.setdefault('retain', []).append(process)  # The launch holds the spawn handle, as for a real spawn.
        fixture_census_pids.add(process.pid)
        identity = capture_spawned_process(process)
        kwargs['on_spawn'](identity)
        spawned['engine'] = read_owned_process(int(process.stdout.readline()))
        fixture_census_pids.add(spawned['engine']['pid'])
        process.stdin.write('exit\n')
        process.stdin.flush()
        deadline = time.monotonic() + 10
        # Never poll(): that would reap the launcher and free its PID.
        while owned_process_state(identity) == 'alive' and time.monotonic() < deadline:
            time.sleep(.05)
        return process.pid, ''
    fixture_spawn = lib._launch_subprocess
    monkeypatch.setattr(lib, '_launch_subprocess', launcher)
    # The real engine runs from the claimed runtime, so the claim's census
    # finds it alive; this fixture's engine is a plain interpreter.
    check = launch_execution.check_plan_cleanup
    monkeypatch.setattr(launch_execution, 'check_plan_cleanup', lambda *a, **kw: False)
    try:
        ok, message, slot = fx.launch(connect_timeout=1)
        assert not ok and 'may still be starting' in message, message
        identity, record = fx.runtime.selected()
        engine = spawned['engine']
        assert owned_process_state(engine) == 'alive'
        assert [child['pid'] for child in record.get('launched_children', [])] == [engine['pid']], record
        monkeypatch.setattr(launch_execution, 'check_plan_cleanup', check)
        session_runtime.stop_reservation(fx.runtime, identity, quit_wait=0, retained_raises=True, warnings=[])
        assert owned_process_state(engine) == 'dead'
        assert bystander.poll() is None
        saved = fx.runtime.refresh()['reservations'][identity]
        assert saved['status'] == 'ended' and 'launched_children' not in saved
        assert not (saved.get('launch_resources') or {}).get('claim')
        monkeypatch.setattr(lib, '_launch_subprocess', fixture_spawn)
        fx.mode = 'ready'
        ok, message, slot = fx.launch(connect_timeout=30)
        assert ok and slot is not None, message
    finally:
        if 'engine' in spawned:
            terminate_owned_process(spawned['engine'])  # The exact child this test's launcher started.
        bystander.kill()
        bystander.wait(timeout=30)


def _start_engine_launcher(kwargs, spawned):
    """A launcher process that starts an engine child; it exits on end_launcher()."""
    import subprocess
    from vnflight.process_ownership import capture_spawned_process, read_owned_process
    process = subprocess.Popen([_direct_python_exe(), '-c', _ENGINE_LAUNCHER],
                               env=_direct_python_env(),
                               stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                               start_new_session=True)  # As _launch_subprocess starts it on POSIX.
    kwargs.setdefault('retain', []).append(process)  # The launch holds the spawn handle, as for a real spawn.
    spawned['launcher'] = identity = capture_spawned_process(process)
    kwargs['on_spawn'](identity)
    spawned['engine'] = read_owned_process(int(process.stdout.readline()))
    def end_launcher():
        from vnflight.process_ownership import owned_process_state
        process.stdin.write('exit\n')
        process.stdin.flush()
        deadline = time.monotonic() + 10
        # Never poll(): that would reap the launcher and free its PID.
        while owned_process_state(identity) == 'alive' and time.monotonic() < deadline:
            time.sleep(.05)
    spawned['end_launcher'] = end_launcher
    return process


def _end_engine_launch(spawned):
    from vnflight.process_ownership import terminate_owned_process
    for name in ('engine', 'launcher'):
        if name in spawned:
            terminate_owned_process(spawned[name])  # The exact processes this test's launcher started.


def test_a_rejected_registration_records_the_engine_for_stop(launch_fixture, monkeypatch):
    """The engine a launcher started registers with a shim the bridge refuses.
    The launch gives up on it, but the engine runs on: stop must end it."""
    from credential_helpers import shim_request
    from vnflight.process_ownership import owned_process_state
    fx = launch_fixture
    spawned = {}

    def launcher(parts, **kwargs):
        process = _start_engine_launcher(kwargs, spawned)
        identity, record = fx.runtime.selected()
        client = fx.runtime.client()
        client.fixture_shim_token = kwargs['environment']['VNFLIGHT_SHIM_TOKEN']
        code, result = shim_request(client, 'POST', fx.runtime.binding.bridge_url + '/slots/assign', {
            'game_id': record['game_id'], 'game_pid': spawned['engine']['pid'], 'launch_id': identity,
            'shim_protocol_version': -1, 'shim_instance': 'fixture-shim'})
        assert code == 409, result
        return process.pid, ''
    monkeypatch.setattr(lib, '_launch_subprocess', launcher)
    try:
        ok, message, slot = fx.launch(connect_timeout=30)
        assert not ok and 'registration failed' in message, message
        identity, record = fx.runtime.selected()
        engine = spawned['engine']
        assert owned_process_state(engine) == 'alive'
        assert engine['pid'] in [child['pid'] for child in record.get('launched_children', [])], record
        session_runtime.stop_reservation(fx.runtime, identity, quit_wait=0, release_install=False, warnings=[])
        assert owned_process_state(engine) == 'dead'
        assert owned_process_state(spawned['launcher']) == 'dead'
    finally:
        _end_engine_launch(spawned)


@pytest.mark.parametrize('launcher_exits', ['at_once', 'at_the_deadline'])
def test_a_live_launched_engine_vetoes_the_automatic_cleanup(launch_fixture, monkeypatch, launcher_exits):
    """A wrapper starts the engine outside the installation's census scope and
    exits normally. The census then finds nothing, but the engine is recorded
    and alive: it is the run's game, maybe still starting, never killed for
    'exited before registering'. Checked where the launcher's exit is seen
    while polling, and where it is first seen at the deadline."""
    from test_session_launch import WaitClock
    from vnflight.process_ownership import owned_process_state
    fx = launch_fixture
    fx.mode = 'no_claim'
    spawned = {}
    timeout = 1
    clock = WaitClock()

    class Clock:
        """Ends the launcher in the wait's last sleep, so the deadline check is the first to see it."""
        deadline = None

        def monotonic(self):
            return clock.monotonic()

        def sleep(self, seconds):
            clock.sleep(seconds)
            if self.deadline is not None and clock.monotonic() >= self.deadline and 'end_launcher' in spawned:
                spawned.pop('end_launcher')()

        def __getattr__(self, name):
            return getattr(time, name)
    timer = Clock()
    monkeypatch.setattr(session_runtime, 'time', timer)

    def launcher(parts, **kwargs):
        process = _start_engine_launcher(kwargs, spawned)
        if launcher_exits == 'at_once':
            spawned.pop('end_launcher')()
        else:
            timer.deadline = clock.monotonic() + timeout  # The launch's deadline: its clock moves only in sleeps.
        return process.pid, ''
    monkeypatch.setattr(lib, '_launch_subprocess', launcher)
    try:
        ok, message, slot = fx.launch(connect_timeout=timeout)
        assert 'end_launcher' not in spawned  # The launcher has exited.
        assert not ok and slot is not None and 'may still be starting' in message, message
        assert 'exited before registering' not in message
        engine = spawned['engine']
        assert owned_process_state(engine) == 'alive'
        identity, record = fx.runtime.selected()
        assert engine['pid'] in [child['pid'] for child in record.get('launched_children', [])], record
        session_runtime.stop_reservation(fx.runtime, identity, quit_wait=0, release_install=False, warnings=[])
        assert owned_process_state(engine) == 'dead'
    finally:
        _end_engine_launch(spawned)


_LATE_ENGINE_LAUNCHER = (
    "import os, subprocess, sys\n"
    "sys.stdin.readline()\n"
    "_exe = sys._base_executable if (os.name == 'nt' and sys.implementation.name == 'cpython' and sys.prefix != sys.base_prefix) else sys.executable\n"
    "_env = dict(os.environ, __PYVENV_LAUNCHER__=sys.executable) if _exe != sys.executable else None\n"
    "engine = subprocess.Popen([_exe, '-c', 'import time; time.sleep(120)'],\n"
    "                          env=_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "print(engine.pid, flush=True)\n"
    "sys.stdin.readline()\n")


def test_stop_ends_the_engine_a_running_launcher_started_after_the_launch(launch_fixture, monkeypatch):
    """The launch returned while its launcher still ran and had started
    nothing; the launcher then starts the engine. Stop, which holds no spawn
    handle, ends the engine with the launcher: a launcher alive after the
    census proves its PID was its own."""
    import subprocess
    import sys
    from vnflight.process_ownership import capture_spawned_process, owned_process_state, read_owned_process
    fx = launch_fixture
    fx.mode = 'no_claim'
    spawned = {}
    bystander = subprocess.Popen([_direct_python_exe(), '-c', 'import time; time.sleep(120)'],
                                 env=_direct_python_env(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def launcher(parts, **kwargs):
        process = subprocess.Popen([_direct_python_exe(), '-c', _LATE_ENGINE_LAUNCHER],
                                   env=_direct_python_env(),
                                   stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                   start_new_session=True)  # As _launch_subprocess starts it on POSIX.
        spawned['process'] = process
        spawned['launcher'] = identity = capture_spawned_process(process)
        kwargs['on_spawn'](identity)
        return process.pid, ''
    monkeypatch.setattr(lib, '_launch_subprocess', launcher)
    try:
        ok, message, slot = fx.launch(connect_timeout=.4)
        assert not ok and 'may still be starting' in message, message
        identity, record = fx.runtime.selected()
        assert not record.get('launched_children'), record
        process = spawned['process']
        process.stdin.write('start\n')
        process.stdin.flush()
        spawned['engine'] = engine = read_owned_process(int(process.stdout.readline()))
        session_runtime.stop_reservation(fx.runtime, identity, quit_wait=0, release_install=False, warnings=[])
        assert owned_process_state(spawned['launcher']) == 'dead'
        assert owned_process_state(engine) == 'dead'
        assert bystander.poll() is None
    finally:
        _end_engine_launch(spawned)
        bystander.kill()
        bystander.wait(timeout=30)


def test_stop_ends_an_engine_the_launcher_starts_after_stops_census(launch_fixture, monkeypatch):
    """The launcher starts the engine after stop read its children but before
    stop ended it. Stop ends the launcher while holding its PID, then reads
    its children once more by parentage, so that engine ends with it.
    POSIX has no hold for a process another client started (held_owned_process
    yields False there); the hold is granted here so the same order runs on
    every host, where the launcher's session names its children."""
    import contextlib
    import os
    import subprocess
    import sys
    from vnflight import launch_execution
    from vnflight.process_ownership import capture_spawned_process, owned_process_state, read_owned_process
    fx = launch_fixture
    fx.mode = 'no_claim'
    spawned = {}
    bystander = subprocess.Popen([_direct_python_exe(), '-c', 'import time; time.sleep(120)'],
                                 env=_direct_python_env(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def launcher(parts, **kwargs):
        process = subprocess.Popen([_direct_python_exe(), '-c', _LATE_ENGINE_LAUNCHER],
                                   env=_direct_python_env(),
                                   stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                   start_new_session=True)  # As _launch_subprocess starts it on POSIX.
        spawned['process'] = process
        spawned['launcher'] = identity = capture_spawned_process(process)
        kwargs['on_spawn'](identity)
        return process.pid, ''
    monkeypatch.setattr(lib, '_launch_subprocess', launcher)
    record_children = launch_execution.record_launcher_children
    censuses = []

    hold = session_runtime.held_owned_process if os.name == 'nt' else lambda _: contextlib.nullcontext(True)
    active = []

    @contextlib.contextmanager
    def held(record):
        with hold(record) as pinned:
            active.append(record)
            try:
                yield pinned
            finally:
                active.pop()

    def census_then_start_engine(runtime, identity, owned, *, handle_held):
        assert active == [owned], "a Linux launcher could fork after an unprotected census"
        children = record_children(runtime, identity, owned, handle_held=handle_held)
        censuses.append((handle_held, [child['pid'] for child in children]))
        if 'engine' not in spawned:  # The race: right after stop's first census.
            process = spawned['process']
            process.stdin.write('start\n')
            process.stdin.flush()
            spawned['engine'] = read_owned_process(int(process.stdout.readline()))
        return children
    monkeypatch.setattr(session_runtime, 'held_owned_process', held)
    try:
        ok, message, slot = fx.launch(connect_timeout=.4)
        assert not ok and 'may still be starting' in message, message
        identity, record = fx.runtime.selected()
        assert not record.get('launched_children'), record
        monkeypatch.setattr(launch_execution, 'record_launcher_children', census_then_start_engine)
        session_runtime.stop_reservation(fx.runtime, identity, quit_wait=0, release_install=False, warnings=[])
        engine = spawned['engine']
        assert censuses == [(False, []), (True, [engine['pid']])], censuses
        assert owned_process_state(spawned['launcher']) == 'dead'
        assert owned_process_state(engine) == 'dead'
        assert bystander.poll() is None
    finally:
        _end_engine_launch(spawned)
        bystander.kill()
        bystander.wait(timeout=30)


def test_cli_preserves_slot_on_postspawn_failure(monkeypatch, capsys):
    def fail(*args, diagnostics, **kwargs):
        diagnostics.update(partial_launch=True, slot_id=17, launch_id='owned-launch')
        return False, 'Game exited before registering; inspect its logs.', 17
    monkeypatch.setattr(cli, 'launch_game', fail)
    args = argparse.Namespace(game='owned', bridge='http://127.0.0.1:1', games_dir=None,
        json=True, quiet=True)
    assert cli.cmd_launch(args, None) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['slot_id'] == 17 and result['partial_launch'] is True
    assert result['launch_id'] == 'owned-launch'


_TWO_HOP_LATE_LAUNCHER = (
    "import os, subprocess, sys\n"
    "_exe = sys._base_executable if (os.name == 'nt' and sys.implementation.name == 'cpython' and sys.prefix != sys.base_prefix) else sys.executable\n"
    "_env = dict(os.environ, __PYVENV_LAUNCHER__=sys.executable) if _exe != sys.executable else None\n"
    "_inner = (\n"
    "    'import os, subprocess, sys\\n'\n"
    "    'print(os.getpid(), flush=True)\\n'\n"
    "    'sys.stdin.readline()\\n'\n"
    "    'e = subprocess.Popen([sys.argv[1], \"-c\", \"import time; time.sleep(120)\"], '\n"
    "    'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\\n'\n"
    "    'print(e.pid, flush=True)\\n'\n"
    "    'sys.stdin.readline()\\n'\n"
    ")\n"
    "mid = subprocess.Popen([_exe, '-c', _inner, _exe], env=_env, stdin=sys.stdin, stdout=sys.stdout, stderr=subprocess.DEVNULL)\n"
    "mid.wait()\n"
)


def test_stop_ends_grandchild_started_by_tracked_intermediate_after_first_census(
    launch_fixture,
    monkeypatch,
):
    """When a multi-hop launcher's live intermediate child spawns the engine
    after stop's initial census, holding the intermediate's handle across
    termination catches and terminates the grandchild too."""
    import contextlib
    import os
    import subprocess
    from vnflight import launch_execution
    from vnflight.process_ownership import (
        capture_spawned_process,
        owned_process_state,
        read_owned_process,
        terminate_owned_process,
    )

    fx = launch_fixture
    fx.mode = "no_claim"
    spawned: dict = {}
    if os.name != "nt":
        monkeypatch.setattr(session_runtime, "held_owned_process", lambda _: contextlib.nullcontext(True))

    def launcher(parts, **kwargs):
        process = subprocess.Popen(
            [_direct_python_exe(), "-c", _TWO_HOP_LATE_LAUNCHER],
            env=_direct_python_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        spawned["process"] = process
        spawned["launcher"] = identity = capture_spawned_process(process)
        kwargs["on_spawn"](identity)
        spawned["mid"] = read_owned_process(int(process.stdout.readline()))
        return process.pid, ""

    monkeypatch.setattr(lib, "_launch_subprocess", launcher)
    real_record = launch_execution.record_launcher_children

    def census_then_mid_spawns_engine(runtime, identity, owned, *, handle_held):
        children = real_record(runtime, identity, owned, handle_held=handle_held)
        if not handle_held and "engine" not in spawned:
            proc = spawned["process"]
            proc.stdin.write("start\n")
            proc.stdin.flush()
            spawned["engine"] = read_owned_process(int(proc.stdout.readline()))
        return children

    try:
        ok, message, _ = fx.launch(connect_timeout=0.4)
        assert not ok and "may still be starting" in message, message
        identity, _ = fx.runtime.selected()
        monkeypatch.setattr(
            launch_execution,
            "record_launcher_children",
            census_then_mid_spawns_engine,
        )
        session_runtime.stop_reservation(
            fx.runtime,
            identity,
            quit_wait=0,
            release_install=False,
            warnings=[],
        )
        assert owned_process_state(spawned["launcher"]) == "dead"
        assert owned_process_state(spawned["mid"]) == "dead"
        assert owned_process_state(spawned["engine"]) == "dead"
    finally:
        for key in ("engine", "mid", "launcher"):
            if key in spawned:
                terminate_owned_process(spawned[key])


@pytest.mark.parametrize(
    "root_exited,record_error,use_built_artifact",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, False, True),
    ],
)
def test_stop_ends_grandchild_started_after_last_root_census(
    launch_fixture,
    monkeypatch,
    root_exited,
    record_error,
    use_built_artifact,
):
    """A tracked intermediate remains protected after every root census,
    including when the original launcher has already exited, when saving the
    newly discovered grandchild transiently fails, and when executed through
    the built single-file dist/vnflight.py runtime."""
    import os
    from pathlib import Path
    import runpy
    import subprocess
    from vnflight import launch_execution
    from vnflight.credentials import build_child_env
    from vnflight.process_ownership import (
        capture_spawned_process,
        owned_process_state,
        read_owned_process,
        terminate_owned_process,
    )

    fx = launch_fixture
    fx.mode = "no_claim"
    spawned: dict = {}

    def launcher(parts, **kwargs):
        process = subprocess.Popen(
            [_direct_python_exe(), "-c", _TWO_HOP_LATE_LAUNCHER],
            env=_direct_python_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        kwargs["retain"].append(process)
        spawned["process"] = process
        spawned["launcher"] = identity = capture_spawned_process(process)
        kwargs["on_spawn"](identity)
        spawned["mid"] = read_owned_process(int(process.stdout.readline()))
        return process.pid, ""

    monkeypatch.setattr(lib, "_launch_subprocess", launcher)

    def _spawn_late_engine() -> None:
        if "engine" not in spawned:
            proc = spawned["process"]
            proc.stdin.write("start\n")
            proc.stdin.flush()
            spawned["engine"] = read_owned_process(int(proc.stdout.readline()))

    try:
        ok, message, _ = fx.launch(connect_timeout=0.4)
        assert not ok and "may still be starting" in message, message
        identity, _ = fx.runtime.selected()
        assert spawned["mid"] in fx.runtime.refresh()["reservations"][identity]["launched_children"]

        if root_exited:
            assert terminate_owned_process(spawned["launcher"])
            assert owned_process_state(spawned["mid"]) == "alive"

        if os.name != "nt":
            # POSIX has no post-exit parent hold once a non-leader child exits;
            # spawn while the intermediate is still alive after any root exit.
            _spawn_late_engine()

        if record_error:
            original_record = launch_execution.record_plan_children

            def fail_one_record(rt, ident, children):
                if spawned.get("engine") in children:
                    raise OSError("transient session write failure")
                return original_record(rt, ident, children)

            monkeypatch.setattr(launch_execution, "record_plan_children", fail_one_record)

        if use_built_artifact:
            dist_entry = Path(lib.__file__).resolve().parents[2] / "dist" / "vnflight.py"
            built_ns = runpy.run_path(str(dist_entry), run_name="artifact_stop_test")
            built_globals = built_ns["stop_reservation"].__globals__
            real_built_terminate = built_globals["terminate_owned_process"]

            def built_terminate_with_late_child(record):
                if os.name == "nt" and record["pid"] == spawned["mid"]["pid"]:
                    _spawn_late_engine()
                return real_built_terminate(record)

            built_globals["terminate_owned_process"] = built_terminate_with_late_child
            env = build_child_env(
                {},
                kind="agent",
                data_dir=fx.runtime.data_dir,
                session_file=fx.runtime.path,
            )
            built_rt = built_ns["open_session"](environment=env)
            built_ns["stop_reservation"](
                built_rt,
                identity,
                quit_wait=0,
                release_install=True,
                warnings=[],
                retained_raises=True,
            )
        else:
            def terminate_with_late_child(record):
                if os.name == "nt" and record["pid"] == spawned["mid"]["pid"]:
                    _spawn_late_engine()
                return terminate_owned_process(record)

            monkeypatch.setattr(session_runtime, "terminate_owned_process", terminate_with_late_child)
            session_runtime.stop_reservation(
                fx.runtime,
                identity,
                quit_wait=0,
                release_install=True,
                warnings=[],
                retained_raises=True,
            )

        assert owned_process_state(spawned["launcher"]) == "dead"
        assert owned_process_state(spawned["mid"]) == "dead"
        assert owned_process_state(spawned["engine"]) == "dead"
        assert fx.runtime.refresh()["reservations"][identity]["status"] == "ended"
    finally:
        for key in ("engine", "mid", "launcher"):
            if key in spawned:
                terminate_owned_process(spawned[key])


@pytest.mark.parametrize("mode", ["control", "write_error", "write_error_unconfirmed", "limit"])
def test_stop_retains_unresolved_descendant_across_write_faults_and_child_cap(
    monkeypatch,
    mode,
):
    """Positively captured children stay in stop's work list when persistence
    fails, and unresolved children outrank confirmed-dead ancestors in the
    32-entry retry record."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from vnflight import process_ownership as po

    def rec(pid):
        return {"pid": pid, "created_at": pid, "executable": "/owned/python"}

    root, mid, child = rec(1000), rec(1001), rec(1100)
    descendants = [mid] if mode != "limit" else [rec(i) for i in range(1001, 1033)]
    known = {
        "status": "pending",
        "process": root,
        "slot_id": 1,
        "launched_children": list(descendants),
    }
    doc = {"reservations": {"a": known}}
    ended = set()
    calls = []

    def capture(parent, *, handle_held):
        if parent == root:
            return list(descendants)
        if parent == mid and handle_held and mid["pid"] in ended:
            return [child]
        return []

    def mutate(fn):
        if fn.__name__ == "merge" and mid["pid"] in ended and mode.startswith("write_error"):
            raise OSError("injected transient session write failure")
        fn(doc)
        return doc

    def terminate(r):
        calls.append(r["pid"])
        if r == child and mode in ("limit", "write_error_unconfirmed"):
            return False
        ended.add(r["pid"])
        return True

    client = SimpleNamespace(
        free_slot=lambda *_: (True, {}),
        _request=lambda *_a: (200, {"cleanup": {"pending": True}}),
    )
    rt = SimpleNamespace(
        selected=lambda _: ("a", known.copy()),
        mutate=mutate,
        binding=SimpleNamespace(bridge_url="http://127.0.0.1:9", bridge_launch_id="b"),
        client=lambda **_kw: client,
        reservation_status=lambda *_a, **_kw: (200, {"state": "pending"}),
    )
    monkeypatch.setattr(session_runtime, "probe_bridge", lambda _: {"bridge_launch_id": "b"})
    monkeypatch.setattr(session_runtime, "owned_process_state", lambda _: "alive")
    monkeypatch.setattr(session_runtime, "terminate_owned_process", terminate)
    monkeypatch.setattr(session_runtime, "held_owned_process", lambda _: nullcontext(True))
    monkeypatch.setattr(po, "held_owned_process", lambda _: nullcontext(True))
    monkeypatch.setattr(po, "capture_launched_children", capture)

    if mode in ("limit", "write_error_unconfirmed"):
        with pytest.raises(session_runtime.StopIncomplete):
            session_runtime.stop_reservation(
                rt,
                "a",
                quit_wait=0,
                release_install=False,
                warnings=[],
                retained_raises=True,
            )
        assert 1100 in calls and 1100 not in ended
        assert child in known["launched_children"]
        if mode == "limit":
            assert len(known["launched_children"]) == 32
    else:
        session_runtime.stop_reservation(
            rt,
            "a",
            quit_wait=0,
            release_install=False,
            warnings=[],
            retained_raises=True,
        )
        assert 1100 in calls and 1100 in ended
        assert known["status"] == "ended" and "launched_children" not in known


@pytest.mark.parametrize(
    "claim_timing,use_built_artifact",
    [("during_launch", False), ("during_launch", True), ("after_timeout", False), ("after_timeout", True)],
)
def test_stop_retry_preserves_claimed_game_own_child(
    launch_fixture, monkeypatch, claim_timing, use_built_artifact,
):
    """After an unconfirmed first stop marks a claimed reservation ended with
    cleanup_pending, a retry stop still treats it as claimed and leaves an
    independently started helper child of the game untouched."""
    from pathlib import Path
    import runpy, subprocess
    from credential_helpers import shim_request
    from vnflight import launch_execution
    from vnflight.credentials import build_child_env
    from vnflight.process_ownership import (
        capture_spawned_process, owned_process_state, read_owned_process, terminate_owned_process,
    )
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    fx = launch_fixture
    fx.mode = "no_claim"
    spawned: dict = {}

    def launcher(parts, **kwargs):
        proc = subprocess.Popen(
            [_direct_python_exe(), "-c", _TWO_HOP_LATE_LAUNCHER], env=_direct_python_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, start_new_session=True,
        )
        kwargs["retain"].append(proc)
        spawned.update(options=kwargs, process=proc, launcher=capture_spawned_process(proc))
        kwargs["on_spawn"](spawned["launcher"])
        spawned["mid"] = read_owned_process(int(proc.stdout.readline()))
        return proc.pid, ""

    monkeypatch.setattr(lib, "_launch_subprocess", launcher)
    try:
        ok, message, _ = fx.launch(connect_timeout=0.4)
        assert not ok and "may still be starting" in message, message
        identity, record = fx.runtime.selected()
        assert spawned["mid"] in record["launched_children"]
        client = fx.runtime.client()
        client.fixture_shim_token = (
            json.loads(Path(record["launch_file"]["path"]).read_text(encoding="utf-8"))["shim_token"]
            if "launch_file" in record
            else spawned["options"]["environment"]["VNFLIGHT_SHIM_TOKEN"]
        )
        code, result = shim_request(
            client, "POST", fx.runtime.binding.bridge_url + "/slots/assign",
            dict(game_id=record["game_id"], game_pid=spawned["mid"]["pid"], launch_id=identity,
                 shim_protocol_version=SHIM_PROTOCOL_VERSION, shim_instance="fixture-shim"),
        )
        assert code == 200, result
        if claim_timing == "during_launch":
            launch_execution.confirm_plan_process(fx.runtime, identity, spawned["mid"])
            fx.runtime.mutate(lambda doc: doc["reservations"][identity].update(
                process=spawned["mid"], status="claimed", was_claimed=True))
        spawned["process"].stdin.write("start\n")
        spawned["process"].stdin.flush()
        spawned["helper"] = read_owned_process(int(spawned["process"].stdout.readline()))

        attempt, signalled = [0], []
        if use_built_artifact:
            built_ns = runpy.run_path(str(Path(lib.__file__).resolve().parents[2] / "dist" / "vnflight.py"),
                                      run_name="artifact_stop_retry_test")
            real_term = built_ns["stop_reservation"].__globals__["terminate_owned_process"]
            built_ns["stop_reservation"].__globals__["terminate_owned_process"] = (
                lambda rec: signalled.append(rec["pid"]) or (False if attempt[0] == 1 else real_term(rec)))
            env = build_child_env({}, kind="agent", data_dir=fx.runtime.data_dir, session_file=fx.runtime.path)
            run_stop = lambda: built_ns["stop_reservation"](
                built_ns["open_session"](environment=env), identity, quit_wait=0,
                release_install=True, warnings=[], retained_raises=True)
            stop_exc = built_ns["StopIncomplete"]
        else:
            monkeypatch.setattr(session_runtime, "terminate_owned_process",
                lambda rec: signalled.append(rec["pid"]) or (False if attempt[0] == 1 else terminate_owned_process(rec)))
            run_stop = lambda: session_runtime.stop_reservation(
                fx.runtime, identity, quit_wait=0, release_install=True, warnings=[], retained_raises=True)
            stop_exc = session_runtime.StopIncomplete

        attempt[0] = 1
        with pytest.raises(stop_exc):
            run_stop()
        saved = fx.runtime.refresh()["reservations"][identity]
        assert saved["status"] == "ended" and saved["cleanup_pending"] is True and saved["was_claimed"] is True
        assert spawned["helper"]["pid"] not in signalled and owned_process_state(spawned["helper"]) == "alive"

        signalled.clear()
        attempt[0] = 2
        run_stop()
        assert owned_process_state(spawned["mid"]) == "dead"
        assert spawned["helper"]["pid"] not in signalled and owned_process_state(spawned["helper"]) == "alive"
    finally:
        for key in ("helper", "mid", "launcher"):
            if key in spawned:
                terminate_owned_process(spawned[key])


def test_interrupted_install_claim_write_with_real_game_child_process(
    launch_fixture, monkeypatch
):
    """If confirm_plan_process fails writing the running-phase installation claim
    after the bridge verified the game PID, was_claimed=True is already persisted
    with the game process so an offline stop signals only the game, never its child."""
    import subprocess
    from credential_helpers import shim_request
    from vnflight import launch_execution as le
    from vnflight.process_ownership import (
        capture_spawned_process, owned_process_state, read_owned_process, terminate_owned_process,
    )
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    script = (
        "import os, subprocess, sys\n"
        "if sys.stdin.readline().strip() == 'start':\n"
        "    p = subprocess.Popen([sys.argv[1], '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "    print(p.pid, flush=True)\n"
        "    sys.stdin.readline()\n"
        "    p.kill(); p.wait()\n"
    )
    fx = launch_fixture
    fx.mode = "custom"
    spawned: dict = {}

    def custom_launcher(parts, **kwargs):
        exe = _direct_python_exe()
        proc = subprocess.Popen(
            [exe, "-c", script, exe], env=_direct_python_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, start_new_session=True,
        )
        kwargs["retain"].append(proc)
        spawned["proc"] = proc
        spawned["game"] = capture_spawned_process(proc)
        kwargs["on_spawn"](spawned["game"])
        identity, record = fx.runtime.selected()
        client = fx.runtime.client()
        client.fixture_shim_token = kwargs["environment"]["VNFLIGHT_SHIM_TOKEN"]
        code, res = shim_request(
            client, "POST", fx.runtime.binding.bridge_url + "/slots/assign",
            dict(game_id=record["game_id"], game_pid=proc.pid, launch_id=identity,
                 shim_protocol_version=SHIM_PROTOCOL_VERSION, shim_instance="fixture-shim"),
        )
        assert code == 200, res
        return proc.pid, ""

    orig_mutate_claim = le._mutate_install_claim

    def fail_running_claim(*args, **kwargs):
        if kwargs.get("phase") == "running":
            raise OSError("injected install claim write failure")
        return orig_mutate_claim(*args, **kwargs)

    try:
        with monkeypatch.context() as mp:
            mp.setattr(lib, "_launch_subprocess", custom_launcher)
            mp.setattr(le, "_mutate_install_claim", fail_running_claim)
            try:
                ok_launch, launch_msg, _ = fx.launch()
                assert not ok_launch, launch_msg
            except OSError:
                pass
            identity, record = fx.runtime.selected()
            assert record["status"] == "pending" and record.get("was_claimed") is True
            spawned["proc"].stdin.write("start\n")
            spawned["proc"].stdin.flush()
            spawned["helper"] = read_owned_process(int(spawned["proc"].stdout.readline()))

            sent = []
            mp.setattr(session_runtime, "probe_bridge", lambda *_a, **_kw: None)
            mp.setattr(session_runtime, "terminate_owned_process", lambda rec: sent.append(rec["pid"]) or True)
            session_runtime.stop_reservation(fx.runtime, identity, quit_wait=0, release_install=False, warnings=[])
            assert spawned["game"]["pid"] in sent and spawned["helper"]["pid"] not in sent
            assert owned_process_state(spawned["helper"]) == "alive"
    finally:
        for key in ("helper", "game"):
            if key in spawned:
                terminate_owned_process(spawned[key])


@pytest.mark.parametrize("launcher_exited", [False, True], ids=["launcher_running", "launcher_exited"])
@pytest.mark.parametrize("use_built_artifact", [False, True], ids=["source", "built"])
def test_offline_stop_after_post_timeout_claim_stops_only_recorded_processes(
    launch_fixture, monkeypatch, launcher_exited, use_built_artifact
):
    """If a game registers after launch timed out, opens a helper, and the bridge
    is gone when stop runs, claim status is unknown: whether the launcher is
    still running or has exited, stop terminates only the exact recorded
    processes and leaves the game's helper untouched."""
    from pathlib import Path
    import runpy
    import subprocess
    from credential_helpers import shim_request
    from vnflight.credentials import build_child_env
    from vnflight.process_ownership import (
        capture_spawned_process, owned_process_state, read_owned_process, terminate_owned_process,
    )
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    fx = launch_fixture
    fx.mode = "no_claim"
    spawned: dict = {}

    def launcher(parts, **kwargs):
        proc = subprocess.Popen(
            [_direct_python_exe(), "-c", _TWO_HOP_LATE_LAUNCHER], env=_direct_python_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, start_new_session=True,
        )
        kwargs["retain"].append(proc)
        spawned.update(options=kwargs, process=proc, launcher=capture_spawned_process(proc))
        kwargs["on_spawn"](spawned["launcher"])
        spawned["mid"] = read_owned_process(int(proc.stdout.readline()))
        return proc.pid, ""

    monkeypatch.setattr(lib, "_launch_subprocess", launcher)
    try:
        ok, message, _ = fx.launch(connect_timeout=0.4)
        assert not ok and "may still be starting" in message, message
        identity, record = fx.runtime.selected()
        assert spawned["mid"] in record["launched_children"] and "was_claimed" not in record

        if launcher_exited:
            assert terminate_owned_process(spawned["launcher"])
            assert owned_process_state(spawned["launcher"]) == "dead"
            assert owned_process_state(spawned["mid"]) == "alive"

        client = fx.runtime.client()
        client.fixture_shim_token = (
            json.loads(Path(record["launch_file"]["path"]).read_text(encoding="utf-8"))["shim_token"]
            if "launch_file" in record
            else spawned["options"]["environment"]["VNFLIGHT_SHIM_TOKEN"]
        )
        code, result = shim_request(
            client, "POST", fx.runtime.binding.bridge_url + "/slots/assign",
            dict(game_id=record["game_id"], game_pid=spawned["mid"]["pid"], launch_id=identity,
                 shim_protocol_version=SHIM_PROTOCOL_VERSION, shim_instance="fixture-shim"),
        )
        assert code == 200, result

        spawned["process"].stdin.write("start\n")
        spawned["process"].stdin.flush()
        spawned["helper"] = read_owned_process(int(spawned["process"].stdout.readline()))

        signalled = []
        if use_built_artifact:
            built_ns = runpy.run_path(
                str(Path(lib.__file__).resolve().parents[2] / "dist" / "vnflight.py"),
                run_name="artifact_unknown_bridge_stop_test",
            )
            mod_g = built_ns["stop_reservation"].__globals__
            from vnflight import launch_execution as _le
            mod_g["_install_claim_directory"] = _le._install_claim_directory
            real_term = mod_g["terminate_owned_process"]
            env = build_child_env({}, kind="agent", data_dir=fx.runtime.data_dir, session_file=fx.runtime.path)
            built_rt = built_ns["open_session"](environment=env)
            mod_g["probe_bridge"] = lambda *_a, **_kw: None
            mod_g["terminate_owned_process"] = lambda rec: signalled.append(rec["pid"]) or real_term(rec)
            built_ns["stop_reservation"](
                built_rt, identity, quit_wait=0, release_install=False, warnings=[], retained_raises=True
            )
        else:
            monkeypatch.setattr(session_runtime, "probe_bridge", lambda *_a, **_kw: None)
            monkeypatch.setattr(
                session_runtime, "terminate_owned_process",
                lambda rec: signalled.append(rec["pid"]) or terminate_owned_process(rec),
            )
            session_runtime.stop_reservation(
                fx.runtime, identity, quit_wait=0, release_install=False, warnings=[], retained_raises=True
            )

        assert spawned["mid"]["pid"] in signalled
        if not launcher_exited:
            assert spawned["launcher"]["pid"] in signalled
        assert spawned["helper"]["pid"] not in signalled
        assert owned_process_state(spawned["mid"]) == "dead"
        assert owned_process_state(spawned["helper"]) == "alive"
    finally:
        for key in ("helper", "mid", "launcher"):
            if key in spawned:
                terminate_owned_process(spawned[key])


@pytest.mark.parametrize("use_built_artifact", [False, True])
@pytest.mark.parametrize("timing", ["before_status", "after_status"])
def test_stop_provisional_census_discards_helper_when_claim_wins_after_status_read(
    launch_fixture, monkeypatch, timing, use_built_artifact
):
    """A pending snapshot expiring before the process census must not target a registered game's helper."""
    import json
    from pathlib import Path
    import runpy
    import subprocess
    from credential_helpers import shim_request
    from vnflight.credentials import build_child_env
    from vnflight.process_ownership import (
        capture_spawned_process,
        owned_process_state,
        read_owned_process,
        terminate_owned_process,
    )
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    fx = launch_fixture
    fx.mode = "no_claim"
    spawned: dict = {}
    helper_script = (
        "import subprocess, sys\n"
        "if sys.stdin.readline().strip() == 'start':\n"
        "    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],\n"
        "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "    print(p.pid, flush=True)\n"
        "    sys.stdin.readline()\n"
    )

    def spawn_controllable(_parts, **kwargs):
        proc = subprocess.Popen(
            [_direct_python_exe(), "-c", helper_script],
            env=_direct_python_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        kwargs.setdefault("retain", []).append(proc)
        spawned.update(options=kwargs, process=proc, game=capture_spawned_process(proc))
        if kwargs.get("on_spawn"):
            kwargs["on_spawn"](spawned["game"])
        return proc.pid, ""

    monkeypatch.setattr(lib, "_launch_subprocess", spawn_controllable)
    try:
        ok, message, _ = fx.launch(connect_timeout=0.4)
        assert not ok and "may still be starting" in message, message
        identity, rec = fx.runtime.selected()
        assert not rec.get("launched_children")
        client = fx.runtime.client()
        client.fixture_shim_token = (
            json.loads(Path(rec["launch_file"]["path"]).read_text(encoding="utf-8"))["shim_token"]
            if "launch_file" in rec
            else spawned["options"]["environment"]["VNFLIGHT_SHIM_TOKEN"]
        )
        real_status = fx.runtime.reservation_status
        sent: list[int] = []

        def register_and_spawn_helper():
            code, result = shim_request(
                client,
                "POST",
                fx.runtime.binding.bridge_url + "/slots/assign",
                dict(
                    game_id=rec["game_id"],
                    game_pid=spawned["game"]["pid"],
                    launch_id=identity,
                    shim_protocol_version=SHIM_PROTOCOL_VERSION,
                    shim_instance="fixture-shim",
                ),
            )
            assert code == 200, result
            code, state = real_status(identity)
            assert code == 200 and state["state"] == "claimed" and state["game_pid"] == spawned["game"]["pid"]
            spawned["process"].stdin.write("start\n")
            spawned["process"].stdin.flush()
            spawned["helper"] = read_owned_process(int(spawned["process"].stdout.readline()))

        def delayed_status(*a, **kw):
            response = real_status(*a, **kw)
            if timing == "after_status" and "helper" not in spawned:
                assert response[1]["state"] == "pending"
                register_and_spawn_helper()
            return response

        if timing == "before_status":
            register_and_spawn_helper()

        if use_built_artifact:
            built_ns = runpy.run_path(
                str(Path(lib.__file__).resolve().parents[2] / "dist" / "vnflight.py"),
                run_name="artifact_claim_at_stop_test",
            )
            mod_g = built_ns["stop_reservation"].__globals__
            from vnflight import launch_execution as _le
            mod_g["_install_claim_directory"] = _le._install_claim_directory
            env = build_child_env({}, kind="agent", data_dir=fx.runtime.data_dir, session_file=fx.runtime.path)
            built_rt = built_ns["open_session"](environment=env)
            built_orig_status = built_rt.reservation_status

            def built_delayed_status(*a, **kw):
                response = built_orig_status(*a, **kw)
                if timing == "after_status" and "helper" not in spawned:
                    assert response[1]["state"] == "pending"
                    register_and_spawn_helper()
                return response

            built_rt.reservation_status = built_delayed_status
            mod_g["terminate_owned_process"] = lambda r: sent.append(r["pid"]) or True
            built_ns["stop_reservation"](
                built_rt, identity, quit_wait=0, release_install=False, warnings=[]
            )
        else:
            monkeypatch.setattr(fx.runtime, "reservation_status", delayed_status)
            monkeypatch.setattr(
                session_runtime, "terminate_owned_process", lambda r: sent.append(r["pid"]) or True
            )
            session_runtime.stop_reservation(
                fx.runtime, identity, quit_wait=0, release_install=False, warnings=[]
            )

        assert "helper" in spawned
        assert spawned["game"]["pid"] in sent
        assert spawned["helper"]["pid"] not in sent
        assert owned_process_state(spawned["helper"]) == "alive"
        saved = fx.runtime.refresh()["reservations"][identity]
        assert saved.get("was_claimed") is True
        assert not any(
            c["pid"] == spawned["helper"]["pid"] for c in saved.get("launched_children", [])
        )
    finally:
        for key in ("helper", "game"):
            if key in spawned:
                terminate_owned_process(spawned[key])


@pytest.mark.parametrize("use_built_artifact", [False, True])
def test_launch_post_claim_verification_failure_records_claim_without_polluting_children(
    launch_fixture, monkeypatch, use_built_artifact
):
    """If registration succeeds and local process verification transiently fails, launch must not record game helpers as launched_children."""
    import json
    from pathlib import Path
    import runpy
    import subprocess
    from credential_helpers import shim_request
    from vnflight import launch_execution as le
    from vnflight.credentials import build_child_env
    from vnflight.process_ownership import (
        capture_spawned_process,
        owned_process_state,
        read_owned_process,
        terminate_owned_process,
    )
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    fx = launch_fixture
    spawned: dict = {}
    helper_script = (
        "import subprocess, sys\n"
        "if sys.stdin.readline().strip() == 'start':\n"
        "    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],\n"
        "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "    print(p.pid, flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    active_runtime = [fx.runtime]

    def spawn_and_claim(_parts, **kwargs):
        proc = subprocess.Popen(
            [_direct_python_exe(), "-c", helper_script],
            env=_direct_python_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        kwargs.setdefault("retain", []).append(proc)
        spawned.update(process=proc, game=capture_spawned_process(proc))
        if kwargs.get("on_spawn"):
            kwargs["on_spawn"](spawned["game"])
        identity, rec = active_runtime[0].selected()
        client = active_runtime[0].client()
        shim_token = (
            json.loads(Path(rec["launch_file"]["path"]).read_text(encoding="utf-8"))["shim_token"]
            if "launch_file" in rec
            else kwargs["environment"]["VNFLIGHT_SHIM_TOKEN"]
        )
        client.fixture_shim_token = shim_token
        code, result = shim_request(
            client,
            "POST",
            active_runtime[0].binding.bridge_url + "/slots/assign",
            dict(
                game_id=rec["game_id"],
                game_pid=proc.pid,
                launch_id=identity,
                shim_protocol_version=SHIM_PROTOCOL_VERSION,
                shim_instance="fixture-shim",
            ),
        )
        assert code == 200, result
        return proc.pid, ""

    sent: list[int] = []
    try:
        if use_built_artifact:
            built_ns = runpy.run_path(
                str(Path(lib.__file__).resolve().parents[2] / "dist" / "vnflight.py"),
                run_name="artifact_claim_at_verify_test",
            )
            mod_g = built_ns["launch_game"].__globals__
            from vnflight import launch_isolation as li
            mod_g["_install_claim_directory"] = le._install_claim_directory
            mod_g["_windows_program_image"] = li._windows_program_image
            mod_g["_posix_executable"] = li._posix_executable
            env = build_child_env({}, kind="agent", data_dir=fx.runtime.data_dir, session_file=fx.runtime.path)
            built_rt = built_ns["open_session"](environment=env)
            active_runtime[0] = built_rt
            mod_g["shim_report"] = lambda *_a: (None, "")
            mod_g["shim_status"] = lambda *_a, **_kw: dict(checked=True, ok=True, unchecked=[])
            mod_g["discover_games"] = lambda *_a: [fx.game]
            mod_g["_find_game_install_path"] = lambda *_a: fx.install
            mod_g["_launch_subprocess"] = spawn_and_claim
            real_built_verify = mod_g["registered_plan_process"]
            real_built_state = mod_g["owned_process_state"]

            def transient_built_verify(runtime, identity, status):
                assert status["state"] == "claimed" and status["game_pid"] == spawned["game"]["pid"]
                spawned["process"].stdin.write("start\n")
                spawned["process"].stdin.flush()
                spawned["helper"] = read_owned_process(int(spawned["process"].stdout.readline()))
                mod_g["owned_process_state"] = lambda _rec: "unknown"
                try:
                    return real_built_verify(runtime, identity, status)
                finally:
                    mod_g["owned_process_state"] = real_built_state

            mod_g["registered_plan_process"] = transient_built_verify
            ok, msg, _ = built_ns["launch_game"](
                "fixture",
                built_rt.binding.bridge_url,
                str(fx.install),
                False,
                False,
                built_ns["ClientState"](str(fx.install.parent / "built_continuation")),
                session_runtime=built_rt,
                connect_timeout=1,
            )
            assert not ok and "Registered game identity is uncertain" in msg, msg
            identity, rec = built_rt.selected()
            assert rec.get("was_claimed") is True
            assert not rec.get("launched_children")
            mod_g["terminate_owned_process"] = lambda r: sent.append(r["pid"]) or True
            built_ns["stop_reservation"](
                built_rt, identity, quit_wait=0, release_install=False, warnings=[]
            )
        else:
            real_verify = le.registered_plan_process

            def transient_verify(runtime, identity, status):
                assert status["state"] == "claimed" and status["game_pid"] == spawned["game"]["pid"]
                spawned["process"].stdin.write("start\n")
                spawned["process"].stdin.flush()
                spawned["helper"] = read_owned_process(int(spawned["process"].stdout.readline()))
                with monkeypatch.context() as m:
                    m.setattr(le, "owned_process_state", lambda _rec: "unknown")
                    return real_verify(runtime, identity, status)

            with monkeypatch.context() as m:
                m.setattr(lib, "_launch_subprocess", spawn_and_claim)
                m.setattr(le, "registered_plan_process", transient_verify)
                ok, msg, _ = fx.launch()
                assert not ok and "Registered game identity is uncertain" in msg, msg

            identity, rec = fx.runtime.selected()
            assert rec.get("was_claimed") is True
            assert not rec.get("launched_children")

            with monkeypatch.context() as m:
                m.setattr(
                    session_runtime, "terminate_owned_process", lambda r: sent.append(r["pid"]) or True
                )
                session_runtime.stop_reservation(
                    fx.runtime, identity, quit_wait=0, release_install=False, warnings=[]
                )

        assert spawned["game"]["pid"] in sent
        assert spawned["helper"]["pid"] not in sent
        assert owned_process_state(spawned["helper"]) == "alive"
    finally:
        for key in ("helper", "game"):
            if key in spawned:
                terminate_owned_process(spawned[key])


def _load_built_ownership_driver(fx, run_name):
    from pathlib import Path
    import runpy
    from vnflight import launch_execution as le
    from vnflight import launch_isolation as li
    from vnflight.credentials import build_child_env

    ns = runpy.run_path(
        str(Path(lib.__file__).resolve().parents[2] / "dist" / "vnflight.py"),
        run_name=run_name,
    )
    mod_g = ns["launch_game"].__globals__
    orig_plan = mod_g["plan_launch"]

    def track_plan(*args, **kwargs):
        fx.launch_plan = orig_plan(*args, **kwargs)
        return fx.launch_plan

    mod_g.update(
        time=fx.clock,
        plan_launch=track_plan,
        _install_claim_directory=le._install_claim_directory,
        _windows_program_image=li._windows_program_image,
        _posix_executable=li._posix_executable,
        shim_report=lib.shim_report,
        shim_status=lib.shim_status,
        discover_games=lib.discover_games,
        _find_game_install_path=lib._find_game_install_path,
    )
    from vnflight.credentials import Principal, build_child_env

    if fx.runtime.principal == Principal.OPERATOR:
        rt = ns["open_session"](
            session_file=str(fx.runtime.path),
            environment={"VNFLIGHT_DATA_DIR": str(fx.runtime.data_dir)},
        )
    else:
        env = build_child_env({}, kind="agent", data_dir=fx.runtime.data_dir, session_file=fx.runtime.path)
        rt = ns["open_session"](environment=env)
    return ns, mod_g, rt


def _register_shim_claim(runtime, identity, game_pid, fallback_env):
    import json
    from pathlib import Path
    from credential_helpers import shim_request
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    _, rec = runtime.selected(identity)
    client = runtime.client(selector=identity)
    client.fixture_shim_token = (
        json.loads(Path(rec["launch_file"]["path"]).read_text(encoding="utf-8"))["shim_token"]
        if "launch_file" in rec
        else fallback_env["VNFLIGHT_SHIM_TOKEN"]
    )
    code, result = shim_request(
        client,
        "POST",
        runtime.binding.bridge_url + "/slots/assign",
        dict(
            game_id=rec["game_id"],
            game_pid=game_pid,
            launch_id=identity,
            shim_protocol_version=SHIM_PROTOCOL_VERSION,
            shim_instance="fixture-shim",
        ),
    )
    assert code == 200, result


def _run_final_sleep_claim_case(fx, monkeypatch, when, use_built_artifact):
    import subprocess
    from vnflight.process_ownership import (
        capture_spawned_process,
        owned_process_state,
        read_owned_process,
        terminate_owned_process,
    )

    fx.mode = "no_claim"
    spawned: dict = {}
    sent: list[int] = []
    exe = _direct_python_exe()
    helper_script = (
        "import subprocess, sys\n"
        "if sys.stdin.readline().strip() == 'start':\n"
        "    p = subprocess.Popen([sys.argv[1], '-c', 'import time; time.sleep(120)'],\n"
        "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "    print(p.pid, flush=True)\n"
        "    sys.stdin.readline()\n"
    )

    def spawn_controllable(_parts, **kwargs):
        proc = subprocess.Popen(
            [exe, "-c", helper_script, exe],
            env=_direct_python_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        kwargs.setdefault("retain", []).append(proc)
        spawned.update(process=proc, game=capture_spawned_process(proc), options=kwargs)
        if kwargs.get("on_spawn"):
            kwargs["on_spawn"](spawned["game"])
        return proc.pid, ""

    def register_and_start_helper():
        identity, _ = fx.runtime.selected()
        _register_shim_claim(fx.runtime, identity, spawned["game"]["pid"], spawned["options"]["environment"])
        spawned["process"].stdin.write("start\n")
        spawned["process"].stdin.flush()
        spawned["helper"] = read_owned_process(int(spawned["process"].stdout.readline()))

    orig_sleep = fx.clock.sleep

    def hook_sleep(seconds):
        if when == "last_sleep" and "helper" not in spawned and seconds > 0:
            register_and_start_helper()
        orig_sleep(seconds)

    monkeypatch.setattr(lib, "_launch_subprocess", spawn_controllable)
    monkeypatch.setattr(fx.clock, "sleep", hook_sleep)
    try:
        if use_built_artifact:
            ns, mod_g, rt = _load_built_ownership_driver(fx, "artifact_last_sleep_claim_test")
            mod_g["_launch_subprocess"] = spawn_controllable
            ns["launch_game"](
                "fixture", rt.binding.bridge_url, str(fx.install), False, False,
                ns["ClientState"](str(fx.install.parent / "built_last_sleep_state")),
                session_runtime=rt, connect_timeout=0.1,
            )
            mod_g["terminate_owned_process"] = lambda rec: sent.append(rec["pid"]) or True
            stop_fn = ns["stop_reservation"]
        else:
            rt = fx.runtime
            fx.launch(connect_timeout=0.1)
            monkeypatch.setattr(session_runtime, "terminate_owned_process", lambda rec: sent.append(rec["pid"]) or True)
            stop_fn = session_runtime.stop_reservation
        if when == "after_timeout":
            register_and_start_helper()
        identity, rec = fx.runtime.selected()
        recorded = [x["pid"] for x in rec.get("launched_children", []) + rec.get("provisional_children", [])]
        stop_fn(rt, identity, quit_wait=0, release_install=False, warnings=[])
        assert "helper" in spawned and spawned["game"]["pid"] in sent
        assert spawned["helper"]["pid"] not in recorded and spawned["helper"]["pid"] not in sent
        assert owned_process_state(spawned["helper"]) == "alive"
    finally:
        for key in ("helper", "game"):
            if key in spawned:
                terminate_owned_process(spawned[key])


@pytest.mark.parametrize("when", ["after_timeout", "last_sleep"])
@pytest.mark.parametrize("use_built_artifact", [False, True])
def test_launch_final_sleep_claim_protects_helper_and_adopts_game(
    launch_fixture, monkeypatch, when, use_built_artifact
):
    """A registration arriving during launch's final polling sleep must never record the game's helper in launched_children."""
    _run_final_sleep_claim_case(launch_fixture, monkeypatch, when, use_built_artifact)


_FLAG_HELPER_LATE_LAUNCHER = (
    "import pathlib, subprocess, sys, time\n"
    "trig, out_pid, exe = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "inner = (\n"
    "    'import pathlib, subprocess, sys, time\\n'\n"
    "    'trig, out, exe = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]\\n'\n"
    "    'spawned = False\\n'\n"
    "    'for _ in range(1200):\\n'\n"
    "    '    if not spawned and trig.exists():\\n'\n"
    "    '        h = subprocess.Popen([exe, \"-c\", \"import time; time.sleep(120)\"], '\n"
    "    'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\\n'\n"
    "    '        staged = out.with_suffix(\".tmp\")\\n'\n"
    "    '        staged.write_text(str(h.pid), encoding=\"utf-8\")\\n'\n"
    "    '        staged.replace(out)\\n'\n"
    "    '        spawned = True\\n'\n"
    "    '    time.sleep(0.05)\\n'\n"
    ")\n"
    "if sys.stdin.readline().strip() == 'start':\n"
    "    p = subprocess.Popen([exe, '-c', inner, trig, out_pid, exe],\n"
    "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "    print(p.pid, flush=True)\n"
    "    sys.stdin.readline()\n"
)


def _run_provisional_outage_case(fx, tmp_path, monkeypatch, scenario, use_built_artifact):
    import contextlib
    import os
    import subprocess
    import time
    from vnflight import launch_execution as le
    from vnflight.credentials import CredentialError, record_is_settled
    from vnflight.process_ownership import (
        capture_spawned_process,
        owned_process_state,
        read_owned_process,
        terminate_owned_process,
    )

    fx.mode = "no_claim"
    trig = tmp_path / "spawn_helper.flag"
    helper_pid_file = tmp_path / "helper.pid"
    spawned: dict = {}
    exe = _direct_python_exe()
    remaining_503 = [0]

    def spawn_late(_parts, **kwargs):
        proc = subprocess.Popen(
            [exe, "-c", _FLAG_HELPER_LATE_LAUNCHER, str(trig), str(helper_pid_file), exe],
            env=_direct_python_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, start_new_session=True,
        )
        spawned.update(process=proc, launcher=capture_spawned_process(proc), options=kwargs)
        kwargs["on_spawn"](spawned["launcher"])
        return proc.pid, ""

    monkeypatch.setattr(lib, "_launch_subprocess", spawn_late)
    try:
        ok, msg, _ = fx.launch(connect_timeout=0.4)
        assert not ok and "may still be starting" in msg, msg
        ident, _ = fx.runtime.selected()
        ns, mod_g, rt = (
            _load_built_ownership_driver(fx, f"artifact_outage_{scenario}")
            if use_built_artifact
            else (None, None, fx.runtime)
        )
        if os.name != "nt":
            hold_stub = lambda _rec: contextlib.nullcontext(True)
            if use_built_artifact:
                mod_g["held_owned_process"] = hold_stub
            else:
                monkeypatch.setattr(session_runtime, "held_owned_process", hold_stub)

        real_census = mod_g["record_launcher_children"] if use_built_artifact else le.record_launcher_children
        real_status = rt.reservation_status
        seen: list[list[int]] = []
        remaining_503[0] = 1 if scenario == "single_503" else 99

        def hook_census(*args, **kwargs):
            items = real_census(*args, **kwargs)
            seen.append([x["pid"] for x in items])
            if "engine" not in spawned:
                spawned["process"].stdin.write("start\n")
                spawned["process"].stdin.flush()
                spawned["engine"] = read_owned_process(int(spawned["process"].stdout.readline()))
            return items

        def hook_status(*args, **kwargs):
            if len(seen) >= 2 and remaining_503[0] > 0:
                remaining_503[0] -= 1
                return 503, {"error": "temporarily_unavailable"}
            return real_status(*args, **kwargs)

        stop_fn = ns["stop_reservation"] if use_built_artifact else session_runtime.stop_reservation
        stop_exc = (ns["StopIncomplete"], ns["CredentialError"]) if use_built_artifact else (
            session_runtime.StopIncomplete, CredentialError
        )
        if use_built_artifact:
            mod_g["record_launcher_children"] = hook_census
            rt.reservation_status = hook_status
        else:
            monkeypatch.setattr(le, "record_launcher_children", hook_census)
            monkeypatch.setattr(rt, "reservation_status", hook_status)

        if scenario == "single_503":
            stop_fn(rt, ident, quit_wait=0, release_install=True, warnings=[], retained_raises=True)
            assert remaining_503[0] == 0 and seen[1] == [spawned["engine"]["pid"]]
            assert owned_process_state(spawned["engine"]) == "dead"
            assert record_is_settled(fx.runtime.refresh()["reservations"][ident])
            return

        with pytest.raises(stop_exc):
            stop_fn(rt, ident, quit_wait=0, release_install=True, warnings=[], retained_raises=True)
        mid_row = fx.runtime.refresh()["reservations"][ident]
        assert not mid_row.get("launched_children")
        assert [c["pid"] for c in mid_row.get("provisional_children", [])] == [spawned["engine"]["pid"]]
        assert owned_process_state(spawned["engine"]) == "alive"

        if scenario == "persistent_503_claim_wins_during_outage":
            _register_shim_claim(fx.runtime, ident, spawned["engine"]["pid"], spawned["options"]["environment"])
            trig.write_text("go", encoding="utf-8")
            deadline = time.monotonic() + 5.0
            while not helper_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            spawned["helper"] = read_owned_process(int(helper_pid_file.read_text(encoding="utf-8")))

        remaining_503[0] = 0
        stop_fn(rt, ident, quit_wait=0, release_install=True, warnings=[], retained_raises=True)
        final_row = fx.runtime.refresh()["reservations"][ident]
        assert owned_process_state(spawned["engine"]) == "dead"
        assert not final_row.get("provisional_children") and record_is_settled(final_row)
        if scenario == "persistent_503_claim_wins_during_outage":
            assert final_row.get("was_claimed") is True
            assert owned_process_state(spawned["helper"]) == "alive"
    finally:
        remaining_503[0] = 0
        for key in ("helper", "engine", "launcher"):
            if key in spawned:
                terminate_owned_process(spawned[key])
        _end_engine_launch(spawned)


@pytest.mark.parametrize(
    "scenario",
    [
        "single_503",
        "persistent_503_unclaimed_recovery",
        "persistent_503_claim_wins_during_outage",
    ],
)
@pytest.mark.parametrize("use_built_artifact", [False, True])
def test_stop_provisional_census_recovers_from_transient_and_persistent_503_outages(
    launch_fixture, tmp_path, monkeypatch, scenario, use_built_artifact
):
    """Post-census 503 outages retry while the handle is held, or stage provisional children until claim vs unclaimed resolves."""
    _run_provisional_outage_case(launch_fixture, tmp_path, monkeypatch, scenario, use_built_artifact)


def _spawn_late_engine_for_outage_probe(monkeypatch, spawned):
    import subprocess
    from vnflight.process_ownership import capture_spawned_process

    def launch_proc(_parts, **kwargs):
        proc = subprocess.Popen(
            [_direct_python_exe(), "-c", _LATE_ENGINE_LAUNCHER],
            env=_direct_python_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, start_new_session=True,
        )
        spawned.update(process=proc, launcher=capture_spawned_process(proc))
        kwargs["on_spawn"](spawned["launcher"])
        return proc.pid, ""

    monkeypatch.setattr(lib, "_launch_subprocess", launch_proc)


def _run_status_or_empty_scan_outage_case(fx, monkeypatch, scenario, use_built_artifact):
    import contextlib
    import os
    from vnflight import launch_execution as le
    from vnflight.bridge import BridgeHandler
    from vnflight.credentials import CredentialError, record_is_settled
    from vnflight.process_ownership import owned_process_state, read_owned_process

    fx.mode = "no_claim"
    spawned: dict = {}
    fault_budget = [0]
    _spawn_late_engine_for_outage_probe(monkeypatch, spawned)
    try:
        ok, msg, _ = fx.launch(connect_timeout=0.4)
        assert not ok and "may still be starting" in msg, msg
        ident, _ = fx.runtime.selected()
        ns, mod_g, rt = (
            _load_built_ownership_driver(fx, f"artifact_status_{scenario}")
            if use_built_artifact
            else (None, None, fx.runtime)
        )
        if os.name != "nt":
            hold_stub = lambda _rec: contextlib.nullcontext(True)
            if use_built_artifact:
                mod_g["held_owned_process"] = hold_stub
            else:
                monkeypatch.setattr(session_runtime, "held_owned_process", hold_stub)

        real_census = mod_g["record_launcher_children"] if use_built_artifact else le.record_launcher_children
        seen: list[list[int]] = []

        def hook_census(*args, **kwargs):
            items = real_census(*args, **kwargs)
            seen.append([x["pid"] for x in items])
            if "engine" not in spawned:
                spawned["process"].stdin.write("start\n")
                spawned["process"].stdin.flush()
                spawned["engine"] = read_owned_process(int(spawned["process"].stdout.readline()))
            return items

        if use_built_artifact:
            mod_g["record_launcher_children"] = hook_census
        else:
            monkeypatch.setattr(le, "record_launcher_children", hook_census)

        if scenario in ("wire_status_503", "persistent_status_503"):
            fault_budget[0] = 1 if scenario == "wire_status_503" else 99
            real_respond = BridgeHandler._respond_json

            def transient_status(self_h, data, status=200, **kw):
                if len(seen) >= 2 and fault_budget[0] > 0 and self_h._route == "/status" and status == 200:
                    fault_budget[0] -= 1
                    return real_respond(
                        self_h,
                        {"error": "bridge_overloaded", "retryable": True, "message": "Bridge workers are busy."},
                        503,
                        error_reason="bridge_overloaded",
                    )
                return real_respond(self_h, data, status, **kw)

            monkeypatch.setattr(BridgeHandler, "_respond_json", transient_status)
        else:
            fault_budget[0] = 3
            real_res_status = rt.reservation_status

            def transient_res(*args, **kwargs):
                if len(seen) == 1 and fault_budget[0] > 0:
                    fault_budget[0] -= 1
                    return 503, {"error": "temporarily_unavailable"}
                return real_res_status(*args, **kwargs)

            if use_built_artifact:
                rt.reservation_status = transient_res
            else:
                monkeypatch.setattr(rt, "reservation_status", transient_res)

        stop_fn = ns["stop_reservation"] if use_built_artifact else session_runtime.stop_reservation
        stop_exc = (ns["StopIncomplete"], ns["CredentialError"]) if use_built_artifact else (
            session_runtime.StopIncomplete, CredentialError
        )
        if scenario == "wire_status_503":
            stop_fn(rt, ident, quit_wait=0, release_install=True, warnings=[], retained_raises=True)
            assert fault_budget[0] == 0 and seen[1] == [spawned["engine"]["pid"]]
        else:
            with pytest.raises(stop_exc):
                stop_fn(rt, ident, quit_wait=0, release_install=True, warnings=[], retained_raises=True)
            mid_row = fx.runtime.refresh()["reservations"][ident]
            assert mid_row["status"] == "pending"
            if scenario == "empty_first_census_503":
                assert seen == [[]] and owned_process_state(spawned["launcher"]) == "alive"
            else:
                assert [c["pid"] for c in mid_row.get("provisional_children", [])] == [spawned["engine"]["pid"]]
            fault_budget[0] = 0
            stop_fn(rt, ident, quit_wait=0, release_install=True, warnings=[], retained_raises=True)

        assert owned_process_state(spawned["engine"]) == "dead"
        assert record_is_settled(fx.runtime.refresh()["reservations"][ident])
    finally:
        fault_budget[0] = 0
        _end_engine_launch(spawned)


@pytest.mark.parametrize("scenario", ["wire_status_503", "persistent_status_503", "empty_first_census_503"])
@pytest.mark.parametrize("use_built_artifact", [False, True])
def test_stop_status_probe_503_and_empty_first_census_outages(
    launch_fixture, monkeypatch, scenario, use_built_artifact
):
    """Stop recovers cleanly across /status 503 BridgeBusy faults and empty first censuses followed by 503s."""
    _run_status_or_empty_scan_outage_case(launch_fixture, monkeypatch, scenario, use_built_artifact)


def _run_offline_provisional_and_abandon_case(fx, monkeypatch, mode, use_built_artifact):
    import contextlib
    import os
    from vnflight import launch_execution as le
    from vnflight.credentials import CredentialError, record_has_no_handoff, record_is_settled
    from vnflight.process_ownership import read_owned_process, terminate_owned_process

    fx.mode = "no_claim"
    if mode == "offline_abandon_unverified":
        from vnflight.credentials import Principal, update_session

        op_doc = dict(fx.runtime.refresh(), principal="operator")
        fx.runtime.path.unlink()
        update_session(fx.runtime.path, lambda _: None, initial=op_doc)
        session_runtime.persist_operator_bridge(str(fx.runtime.data_dir), fx.runtime.binding, "fixture-admin")
        fx.runtime.principal = Principal.OPERATOR
    spawned: dict = {}
    fault_on = [True]
    _spawn_late_engine_for_outage_probe(monkeypatch, spawned)
    try:
        ok, msg, _ = fx.launch(connect_timeout=0.4)
        assert not ok and "may still be starting" in msg, msg
        ident, _ = fx.runtime.selected()
        ns, mod_g, rt = (
            _load_built_ownership_driver(fx, f"artifact_offline_{mode}")
            if use_built_artifact
            else (None, None, fx.runtime)
        )
        if use_built_artifact and mode == "offline_abandon_unverified":
            rt = ns["open_session"](
                session_file=str(fx.runtime.path),
                environment={"VNFLIGHT_DATA_DIR": str(fx.runtime.data_dir)},
            )
        if os.name != "nt":
            hold_stub = lambda _rec: contextlib.nullcontext(True)
            if use_built_artifact:
                mod_g["held_owned_process"] = hold_stub
            else:
                monkeypatch.setattr(session_runtime, "held_owned_process", hold_stub)

        real_census = mod_g["record_launcher_children"] if use_built_artifact else le.record_launcher_children
        seen: list[list[int]] = []

        def hook_census(*args, **kwargs):
            items = real_census(*args, **kwargs)
            seen.append([x["pid"] for x in items])
            if "engine" not in spawned:
                spawned["process"].stdin.write("start\n")
                spawned["process"].stdin.flush()
                spawned["engine"] = read_owned_process(int(spawned["process"].stdout.readline()))
            return items

        real_res_status = rt.reservation_status
        hook_res = lambda *a, **kw: (503, {"error": "temporarily_unavailable"}) if (fault_on[0] and len(seen) >= 2) else real_res_status(*a, **kw)
        if use_built_artifact:
            mod_g["record_launcher_children"] = hook_census
            rt.reservation_status = hook_res
        else:
            monkeypatch.setattr(le, "record_launcher_children", hook_census)
            monkeypatch.setattr(rt, "reservation_status", hook_res)

        stop_fn = ns["stop_reservation"] if use_built_artifact else session_runtime.stop_reservation
        abandon_fn = ns["abandon_unverified_cleanup"] if use_built_artifact else session_runtime.abandon_unverified_cleanup
        stop_exc = (ns["StopIncomplete"], ns["CredentialError"]) if use_built_artifact else (
            session_runtime.StopIncomplete, CredentialError
        )
        with pytest.raises(stop_exc):
            stop_fn(rt, ident, quit_wait=0, release_install=True, warnings=[], retained_raises=True)
        assert [c["pid"] for c in fx.runtime.refresh()["reservations"][ident].get("provisional_children", [])] == [spawned["engine"]["pid"]]

        # Simulate bridge disappearance (or PC restart where bridge is gone).
        if use_built_artifact:
            mod_g["probe_bridge"] = lambda *_a, **_kw: None
        else:
            monkeypatch.setattr(session_runtime, "probe_bridge", lambda *_a, **_kw: None)

        if mode == "offline_dead_provisional":
            assert terminate_owned_process(spawned["engine"]) is True
            stop_fn(rt, ident, quit_wait=0, release_install=True, warnings=[], retained_raises=True)
            final_row = fx.runtime.refresh()["reservations"][ident]
        else:
            import copy
            import sys
            from vnflight.process_ownership import owned_process_state
            cred_exc = ns["CredentialError"] if use_built_artifact else CredentialError
            with pytest.raises(stop_exc):
                stop_fn(rt, ident, quit_wait=0, release_install=True, warnings=[], retained_raises=True)
            with pytest.raises(cred_exc, match="matching game process is alive"):
                abandon_fn(rt, ident)
            retained = fx.runtime.refresh()["reservations"][ident]
            assert not record_is_settled(retained)
            assert [c["pid"] for c in retained.get("provisional_children", [])] == [spawned["engine"]["pid"]]
            assert owned_process_state(spawned["engine"]) == "alive"

            # Prove the engine has actually stopped before expecting abandonment to succeed.
            assert terminate_owned_process(spawned["engine"]) is True
            assert owned_process_state(spawned["engine"]) == "dead"
            saved_row = copy.deepcopy(fx.runtime.refresh()["reservations"][ident])

            # Reused PID (both newer-successor 'dead' and mismatched-executable 'mismatch')
            # allows abandonment without signalling the current PID owner.
            from vnflight.process_ownership import read_owned_process
            self_proc = read_owned_process(os.getpid())
            reused_newer = dict(self_proc, created_at=max(0.5, self_proc["created_at"] - 10.0))
            reused_mismatch = dict(self_proc, executable=os.path.normcase(str((fx.runtime.path.parent / "other.exe").resolve())))
            if "linux_start_ticks" in self_proc:
                # Linux identity is boot id + start ticks, not creation time or path.
                reused_newer["linux_start_ticks"] -= 1
                reused_mismatch["linux_start_ticks"] += 1
            assert owned_process_state(reused_newer) == "dead"
            assert owned_process_state(reused_mismatch) == "mismatch"
            for candidate in (reused_newer, reused_mismatch):
                fx.runtime.mutate(
                    lambda doc, c=candidate: doc["reservations"].update(
                        {ident: dict(copy.deepcopy(saved_row), provisional_children=[c])}
                    )
                )
                abandon_fn(rt, ident)
                reused_settled = fx.runtime.refresh()["reservations"][ident]
                assert record_is_settled(reused_settled) and record_has_no_handoff(reused_settled)

            # Undetermined identity ('unknown') on the stopped engine allows abandonment.
            fx.runtime.mutate(lambda doc: doc["reservations"].update({ident: copy.deepcopy(saved_row)}))
            real_state = mod_g["owned_process_state"] if use_built_artifact else session_runtime.owned_process_state
            unknown_for_engine = lambda rec: "unknown" if rec.get("pid") == spawned["engine"]["pid"] else real_state(rec)
            if use_built_artifact:
                mod_g["owned_process_state"] = unknown_for_engine
            else:
                monkeypatch.setattr(session_runtime, "owned_process_state", unknown_for_engine)
            abandon_fn(rt, ident)
            unknown_settled = fx.runtime.refresh()["reservations"][ident]
            assert record_is_settled(unknown_settled) and record_has_no_handoff(unknown_settled)
            if use_built_artifact:
                mod_g["owned_process_state"] = real_state
            else:
                monkeypatch.setattr(session_runtime, "owned_process_state", real_state)

            # Dead process ('dead') on the stopped engine allows abandonment.
            fx.runtime.mutate(lambda doc: doc["reservations"].update({ident: copy.deepcopy(saved_row)}))
            assert owned_process_state(spawned["engine"]) == "dead"
            abandon_fn(rt, ident)
            final_row = fx.runtime.refresh()["reservations"][ident]

        assert record_is_settled(final_row) and record_has_no_handoff(final_row)
    finally:
        fault_on[0] = False
        _end_engine_launch(spawned)


@pytest.mark.parametrize("mode", ["offline_dead_provisional", "offline_abandon_unverified"])
@pytest.mark.parametrize("use_built_artifact", [False, True])
def test_offline_stop_clears_dead_provisional_and_abandon_settles_row(
    launch_fixture, monkeypatch, mode, use_built_artifact
):
    """When the bridge disappears, dead provisional children settle on offline stop and --abandon-unverified clears child fields."""
    _run_offline_provisional_and_abandon_case(launch_fixture, monkeypatch, mode, use_built_artifact)
