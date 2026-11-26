"""Follow-up regressions: emitted controls, duplicate choices and init ordering."""
import copy
from argparse import Namespace
from types import SimpleNamespace as NS

import pytest

from vnflight import cli, handlers
from test_menu_numbering_end_to_end import menu_state, read_menu
from test_shim_static import load_shim_functions, SHIM


@pytest.mark.parametrize('with_ids', [False, True])
@pytest.mark.parametrize('number', [1, 2])
def test_duplicate_choice_labels_remain_individually_selectable(number, with_ids):
    raw = menu_state()
    raw['pending_request']['choices'] = raw['game_state']['choices'] = ['Wait.', 'Wait.']
    for row in raw['game_state']['interactions'][:2]:
        row['display_label'] = 'Wait.'
        if not with_ids:
            row.pop('id', None)
    ctx, shown = read_menu(raw, False, 'state')
    assert '1: Wait.' in shown['pending'] and '2: Wait.' in shown['pending']
    result = handlers.handle_act(ctx, {'target': str(number), 'wait': False})
    assert result.get('ok'), result
    assert [call for call in ctx.client.action_calls if call[0] == 'act'] == [('act', number)]


@pytest.mark.parametrize('as_json', [False, True])
def test_cli_withholding_menu_revokes_its_persisted_numeric_binding(monkeypatch, capsys, as_json):
    ctx, shown = read_menu(menu_state(), False, 'state')
    session = ctx.client
    session._prefetched_events = [dict(type='narration', text='Earlier story')]
    result = dict(shown, ok=True, text='You step through.')
    saved = []
    monkeypatch.setattr(cli, '_make_session', lambda *a: session)
    monkeypatch.setattr(cli, 'handle_tool', lambda *a: result)
    monkeypatch.setattr(cli, '_save_session', lambda *a: saved.append(copy.deepcopy(session.presented_decision)))
    assert cli.cmd_act(Namespace(target='Enter', wait=True, timeout=1, json=as_json, quiet=False), None) == 0
    output = capsys.readouterr().out
    assert 'You step through.' in output and 'Earlier story is queued' in output
    assert 'Go left' not in output and 'Go right' not in output
    assert not saved[0]
    session._prefetched_events = []
    denied = handlers.handle_act(ctx, {'target': '1', 'wait': False})
    assert not denied.get('ok')
    assert not [call for call in session.action_calls if call[0] == 'act']


@pytest.mark.parametrize('game_fails', [False, True])
def test_late_game_callback_replacement_retains_shim_and_mod_callbacks(game_fails):
    assert 'init 999 python:\n\n    _vnf_reassert_label_callbacks()' in SHIM.read_text(encoding='utf-8')
    calls, logs = [], []
    config = NS(label_callback=None)
    ns = load_shim_functions('_vnf_register_label_callback', '_vnf_reassert_label_callbacks', namespace={
        'renpy': NS(config=config), 'vnf_player': NS(enabled=True), '_vnf_runtime': NS(), '_VNF_NATIVE_LIST_TYPE': list,
        '_vnf_log': logs.append, '_VNF_CONTROL_EXCEPTIONS': (), '_vnf_text': str})
    def broken_game(*args):
        calls.append('game')
        if game_fails:
            raise ValueError('game callback failed')
    def broken_shim(*args):
        calls.append('shim')
        raise ValueError('shim callback failed')
    ns['_vnf_register_label_callback'](broken_shim)
    ns['_vnf_register_label_callback'](lambda *args: calls.append('mod'))
    config.label_callback = broken_game  # ordinary init/define after shim init -990
    ns['_vnf_reassert_label_callbacks']()
    ns['_vnf_reassert_label_callbacks']()
    if game_fails:
        with pytest.raises(ValueError, match='game callback failed'):
            config.label_callback('start', False)
    else:
        config.label_callback('start', False)
    # Observation precedes the legacy game callback so native control flow
    # cannot hide the occurrence. Shim errors are logged; game errors escape.
    assert calls == ['shim', 'mod', 'game']
    assert len(logs) == 1


