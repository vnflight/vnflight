"""Failed handoffs retain authority without stranding unstarted work."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from vnflight import cli, mcp, launch_execution as execution, launch_isolation
from vnflight.bridge import BridgeHandler, GameState
from test_launch_execution import installation, LaunchSession
from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime


@pytest.mark.parametrize('stage', ['phase', 'environment'])
def test_pre_spawn_failure_releases_only_our_claim(installation, tmp_path, monkeypatch, stage):
    plan = installation('owned')
    session = LaunchSession(tmp_path / 'owned.json', 'one')
    def fail(*args, **kwargs):
        raise OSError('owned preparation failure')
    monkeypatch.setattr(execution if stage == 'phase' else launch_isolation,
                        '_mutate_install_claim' if stage == 'phase' else 'handoff_environment', fail)
    calls = []
    with pytest.raises(OSError, match='owned preparation'):
        execution.execute_plan(plan, session, 'one', lambda *args: calls.append(args))
    # The released claim file is gone and the record no longer names it
    # (a stale name once kept a stopped launch blocking).
    assert session.document['reservations']['one']['launch_resources']['claim'] is None
    assert not calls and not list((tmp_path / 'claims').glob('*.json'))


@pytest.mark.parametrize('kind', ['act', 'save'])
@pytest.mark.parametrize('replaced', [False, True])
def test_broken_poll_response_releases_only_exact_dispatch_lease(kind, replaced):
    game = GameState()
    game.submit_command_with_ack(dict(name=kind, args={}, nonce='owned', reset_generation=0))
    assert game.consume_command()['nonce'] == 'owned'
    records = game._act_transactions if kind == 'act' else game._recent_command_nonces
    lease_time = records['owned']['reserved_at']
    if replaced:
        records['owned']['reserved_at'] = lease_time + 1
    handler = BridgeHandler.__new__(BridgeHandler)
    handler.path, handler.close_connection = '/1/command', True
    handler.server = NS(log=lambda *a: None)
    handler.send_response = handler.send_header = lambda *a: None
    handler.end_headers = lambda: None
    def fail_write(body):
        raise BrokenPipeError('owned interrupted response')
    handler.wfile = NS(write=fail_write)
    handler._dispatch_lease = (game, 'owned', lease_time)
    handler._respond_json(dict(command=dict(name=kind, nonce='owned')))
    if replaced:
        assert records['owned']['reserved_at'] == lease_time + 1
    else:
        assert not records['owned'].get('reserved_at')
        assert game.consume_command()['nonce'] == 'owned'
    assert handler._dispatch_lease is None


def test_set_format_cannot_change_settings_during_a_presentation_call(monkeypatch):
    owners = []
    def hold(ctx, name, args):
        owners.append(ctx)
        ctx._presentation_call_lock.acquire()
        return {'ok': True}
    try:
        captured = _capture_tool_arguments(monkeypatch, mcp, 'set_format',
            dict(format='json', anomalies='off'), before_calls=[('state', {})],
            on_dispatch=hold, return_capture=True)
        envelope = captured['result']
        assert envelope.isError is True
        # The session is still in text format: the refusal reads as text.
        text = envelope.content[0].text
        assert 'Did not consume or mutate game state - an earlier presentation call' in text
        assert 'Output format' not in text
        assert owners[0].output_format == 'text'
        assert owners[0].anomaly_visibility != 'off'
    finally:
        for owner in owners:
            owner._presentation_call_lock.release()


@pytest.mark.parametrize('stage', ['prepare', 'backup'])
def test_failed_install_leaves_no_empty_backup_directory(tmp_path, monkeypatch, stage):
    game = tmp_path / 'game'
    game.mkdir()
    old = game / 'vnf_old.rpy'
    old.write_text('owned original')
    if stage == 'backup':
        def fail(*args):
            raise OSError('owned copy failure')
        monkeypatch.setattr(cli.shutil, 'copy2', fail)
        replacements = []
    else:
        replacements = [(tmp_path / 'missing.rpy', game / 'vnflight.rpy', False)]
    with pytest.raises(OSError):
        cli._install_script_set(replacements, [old])
    assert old.read_text() == 'owned original'
    assert not list(tmp_path.glob('.vnflight-adapter-backup-*'))


def test_failed_install_reports_retained_nonempty_recovery_directory(tmp_path, monkeypatch, capsys):
    game = tmp_path / 'game'
    game.mkdir()
    old = game / 'vnf_old.rpy'
    old.write_text('owned recovery data')
    unlink = Path.unlink
    def fail(path, *args, **kwargs):
        if path == old:
            raise OSError('owned obsolete file busy')
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'unlink', fail)
    with pytest.raises(OSError, match='obsolete file busy'):
        cli._install_script_set([], [old])
    retained, = tmp_path.glob('.vnflight-adapter-backup-*')
    assert (retained / old.name).read_text() == 'owned recovery data'
    assert str(retained) in capsys.readouterr().err
