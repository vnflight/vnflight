"""Operator configuration, real receipt consumption, and CLI projection."""
from vnflight import lifecycle_handlers
import json
from types import SimpleNamespace as NS

import pytest

from vnflight import handlers, lib, session_runtime
from vnflight.bridge import GameState
from test_shim_static import _launch_file_namespace, load_shim_functions


@pytest.mark.parametrize('game,profile,expected', [({}, {}, False), ({}, {'strict_action_bindings':True}, True),
    ({'strict_action_bindings':False}, {'strict_action_bindings':True}, False),
    ({'strict_action_bindings':True}, {'strict_action_bindings':False}, True)])
def test_actual_operator_profile_to_handshake_to_config(tmp_path, monkeypatch, game, profile, expected):
    (tmp_path / 'owned.exe').touch()
    (tmp_path / 'game').mkdir()
    config = {'profiles':{'owned':profile}}
    game = dict(game, default_profile='owned')
    strict = lib._operator_binding_policy(config, game)
    assert strict is expected
    prepared = {'canonical': 'owned', 'game':{'strict_action_bindings':strict}, 'command':'owned.exe', 'root':tmp_path}
    env, parts, debug = session_runtime.prepare_launch_options(prepared, 'http://localhost:1')
    assert env['VNFLIGHT_STRICT_ACTION_BINDINGS'] == ('1' if expected else '0')
    monkeypatch.setenv('VNFLIGHT_ENABLED', env['VNFLIGHT_ENABLED'])
    target = tmp_path / 'vnflight_launch.json'
    path, error = lib._write_launch_payload(tmp_path, target, 'http://localhost:1', None,
        None, None, 'owned', strict_action_bindings=strict)
    assert path and error is None
    monkeypatch.setenv('VNFLIGHT_STRICT_ACTION_BINDINGS', '0' if expected else '1')
    ns, _ = _launch_file_namespace(tmp_path)
    assert ns['VNFPlayerConfig']().strict_action_bindings is expected


def test_remote_set_cannot_change_operator_policy():
    ns = load_shim_functions('_vnf_set_config_key', namespace={
        'vnf_player':NS(strict_action_bindings=True)})
    with pytest.raises((ValueError, KeyError)):
        ns['_vnf_set_config_key']('strict_action_bindings', False)
    assert ns['vnf_player'].strict_action_bindings is True
    assert ns['_vnf_validate_setting']('strict_action_bindings', False, remote=False) is False


@pytest.mark.parametrize('bad', ['false', None, {}, 1])
def test_bad_other_game_policy_does_not_break_listing_or_selected_preflight(monkeypatch, tmp_path, bad):
    (tmp_path / 'owned.exe').touch()
    (tmp_path / 'game').mkdir()
    from vnflight import game_discovery
    monkeypatch.setattr(game_discovery,'_find_project_root',lambda:tmp_path)
    monkeypatch.setattr(game_discovery,'_load_config',lambda *args:{'profiles':{'strict':{'strict_action_bindings':True}},'games':{
        'valid':{'launch':'owned.exe','default_profile':'strict'},
        'invalid':{'launch':'owned.exe','strict_action_bindings':bad}}})
    games={g['id']:g for g in lib.discover_games()}
    good=session_runtime.prepare_launch_options({'canonical':'owned','game':games['valid'],'command':'owned.exe','root':tmp_path},'http://localhost:1')
    assert good[0]['VNFLIGHT_STRICT_ACTION_BINDINGS']=='1'
    with pytest.raises(Exception,match='strict_action_bindings must be a boolean'):
        session_runtime.prepare_launch_options({'canonical':'owned','game':games['invalid'],'command':'owned.exe','root':tmp_path},'http://localhost:1')


@pytest.mark.parametrize('value', ['verified', None, 1, {}, []])
def test_wire_rejects_invalid_binding_assessment(value):
    from vnflight.shim_schema import shim_payload_error
    assert shim_payload_error({'type':'command_result','binding_validation':value})


