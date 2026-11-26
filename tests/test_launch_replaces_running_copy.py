"""A launch that quits this session's running copy of the game says so."""
import pytest


def test_a_launch_that_replaced_the_running_copy_says_so(monkeypatch):
    from vnflight import lib, session_runtime
    monkeypatch.setattr(session_runtime, 'prepare_session_launch', lambda *a, **k: {})

    def launch(runtime, game_id, games_dir, client_state, *, diagnostics, **kwargs):
        diagnostics.setdefault('replaced', []).append(dict(game_id='tq', slot_id=1))
        return True, "Launched 'tq' (slot 2)", 2
    monkeypatch.setattr(session_runtime, 'launch_in_session', launch)
    ok, message, slot = lib.launch_game('tq', None, None, False, False, None, session_runtime=object())
    assert ok and slot == 2
    assert message.splitlines() == ["Launched 'tq' (slot 2)",
                                    "Stopped the earlier run of 'tq' (slot 1); its unsaved progress is gone."]


def test_a_launch_that_fails_after_replacing_still_says_so(monkeypatch):
    from vnflight import lib, session_runtime
    from vnflight.credentials import CredentialError
    monkeypatch.setattr(session_runtime, 'prepare_session_launch', lambda *a, **k: {})

    def launch(runtime, game_id, games_dir, client_state, *, diagnostics, **kwargs):
        diagnostics.setdefault('replaced', []).append(dict(game_id='tq', slot_id=1))
        raise CredentialError('Installation is exclusive and already claimed')
    monkeypatch.setattr(session_runtime, 'launch_in_session', launch)
    with pytest.raises(CredentialError) as failed:
        lib.launch_game('tq', None, None, False, False, None, session_runtime=object())
    assert str(failed.value).splitlines() == [
        'Installation is exclusive and already claimed',
        "Stopped the earlier run of 'tq' (slot 1); its unsaved progress is gone."]


@pytest.mark.parametrize('state, noted', [('alive', True), ('dead', False)])
def test_only_a_running_copy_is_reported_as_replaced(monkeypatch, state, noted):
    from types import SimpleNamespace as NS
    from vnflight import session_runtime
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    class Reserved(Exception):
        pass

    def reserve(game):
        raise Reserved()
    record = dict(game_id='tq', slot_id=1, status='ended', process={'pid': 1})
    runtime = NS(binding=NS(bridge_url='http://127.0.0.1:1', bridge_launch_id='b'), data_dir='.',
                 refresh=lambda: {'reservations': {'old': dict(record)}, 'active_reservation': 'old'},
                 reserve_game=reserve)
    prepared = dict(game={}, command='x', timeout=30, root='.', install_root=None, canonical='tq',
                    store_launch=False, shim_note=None, launch_plan=dict(installation='i'))
    monkeypatch.setattr(session_runtime, 'prepare_launch_options', lambda *a, **k: ({}, [], False))
    monkeypatch.setattr(session_runtime, 'probe_bridge', lambda url: dict(
        bridge_launch_id='b', shim_protocol_version=SHIM_PROTOCOL_VERSION))
    monkeypatch.setattr(session_runtime, 'check_install_handoff', lambda *a, **k: None)
    monkeypatch.setattr(session_runtime, 'owned_process_state', lambda process: state)
    monkeypatch.setattr(session_runtime, 'stop_reservation', lambda *a, **k: 1)
    details = {}
    with pytest.raises(Reserved):
        session_runtime.launch_in_session(runtime, 'tq', None, None, diagnostics=details, prepared=prepared)
    assert bool(details.get('replaced')) is noted
