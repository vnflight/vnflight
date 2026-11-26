"""A partial capture permits reaping the original, never signalling a successor."""
import os
from types import SimpleNamespace as NS

import pytest

from credential_helpers import provision
from test_session_runtime import running_bridge
from vnflight import process_ownership as ownership


def test_native_capture_and_lifetime_agree_without_granting_signal_authority():
    owned, lifetime = ownership.capture_registered_process(os.getpid())
    assert owned is not None
    assert ownership.owned_process_state(owned) == 'alive'
    assert ownership.process_lifetime_state(lifetime) == 'alive'
    assert ownership.terminate_owned_process(lifetime) is False


@pytest.mark.skipif(os.name != 'nt', reason='Same Windows handle capture')
def test_executable_failure_retains_birth_and_reaps_only_the_original(
        running_bridge, monkeypatch):
    handles = []
    def no_executable(kernel, handle, pid):
        handles.append(handle)
        raise PermissionError('Executable query denied')
    monkeypatch.setattr(ownership, '_owned_windows_identity', no_executable)
    client = provision(running_bridge, 'owned-partial-identity')
    slot = client.credential.binding.slot_id
    state = running_bridge.slots.get(slot)
    assert handles and state.game_process is None and state.game_process_lifetime
    captured = dict(state.game_process_lifetime)
    assert running_bridge.slots.reap_dead_slots() == []
    monkeypatch.setattr(ownership, 'read_process_lifetime',
                        lambda pid: dict(captured, birth=captured['birth'] + 1))
    # No later full-identity lookup or process signal is permitted.
    monkeypatch.setattr(ownership, 'read_owned_process',
                        lambda pid: pytest.fail('Adopted successor identity'))
    monkeypatch.setattr(ownership, 'terminate_owned_process',
                        lambda record: pytest.fail('Sent a signal from reaper evidence'))
    assert running_bridge.slots.reap_dead_slots() == [slot]
    assert state.game_process_lifetime == captured
    assert ownership.pid_state(os.getpid()) == 'alive'


@pytest.mark.parametrize('platform', ['linux', 'posix'])
def test_posix_partial_capture_cannot_adopt_successor(monkeypatch, platform):
    # Only replace this module's OS view, never the process-wide os module.
    monkeypatch.setattr(ownership, 'os', NS(name='posix'))
    lifetime = dict(pid=4321, platform=platform, birth=12)
    if platform == 'linux':
        lifetime['boot'] = 'owned-test-boot'
    monkeypatch.setattr(ownership, 'read_process_lifetime', lambda pid: dict(lifetime))
    successor = dict(pid=4321, created_at=13, executable='/owned/game',
                     linux_start_ticks=13, linux_boot_id='owned-test-boot')
    monkeypatch.setattr(ownership, 'read_owned_process', lambda pid: successor)
    full, captured = ownership.capture_registered_process(4321)
    assert full is None and captured == lifetime

    def denied(pid):
        raise PermissionError('Executable unavailable')
    monkeypatch.setattr(ownership, 'read_owned_process', denied)
    assert ownership.capture_registered_process(4321) == (None, lifetime)
    assert ownership.process_lifetime_state(captured) == 'alive'
    monkeypatch.setattr(ownership, 'read_process_lifetime', denied)
    assert ownership.process_lifetime_state(captured) == 'unknown'
    monkeypatch.setattr(ownership, 'read_process_lifetime',
                        lambda pid: dict(lifetime, birth=13))
    assert ownership.process_lifetime_state(captured) == 'dead'


def test_failed_birth_capture_never_adopts_later_pid(monkeypatch):
    monkeypatch.setattr(ownership, 'os', NS(name='posix'))
    def denied(pid):
        raise PermissionError('Birth unavailable')
    monkeypatch.setattr(ownership, 'read_process_lifetime', denied)
    monkeypatch.setattr(ownership, 'read_owned_process',
                        lambda pid: pytest.fail('Looked up a later identity'))
    with pytest.raises(PermissionError):
        ownership.capture_registered_process(4321)