def test_remote_profile_skips_startup_policy_and_preserves_playback(monkeypatch):
    sent = []
    ctx = handlers.HandlerContext(client=NS(), config={'profiles': {'owned':{
        'strict_action_bindings':False, 'auto_advance':True}}})
    def command(ctx, name, params, **kw):
        sent.append(kw)
        return {'success':True, 'applied':[{'key':'auto_advance','old_value':False,'value':True}]}
    monkeypatch.setattr(lifecycle_handlers, '_run_transport_bounded_command', command)
    result = handlers.handle_set_profile(ctx, {'profile':'owned'})
    assert sent == [{'changes':{'auto_advance':True}}]
    assert result['skipped'][0]['key'] == 'strict_action_bindings'


@pytest.mark.parametrize('validation,success', [('matched',True), ('unverified',True), ('unverified',False), (None,False)])
def test_real_transaction_final_receipt_and_replay_clear_pending(validation, success):
    gs = GameState()
    gs.set_pending_request({'type':'choice_request','id':'before','choices':['Go']})
    ok, _, ack = gs.submit_command_with_ack({'name':'act','args':{'index':1},'nonce':'owned','reset_generation':0})
    assert ok
    gs.consume_command()
    gs.push_event(dict(type='command_result',command='act',nonce='owned',success=True,execution_pending=True))
    terminal = dict(type='command_result',command='act',nonce='owned',success=success,execution_pending=False)
    if validation:
        terminal.update(binding_validation=validation, binding_counts={validation+'_executions':1})
    else:
        terminal.update(reason='binding_changed', binding_counts={'binding_changed_refusals':1})
    if not success:
        terminal.update(target_hovered=True, click_executed=validation is not None)
    gs.push_event(terminal)
    result = gs.get_action_transaction('owned')
    assert result['execution_pending'] is False
    assert result['transaction_state'] == ('applied' if success else 'failed')
    assert result['binding_counts'] == terminal['binding_counts']
    if not success:
        assert result['target_hovered'] is True
        assert result['click_executed'] is (validation is not None)
    out = {}
    handlers._apply_transaction_to_output(out, result)
    assert out['binding_counts'] == terminal['binding_counts']
    if not success:
        assert out['target_hovered'] is True
        assert out['click_executed'] is (validation is not None)
        recovered = handlers._transaction_from_result(out)
        assert recovered['target_hovered'] is True
        assert recovered['click_executed'] is (validation is not None)
    if validation: assert out['binding_validation'] == validation
    gs.push_event(dict(terminal))
    assert gs.get_action_transaction('owned')['binding_counts'] == result['binding_counts']


@pytest.mark.parametrize('as_json', [False, True])
@pytest.mark.parametrize('success', [False, True])
def test_actual_cli_binding_validation_is_visible(monkeypatch, capsys, as_json, success):
    from test_cli import FakeClientState, DeadBridgeSession, _wait_args
    from vnflight import cli
    monkeypatch.setattr(cli, '_make_session', lambda args,state:DeadBridgeSession())
    result = dict(success=success, binding_validation='unverified')
    if not success: result['error'] = 'Native action raised after dispatch.'
    monkeypatch.setattr(cli, 'handle_tool', lambda *args:result)
    assert cli.cmd_act(_wait_args(target='Use',wait=False,timeout=None,json=as_json),FakeClientState()) == (0 if success else 1)
    text = capsys.readouterr().out
    if as_json:
        # Friendly JSON mirrors text: the clue shows on a failure; --debug-json always carries it.
        assert json.loads(text).get('binding_validation') == (None if success else 'unverified')
    elif success:
        assert 'Binding validation: unverified' not in text
        assert 'Acted' in text  # the one-line confirmation, not "(no new events)"
    else: assert 'Binding validation: unverified' in text
