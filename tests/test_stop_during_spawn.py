"""Stop cannot release a launch's claim in the window before its spawn.

The claim's 'spawning' phase is recorded before the environment handoff and
the spawn call. A stop from another CLI (or another MCP thread) used to treat
the creator as dead, release the claim and end the reservation, and the
original launch then spawned anyway with no claim.
"""
import copy
import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from vnflight import launch_execution as execution
from vnflight import launch_isolation
from vnflight.credentials import CredentialError
from vnflight.launch_isolation import plan_launch
from vnflight.process_ownership import read_owned_process


class LaunchSession:
    def __init__(self, path, identity, status='pending'):
        self.path = path
        self.document = {'reservations': {identity: {'status': status}}}

    def refresh(self):
        return copy.deepcopy(self.document)

    def mutate(self, change):
        change(self.document)


@pytest.fixture
def installation(tmp_path, monkeypatch):
    monkeypatch.setattr(execution, '_install_claim_directory', lambda: tmp_path / 'claims')
    exe = tmp_path / 'Player Game' / 'game.exe'
    (exe.parent / 'game' / 'saves').mkdir(parents=True)
    exe.touch()
    def plan(name):
        return plan_launch('"' + str(exe) + '"', save_slot=name,
            project_container=tmp_path / name, multipersistent_directory=tmp_path / name / 'mp')
    return plan


def _at_spawn_boundary(callback):
    real = launch_isolation.handoff_environment
    def handoff(*args):
        callback()
        return real(*args)
    return patch.object(launch_isolation, 'handoff_environment', side_effect=handoff)


def test_a_stop_in_the_spawning_window_keeps_the_claim_and_no_game_spawns(installation, tmp_path):
    # Only the claim decision is made here: a real stop writes the reservation's
    # ended status much later (after freeing the slot and a census), so the
    # launch must not depend on it.
    plan = installation('slot1')
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    seen, spawned = {}, []
    def stop_now():
        seen['released'] = execution.release_dead_plan(session, 'one')
        other = LaunchSession(tmp_path / 'other.json', 'two')
        with pytest.raises(CredentialError, match='exclusive'):
            execution._acquire_install_claim(installation('slot2'), other, 'two')
    with _at_spawn_boundary(stop_now):
        with pytest.raises(CredentialError, match='stopped before the game started'):
            execution.execute_plan(plan, session, 'one', lambda *a: spawned.append(a) or (os.getpid(), ''))
    assert seen['released'] is False
    assert spawned == []
    # The launch released its own claim when it declined to spawn.
    assert not list((tmp_path / 'claims').glob('*.json'))


def test_a_stop_while_preparing_keeps_the_claim_until_the_launch_stands_down(installation, tmp_path):
    # A stop that released the claim while the
    # launch was still preparing let the old copy keep writing storage that a
    # replacement launch had taken. The stop now keeps the claim and asks for
    # cancellation; the launch stands down at admission and releases it.
    plan = installation('slot1')
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    seen, spawned = {}, []
    def stop_now():
        seen['released'] = execution.release_dead_plan(session, 'one')
        other = LaunchSession(tmp_path / 'other.json', 'two')
        with pytest.raises(CredentialError, match='exclusive'):
            execution._acquire_install_claim(installation('slot2'), other, 'two')
    with pytest.raises(CredentialError, match='stopped before the game started'):
        execution.execute_plan(plan, session, 'one', lambda *a: spawned.append(a) or (os.getpid(), ''),
                               before_spawn=stop_now)
    assert seen['released'] is False
    assert spawned == []
    assert not list((tmp_path / 'claims').glob('*.json'))


def test_a_stop_after_admission_keeps_the_claim_until_the_spawn_returns(installation, tmp_path, fixture_census_pids):
    plan = installation('slot1')
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    seen = {}
    def spawn(argv, env):
        seen['released'] = execution.release_dead_plan(session, 'one')
        return os.getpid(), ''
    execution.execute_plan(plan, session, 'one', spawn)
    claim = execution._read_install_claim(session.document['reservations']['one']['launch_resources']['claim'])
    assert seen['released'] is False and not claim.get('cancel_requested')
    assert claim['phase'] == 'spawning' and claim['spawn_admitted'] and claim['spawn_returned']
    # With no launcher recorded (store and protocol launches), the window still
    # closes when the spawn returns, so a later stop is not blocked by the
    # long-lived launching process.
    assert execution._creator_state(claim, owner_cleanup=True) == 'dead'
    assert execution.release_dead_plan(session, 'one') is True


def test_a_live_creator_in_another_process_blocks_owner_cleanup_only_before_its_spawn():
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        creator = read_owned_process(child.pid)
        claim = dict(phase='spawning', creator=creator, owner=dict(session='s', launch_id='x'))
        assert execution._creator_state(claim, owner_cleanup=True) == 'alive'
        assert execution._creator_state(dict(claim, launcher=creator), owner_cleanup=True) == 'dead'
        assert execution._creator_state(dict(claim, spawn_returned=True), owner_cleanup=True) == 'dead'
        assert execution._creator_state(dict(claim, phase='prepared'), owner_cleanup=True) == 'alive'
        assert execution._creator_state(dict(claim, phase='running'), owner_cleanup=True) == 'dead'
        assert execution._creator_state(claim, owner_cleanup=False) == 'alive'
    finally:
        child.kill()
        child.wait()
    assert execution._creator_state(claim, owner_cleanup=True) == 'dead'