def test_save_namespace_boot_failure_reports_then_exits_without_player_fallback():
    calls = []
    class Quit(Exception):
        pass
    def quit_game():
        calls.append('quit')
        raise Quit()
    def collide(slot):
        raise ValueError("Save namespace spelling collides with existing namespace 'Run1'.")
    ns = load_shim_functions('_vnf_apply_initial_save_slot', namespace={
        'vnf_player': NS(enabled=True, save_slot='run1', _launch_file={'launch_id': 'ours'}),
        '_vnf_apply_save_slot': collide, '_vnf_text': str, '_vnf_log': lambda text: calls.append(('log', text)),
        '_vnf_record_launch_registration': lambda *a, **k: calls.append(('receipt', a, k)),
        'renpy': NS(quit=quit_game)})
    with pytest.raises(Quit):
        ns['_vnf_apply_initial_save_slot']()
    assert calls[0][0] == 'receipt' and calls[0][1][1] == 'failed'
    assert 'Run1' in calls[0][2]['reason']
    assert calls[-1] == 'quit'


def test_label_callback_engine_control_flow_is_not_swallowed():
    class Jump(Exception):
        pass
    calls = []
    jump = Jump()
    def game(*a):
        raise jump
    config = NS(label_callback=game)
    ns = load_shim_functions('_vnf_register_label_callback', namespace={
        'renpy': NS(config=config), 'vnf_player': NS(enabled=True), '_vnf_runtime': NS(), '_VNF_NATIVE_LIST_TYPE': list,
        '_VNF_CONTROL_EXCEPTIONS': (Jump,), '_vnf_text': str, '_vnf_log': calls.append})
    ns['_vnf_register_label_callback'](lambda *a: calls.append('mod'))
    with pytest.raises(Jump) as raised:
        config.label_callback('start', False)
    assert raised.value is jump
    assert calls == ['mod']


@pytest.mark.parametrize('command', ['save', 'load', 'back', 'advance'])
@pytest.mark.parametrize('with_story', [False, True])
def test_quiet_hides_confirmations_but_keeps_returned_story(monkeypatch, capsys, command, with_story):
    from test_handlers import MockClient
    session = MockClient()
    monkeypatch.setattr(cli, '_make_session', lambda *a: session)
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    result = dict(success=True, command=command, confirmed=True, slot='1-1')
    if with_story:
        result.update(text='A tick ✓ on the door.', pending='1: Continue')
    monkeypatch.setattr(cli, 'handle_tool', lambda *a: result)
    args = Namespace(json=False, quiet=True, wait=False, slot='1-1', name='Checkpoint')
    assert getattr(cli, 'cmd_' + command)(args, None) == 0
    output = capsys.readouterr().out
    if with_story:
        assert 'A tick ✓ on the door.' in output and '1: Continue' in output
    else:
        assert output == ''


def test_undeclared_adapter_warns_but_explicit_minimum_remains_compatible(tmp_path):
    import warnings
    from vnflight.mod_fetch import validate_shim_api
    shim = tmp_path / 'vnflight.rpy'
    shim.write_text('init python:\n    _vnf_shim_api = 2\n')
    with pytest.warns(RuntimeWarning, match='assuming API 1'):
        validate_shim_api({'file': 'legacy.rpy'}, shim)
    with warnings.catch_warnings(record=True) as caught:
        validate_shim_api({'requires_shim_api': 1}, shim)
    assert not caught
    with warnings.catch_warnings(record=True) as caught:
        validate_shim_api({'file': 'legacy.rpy'}, shim, warn_legacy=False)
    assert not caught  # Observing/discovering games must not emit install notices.
    with pytest.raises(ValueError, match='requires shim API 3'):
        validate_shim_api({'requires_shim_api': 3}, shim)
