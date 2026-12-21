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
        fx.process.wait(timeout=5)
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
        fx.process.wait(timeout=5)
        return pid, error
    monkeypatch.setattr(lib, '_launch_subprocess', wrapper_exit)
    # The same cleanup authority used by stop says a handoff may still be alive.
    # A dead captured launcher alone must never override that result.
    monkeypatch.setattr(launch_execution, 'check_plan_cleanup', lambda *a, **kw: False)
    ok, message, slot = fx.launch(connect_timeout=.2)
    assert not ok and slot is not None and 'may still be starting' in message
    assert 'exited before registering' not in message


_ENGINE_LAUNCHER = (
    "import subprocess, sys\n"
    "engine = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],\n"
    "                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "print(engine.pid, flush=True)\n"
    "sys.stdin.readline()\n")


def test_the_engine_a_launcher_started_is_stopped_with_it(launch_fixture, monkeypatch, fixture_census_pids):
    """A Ren'Py 6.99 renpy.exe starts the engine and exits. A game that never
    registers runs on as that child: stop must end it, and launch work again."""
    import subprocess
    import sys
    from vnflight import launch_execution
    from vnflight.process_ownership import (capture_spawned_process, owned_process_state,
                                            read_owned_process, terminate_owned_process)
    fx = launch_fixture
    fx.mode = 'no_claim'
    spawned = {}
    # A process this test starts beside the launcher: never the launch's.
    bystander = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    fixture_census_pids.add(bystander.pid)

    def launcher(parts, **kwargs):
        process = subprocess.Popen([sys.executable, '-c', _ENGINE_LAUNCHER], stdin=subprocess.PIPE,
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
        bystander.wait(timeout=5)


def _start_engine_launcher(kwargs, spawned):
    """A launcher process that starts an engine child; it exits on end_launcher()."""
    import subprocess
    import sys
    from vnflight.process_ownership import capture_spawned_process, read_owned_process
    process = subprocess.Popen([sys.executable, '-c', _ENGINE_LAUNCHER], stdin=subprocess.PIPE,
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
    "import subprocess, sys\n"
    "sys.stdin.readline()\n"
    "engine = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],\n"
    "                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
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
    bystander = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def launcher(parts, **kwargs):
        process = subprocess.Popen([sys.executable, '-c', _LATE_ENGINE_LAUNCHER], stdin=subprocess.PIPE,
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
        bystander.wait(timeout=5)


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
    bystander = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def launcher(parts, **kwargs):
        process = subprocess.Popen([sys.executable, '-c', _LATE_ENGINE_LAUNCHER], stdin=subprocess.PIPE,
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
        bystander.wait(timeout=5)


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
