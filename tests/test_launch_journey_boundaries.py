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


def test_crashed_owned_launch_is_reported_without_waiting_for_registration(launch_fixture, monkeypatch):
    fx = launch_fixture
    fx.mode = 'no_claim'
    original = lib._launch_subprocess
    def crash(*args, **kwargs):
        pid, error = original(*args, **kwargs)
        fx.process.kill()  # Exact child created and retained by this test fixture.
        fx.process.wait(timeout=5)
        return pid, error
    monkeypatch.setattr(lib, '_launch_subprocess', crash)
    before = time.monotonic()
    ok, message, slot = fx.launch(connect_timeout=30)
    assert time.monotonic() - before < 10
    assert not ok and slot is not None
    assert 'exited before registering' in message and 'log' in message
    assert 'stale shim' not in message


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
