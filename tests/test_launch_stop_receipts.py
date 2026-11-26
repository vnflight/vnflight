"""Launch and stop receipts say what happened to the game."""
import copy
import os

import pytest

from vnflight import launch_execution as execution
from vnflight.credentials import (CredentialBinding, CredentialError, Principal, agent_session_path,
                                  new_session, write_private_document)
from vnflight.launch_isolation import plan_launch
from vnflight.tool_text import render_tool_text


class LocalSession:
    def __init__(self, path, identity, data_dir, status='pending', principal=Principal.OPERATOR):
        self.path, self.data_dir, self.principal = path, data_dir, principal
        self.document = {'reservations': {identity: {'status': status, 'game_id': 'tq', 'slot_id': 3}}}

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
    return lambda: plan_launch('"' + str(exe) + '"', handoff='environment')


def _earlier_session(tmp_path):
    data = tmp_path / 'data'
    path = data / 'sessions' / 'operator' / 'old.json'
    path.parent.mkdir(parents=True)
    document = new_session(CredentialBinding('http://127.0.0.1:8385', 'old-bridge'))
    document['reservations']['old'] = dict(game_id='tq', slot_id=3, slot_token='synthetic', status='claimed')
    write_private_document(path, document)
    return data, path


def test_a_claim_held_by_an_earlier_local_session_names_its_session_file(installation, tmp_path):
    data, old_path = _earlier_session(tmp_path)
    earlier = LocalSession(old_path, 'old', data, 'claimed')
    execution.execute_plan(installation(), earlier, 'old', lambda *_: (os.getpid(), ''))
    current = LocalSession(data / 'sessions' / 'operator' / 'new.json', 'new', data)
    with pytest.raises(CredentialError) as refused:
        execution.execute_plan(installation(), current, 'new', lambda *_: pytest.fail('spawn'))
    message = str(refused.value)
    assert 'earlier session in this data folder' in message
    assert execution.stop_command_for(os.path.normcase(os.path.realpath(old_path)), 'tq') in message
    found = execution.local_session_running(current, 'TQ')
    assert found == (os.path.normcase(os.path.realpath(old_path)), 3)
    assert execution.local_session_running(current, 'other') is None
    assert execution.local_session_running(earlier, 'tq') is None  # Its own claim is not "elsewhere".


def test_a_claim_from_another_data_folder_keeps_the_operator_wording(installation, tmp_path):
    data, old_path = _earlier_session(tmp_path)
    earlier = LocalSession(old_path, 'old', data, 'claimed')
    execution.execute_plan(installation(), earlier, 'old', lambda *_: (os.getpid(), ''))
    other = LocalSession(tmp_path / 'elsewhere' / 'new.json', 'new', tmp_path / 'elsewhere')
    with pytest.raises(CredentialError, match='ask the operator') as refused:
        execution.execute_plan(installation(), other, 'new', lambda *_: pytest.fail('spawn'))
    assert str(old_path) not in str(refused.value)


def test_stop_receipt_for_a_reservation_that_never_ran_a_game():
    text = render_tool_text('stop', dict(success=True, slot_id=3, game_launch_id='x', warnings=[],
                                         no_game_running=True))
    assert text.startswith('No game was running for this reservation in slot 3; released it.')
    assert 'Stopped the game' not in text
    elsewhere = dict(game_id='tq', session_file='C:/data/old.json', slot_id=3,
                     stop_command='vnflight --session-file "C:/data/old.json" stop tq')
    text = render_tool_text('stop', dict(success=True, slot_id=4, game_launch_id='x', warnings=[],
                                         no_game_running=True, running_elsewhere=elsewhere))
    assert 'earlier session in this data folder' in text and elsewhere['stop_command'] in text
    assert render_tool_text('stop', dict(success=True, slot_id=3, game_launch_id='x', warnings=[])) \
        .startswith('Stopped the game in slot 3.')