def test_a_spawn_that_raises_still_closes_the_window(installation, tmp_path):
    # An ambiguous spawn once kept the creator's window open, so a
    # stop from another process was blocked while the launcher lived.
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    def uncertain(*_):
        raise TimeoutError('might have started')
    with pytest.raises(TimeoutError):
        execution.execute_plan(installation('slot1'), session, 'one', uncertain)
    claim = execution._read_install_claim(session.document['reservations']['one']['launch_resources']['claim'])
    assert claim['spawn_returned'] and execution._creator_state(claim, owner_cleanup=True) == 'dead'


def test_failing_to_record_the_spawn_never_fails_a_started_launch(installation, tmp_path, monkeypatch):
    # A lock timeout writing spawn_returned once turned a started game
    # into a raised launch failure.
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    real = execution._mutate_install_claim
    def mutate(runtime, identity, **changes):
        if 'spawn_returned' in changes:
            raise TimeoutError('claim lock busy')
        return real(runtime, identity, **changes)
    monkeypatch.setattr(execution, '_mutate_install_claim', mutate)
    assert execution.execute_plan(installation('slot1'), session, 'one', lambda *a: (4242, '')) == (4242, '')


def test_a_stop_that_finished_before_the_launch_recorded_anything_wins(installation, tmp_path):
    # Stop once found no claim, completed and ended the
    # reservation; the launch then recorded its claim and spawned anyway.
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    session.document['reservations']['one'].update(status='ended', stop_requested=True)
    spawned = []
    with pytest.raises(CredentialError, match='stopped before the game started'):
        execution.execute_plan(installation('slot1'), session, 'one', lambda *a: spawned.append(a) or (1, ''))
    assert spawned == [] and 'launch_resources' not in session.document['reservations']['one']
    assert not list((tmp_path / 'claims').glob('*.json'))


def test_a_whole_stop_between_recording_resources_and_claiming_wins(installation, tmp_path, monkeypatch):
    # The window between the launch recording launch_resources and acquiring
    # its claim: stop sets its flag, finds no claim file, clears the claim path
    # and reports success. The old release_plan(cleanup_confirmed) after that
    # check deleted the claim the launch then took; now the launch stands down.
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    real_acquire = execution._acquire_install_claim
    seen, spawned = {}, []
    def acquire_after_a_stop(*args, **kwargs):
        session.mutate(lambda doc: doc['reservations']['one'].update(stop_requested=True))
        seen['released'] = execution.release_stopped_plan(session, 'one')
        return real_acquire(*args, **kwargs)
    monkeypatch.setattr(execution, '_acquire_install_claim', acquire_after_a_stop)
    with pytest.raises(CredentialError):
        execution.execute_plan(installation('slot1'), session, 'one', lambda *a: spawned.append(a) or (1, ''))
    assert seen['released'] is True and spawned == []
    assert not list((tmp_path / 'claims').glob('*.json'))


def test_a_stop_that_finds_the_claim_released_by_a_standing_down_launch_completes(installation, tmp_path, monkeypatch):
    # The stop read the claim (prepared, creator
    # alive), the launch stood down and released it, and the stop's cancel
    # request then found it gone; the stop kept cleanup_pending forever.
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    seen = {}
    real_recovery = execution.claim_recovery
    def stand_down_between_read_and_cancel(claim, **kwargs):
        decision = real_recovery(claim, **kwargs)
        path = session.document['reservations']['one']['launch_resources']['claim']
        execution._unlink_claim(path)  # The launch stood down meanwhile.
        return decision
    def stop_now():
        session.mutate(lambda doc: doc['reservations']['one'].update(stop_requested=True))
        monkeypatch.setattr(execution, 'claim_recovery', stand_down_between_read_and_cancel)
        seen['released'] = execution.release_stopped_plan(session, 'one')
        monkeypatch.setattr(execution, 'claim_recovery', real_recovery)
    with pytest.raises(Exception):
        execution.execute_plan(installation('slot1'), session, 'one', lambda *a: (os.getpid(), ''),
                               before_spawn=stop_now)
    assert seen['released'] is True
    assert not list((tmp_path / 'claims').glob('*.json'))


def test_a_launch_refused_at_claim_acquisition_does_not_keep_the_other_claim(installation, tmp_path):
    # The row once kept launch_resources.claim pointing at
    # another session's claim, so it was never pruned.
    first = LaunchSession(tmp_path / 'first.json', 'one')
    execution._acquire_install_claim(installation('slot1'), first, 'one')
    second = LaunchSession(tmp_path / 'second.json', 'two')
    with pytest.raises(CredentialError, match='exclusive'):
        execution.execute_plan(installation('slot2'), second, 'two', lambda *a: (os.getpid(), ''))
    assert second.document['reservations']['two']['launch_resources']['claim'] is None


def test_a_claim_written_before_acquisition_failed_is_released(installation, tmp_path, monkeypatch):
    # Acquisition can fail after our claim file was
    # written; clearing only the pointer orphaned a claim held by a live
    # creator, blocking the install.
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    real_acquire = execution._acquire_install_claim
    def acquire_then_fail(*args, **kwargs):
        real_acquire(*args, **kwargs)
        raise OSError('directory sync failed')
    monkeypatch.setattr(execution, '_acquire_install_claim', acquire_then_fail)
    with pytest.raises(OSError, match='directory sync'):
        execution.execute_plan(installation('slot1'), session, 'one', lambda *a: (os.getpid(), ''))
    assert not list((tmp_path / 'claims').glob('*.json'))
    assert session.document['reservations']['one']['launch_resources']['claim'] is None