@pytest.mark.parametrize('before, never_ran', [
    (dict(status='pending', game_id='tq', slot_id=3), True),
    (dict(status='cancelled', game_id='tq', slot_id=3), True),
    (dict(status='claimed', game_id='tq', slot_id=3, process={'pid': 1}), False),
    (dict(status='pending', game_id='tq', slot_id=3, process={'pid': 1}), False),
    (dict(status='pending', game_id='tq', slot_id=3, launch_file={'path': 'x'}), False),
])
def test_cli_stop_says_when_no_game_was_running(monkeypatch, capsys, before, never_ran):
    import argparse, json
    from types import SimpleNamespace as NS
    from vnflight import cli
    runtime = NS(selected=lambda target: ('x', dict(before)), refresh=lambda: {'reservations': {'x': dict(before)}},
                 binding=NS(bridge_url='http://127.0.0.1:1'))
    monkeypatch.setattr(cli, '_cli_runtime', lambda *a, **k: runtime)
    monkeypatch.setattr(cli, 'stop_reservation', lambda *a, **k: 3)
    monkeypatch.setattr(execution, 'local_session_running', lambda runtime, game: ('C:/data/old.json', 3))
    args = argparse.Namespace(game='tq', target_slot=None, bridge_only=False, abandon_unverified=False,
                              json=True, quiet=False)
    state = NS(data={}, save=lambda: None, invalidate_continuation=lambda key: None,
               set_cursor=lambda *a: None, set_deferred_events=lambda *a: None,
               set_delivered_action_events=lambda *a: None)
    assert cli.cmd_stop(args, state) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt.get('no_game_running', False) is never_ran
    if never_ran:
        assert receipt['running_elsewhere']['session_file'] == 'C:/data/old.json'


def test_agent_and_private_sessions_never_see_another_session_file(installation, tmp_path):
    import secrets
    data = tmp_path / 'data'
    holder = agent_session_path(data, secrets.token_hex(24))
    holder.parent.mkdir(parents=True)
    document = new_session(CredentialBinding('http://127.0.0.1:8385', 'bridge'), Principal.AGENT)
    document['reservations']['a'] = dict(game_id='tq', slot_id=1, slot_token='synthetic', status='claimed')
    write_private_document(holder, document)
    agent_a = LocalSession(holder, 'a', data, 'claimed', Principal.AGENT)
    execution.execute_plan(installation(), agent_a, 'a', lambda *_: (os.getpid(), ''))
    for caller in (LocalSession(agent_session_path(data, secrets.token_hex(24)), 'b', data,
                                principal=Principal.AGENT),
                   LocalSession(data / 'sessions' / 'operator' / 'new.json', 'b', data)):
        with pytest.raises(CredentialError, match='ask the operator') as refused:
            execution.execute_plan(installation(), caller, 'b', lambda *_: pytest.fail('spawn'))
        assert 'session-file' not in str(refused.value) and str(holder) not in str(refused.value)
        assert execution.local_session_running(caller, 'tq') is None


def test_an_agent_caller_is_not_told_an_operator_session_file(installation, tmp_path):
    import secrets
    data, old_path = _earlier_session(tmp_path)
    earlier = LocalSession(old_path, 'old', data, 'claimed')
    execution.execute_plan(installation(), earlier, 'old', lambda *_: (os.getpid(), ''))
    agent = LocalSession(agent_session_path(data, secrets.token_hex(24)), 'b', data, principal=Principal.AGENT)
    with pytest.raises(CredentialError, match='ask the operator'):
        execution.execute_plan(installation(), agent, 'b', lambda *_: pytest.fail('spawn'))
    assert execution.local_session_running(agent, 'tq') is None


def test_a_dotdot_path_out_of_the_operator_folder_is_not_named(tmp_path):
    data, old_path = _earlier_session(tmp_path)
    outside = data / 'elsewhere' / 'op.json'
    outside.parent.mkdir(parents=True)
    outside.write_bytes(old_path.read_bytes())
    caller = LocalSession(data / 'sessions' / 'operator' / 'new.json', 'new', data)
    sneaky = str(data / 'sessions' / 'operator' / '..' / '..' / 'elsewhere' / 'op.json')
    assert execution._earlier_local_session(caller, {'session': sneaky}) is None
    assert execution._earlier_local_session(caller, {'session': str(old_path)}) == \
        os.path.normcase(os.path.realpath(old_path))
