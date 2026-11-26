"""Retired generic work cannot execute on another timeline or wait forever.

The authenticated bridge and public client are real. The owned shim counter
uses our executor without modeling native engine execution.
"""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from credential_helpers import agent_environment, provision
from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge, retire, shim  # noqa: F401
from vnflight.action_outcome import action_exit_code, action_recovery, mcp_tool_failed
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_tool


def accepted_command(server, stage, *, name=None):
    client = provision(server, 'owned-command-retirement')
    state = server.slots.get(client.credential.binding.slot_id)
    assert shim(client, 'POST', 'event', dict(type='narration', text='Owned old timeline.'))[0] == 200
    raw = client.state()
    body = dict(name=name or ('inventory_scan' if stage == 'deferred' else 'owned_counter'),
                nonce='original', args={'amount': 1},
                **{key: raw[key] for key in ('instance_id', 'reset_generation', 'command_replay_epoch')})
    assert client._post('/command', body)[0] == 200
    if stage != 'queued':
        assert shim(client, 'GET', 'command')[1]['command'] == body
    if stage in ('deferred', 'complete'):
        receipt = dict(type='command_result', command=body['name'], nonce=body['nonce'], success=True,
                       execution_pending=stage == 'deferred')
        if stage == 'deferred':
            receipt['expected_duration'] = 300
        assert shim(client, 'POST', 'event', receipt)[0] == 200
    return client, state, body


def observe(client, body):
    code, answer = client._post('/command-result', dict(name=body['name'], nonce=body['nonce']))
    assert code == 200, answer
    return answer['command_result']


@pytest.mark.parametrize('boundary', ['process_exiting', 'free'])
@pytest.mark.parametrize('stage', ['queued', 'dispatched', 'deferred', 'complete'])
def test_closed_reservation_has_terminal_command_outcome(bridge, boundary, stage):
    client, state, body = accepted_command(bridge, stage)
    if boundary == 'process_exiting':
        retire(client)
    else:
        assert bridge.slots.free(client.credential.binding.slot_id)
    assert not state.pending_commands
    receipt = observe(client, body)
    assert receipt.get('execution_pending') is not True
    if stage == 'complete':
        assert receipt['success'] and not receipt.get('command_retired')
    else:
        assert receipt['pending'] is False and receipt['command_retired'] is True
        assert receipt['outcome_unconfirmed'] is (stage != 'queued')
        assert receipt['mutation_may_have_applied'] is (stage != 'queued')
        assert receipt['retry_safe'] is (stage == 'queued')
    # A different observer has no in-memory continuation. Repeated recovery
    # reads the terminal outcome promptly and never submits another operation.
    for _ in range(2):
        observer = BridgeClient(client.bridge_url, credential=client.credential)
        calls = []
        request = observer._request
        def counted(method, url, *args, **kwargs):
            calls.append((method, url))
            return request(method, url, *args, **kwargs)
        observer._request = counted
        started = time.monotonic()
        answer = handle_tool(HandlerContext(observer), 'command', dict(
            name=body['name'], args=body['args'], command_nonce=body['nonce'],
            _transport_deadline=time.monotonic() + 2))
        assert time.monotonic() - started < 1
        assert not any(method == 'POST' and url.endswith('/command') for method, url in calls)
        assert answer['action_outcome'] == ('applied' if stage == 'complete' else
                                           'refused' if stage == 'queued' else 'unconfirmed')
        assert action_exit_code(answer) == (0 if stage == 'complete' else 1 if stage == 'queued' else 3)
        assert mcp_tool_failed('command', answer) is False
        if stage != 'complete':
            assert action_recovery(answer) == 'state'
            assert 'retry with command_nonce' not in str(answer)


@pytest.mark.parametrize('event', [dict(type='game_started'),
    dict(type='left_to_title'), dict(type='game_resumed', reason='rollback')])
def test_dispatched_body_never_executes_on_replacement_timeline(bridge, event):
    peer = CounterPeer(bridge)
    assert shim(peer.client, 'POST', 'event', dict(type='narration', text='Owned old timeline.'))[0] == 200
    raw = peer.client.state()
    body = dict(peer.original, **{key: raw[key] for key in ('instance_id', 'reset_generation', 'command_replay_epoch')})
    assert peer.client._post('/command', body)[0] == 200
    assert shim(peer.client, 'GET', 'command')[1]['command'] == body
    # Lost first response: no executor saw the command. A new poll under the
    # replacement epoch must not let the old operation execute there.
    assert shim(peer.client, 'POST', 'event', copy.deepcopy(event))[0] == 200
    peer.namespace['_vnf_runtime'].command_poll_epoch = object()
    with peer.state._lock:
        peer.state._recent_command_nonces[body['nonce']]['reserved_at'] = 0
    assert peer.dispatch() is False
    assert peer.effects == []
    receipt = observe(peer.client, body)
    assert receipt['outcome_unconfirmed'] and receipt['pending'] is False
    # Even a direct resend of the exact original envelope returns evidence,
    # never another queue entry. A changed envelope still fails identity.
    code, answer = peer.client._post('/command', body)
    assert code == 200 and answer['command_result'] == receipt
    assert peer.client._post('/command', dict(body, args={'amount': 2}))[0] == 400
    assert peer.dispatch() is False


@pytest.mark.parametrize('boundary', ['rollback', 'reset', 'free'])
def test_deferred_ack_outside_queue_is_retired(bridge, boundary):
    client, state, body = accepted_command(bridge, 'deferred')
    assert not state.pending_commands
    if boundary == 'free':
        assert bridge.slots.free(client.credential.binding.slot_id)
    elif boundary == 'reset':
        assert state.reset()
    else:
        assert shim(client, 'POST', 'event', dict(type='game_resumed', reason='rollback'))[0] == 200
    receipt = observe(client, body)
    assert receipt['command_retired'] and receipt['outcome_unconfirmed']
    assert receipt['pending'] is False and receipt['execution_pending'] is False
    assert not receipt['retry_safe'] and 'expected_duration' not in receipt


@pytest.mark.parametrize('keep_identity', [False, True])
def test_transcript_only_pending_ack_retires_without_new_ledger(bridge, keep_identity):
    client, state, body = accepted_command(bridge, 'deferred')
    with state._lock:
        state._delivered_command_result_nonces.clear()
        if not keep_identity:
            state._recent_command_nonces.clear()
    assert shim(client, 'POST', 'event', dict(type='game_resumed', reason='rollback'))[0] == 200
    receipt = observe(client, body)
    assert receipt['command_retired'] and receipt['outcome_unconfirmed']
    assert not receipt['execution_pending']
    assert len(state._recent_command_nonces) == int(keep_identity)
    assert len(state._delivered_command_result_nonces) <= state._MAX_COMMAND_RESULT_NONCES


@pytest.mark.parametrize('stage', ['queued', 'dispatched', 'deferred'])
def test_late_native_completion_only_resolves_dispatched_uncertainty(bridge, stage):
    client, state, body = accepted_command(bridge, stage)
    assert shim(client, 'POST', 'event', dict(type='game_resumed', reason='rollback'))[0] == 200
    interrupted = observe(client, body)
    # Exercise transcript fallback rather than relying on the fast cache.
    state._delivered_command_result_nonces.clear()
    final = dict(type='command_result', command=body['name'], nonce=body['nonce'], success=True,
                 execution_pending=False, value='definitive-native-result')
    assert shim(client, 'POST', 'event', final)[0] == 200
    receipt = observe(client, body)
    if stage == 'queued':
        assert receipt == interrupted  # Known non-execution cannot become success.
    else:
        assert receipt['success'] and receipt['value'] == 'definitive-native-result'
        assert not receipt.get('command_retired')
    state._delivered_command_result_nonces.clear()
    assert shim(client, 'POST', 'event', dict(final, execution_pending=True, expected_duration=300))[0] == 200
    assert observe(client, body) == receipt
    assert not state.pending_commands
    assert state._recent_command_nonces[body['nonce']].get('execution_pending') is not True
    observer = BridgeClient(client.bridge_url, credential=client.credential)
    assert observer._wait_command_result(body['name'], timeout=1, command_nonce=body['nonce'],
        match=lambda row: row.get('nonce') == body['nonce']) == receipt


def test_definitive_native_failure_is_never_replaced_by_interruption_or_success(bridge):
    client, state, body = accepted_command(bridge, 'dispatched')
    refused = dict(type='command_result', command=body['name'], nonce=body['nonce'], success=False,
                   execution_pending=False, reason='owned_game_refusal', error='Owned refusal.')
    assert shim(client, 'POST', 'event', refused)[0] == 200
    receipt = observe(client, body)
    assert shim(client, 'POST', 'event', dict(type='game_resumed', reason='rollback'))[0] == 200
    state._delivered_command_result_nonces.clear()
    assert shim(client, 'POST', 'event', dict(refused, success=True, error=None))[0] == 200
    assert observe(client, body) == receipt
    assert bridge.slots.free(client.credential.binding.slot_id)
    state._delivered_command_result_nonces.clear()
    assert observe(client, body) == receipt
    assert not receipt.get('command_retired') and mcp_tool_failed('command', receipt) is False


def test_retired_identity_and_receipt_eviction_remain_bounded_and_cannot_reexecute(bridge):
    peer = CounterPeer(bridge)
    peer.state._MAX_COMMAND_NONCES = peer.state._MAX_COMMAND_RESULT_NONCES = 2
    raw = peer.client.state()
    body = dict(peer.original, **{key: raw[key] for key in ('instance_id', 'reset_generation', 'command_replay_epoch')})
    assert peer.client._post('/command', body)[0] == 200
    assert shim(peer.client, 'GET', 'command')[1]['command'] == body
    assert shim(peer.client, 'POST', 'event', dict(type='game_resumed', reason='rollback'))[0] == 200
    peer.churn(count=6)
    assert len(peer.state._recent_command_nonces) <= 4
    assert len(peer.state._delivered_command_result_nonces) <= 2
    assert body['nonce'] not in peer.state._recent_command_nonces
    code, result = peer.client._post('/command', body)
    assert code == 400 and result['reason'] == 'command_replay_window_expired'
    # Once all original receipt history expires, the saved first-envelope
    # replay window still refuses. No tombstone/extra retention is required.
    peer.state.transcript.clear()
    code, result = peer.client._post('/command', body)
    assert code == 400 and result['reason'] == 'command_replay_window_expired'
    assert peer.dispatch() is False and peer.effects == []


@pytest.mark.parametrize('stage', ['queued', 'dispatched', 'deferred'])
def test_failed_free_does_not_publish_command_retirement(bridge, monkeypatch, stage):
    client, state, body = accepted_command(bridge, stage)
    commit = state._commit_terminal_journal
    monkeypatch.setattr(state, '_commit_terminal_journal', lambda *args, **kwargs: False)
    assert not bridge.slots.free(client.credential.binding.slot_id)
    assert 'cancelled_result' not in state._recent_command_nonces[body['nonce']]
    assert not any(row.get('command_retired') for row in state.transcript)
    assert state._recent_command_nonces[body['nonce']].get('execution_pending', False) is (stage == 'deferred')
    monkeypatch.setattr(state, '_commit_terminal_journal', commit)
    assert bridge.slots.free(client.credential.binding.slot_id)
    assert observe(client, body)['command_retired']


def test_reset_projection_keeps_live_deferred_ack_until_generation_commit(bridge, monkeypatch):
    client, state, body = accepted_command(bridge, 'deferred')
    generation = state.reset_generation
    persist = state._persist_transaction_meta
    monkeypatch.setattr(state, '_persist_transaction_meta', lambda **kwargs: False)
    assert state.reset() is False
    assert state.reset_generation == generation
    assert 'cancelled_result' not in state._recent_command_nonces[body['nonce']]
    assert state._recent_command_nonces[body['nonce']]['execution_pending'] is True
    monkeypatch.setattr(state, '_persist_transaction_meta', persist)
    assert state.reset()
    assert state.reset_generation == generation + 1
    assert observe(client, body)['command_retired']


@pytest.mark.parametrize('name', ['start', 'load', 'rewind', 'quit'])
def test_causal_native_completion_survives_its_boundary(bridge, name):
    client = provision(bridge, 'owned-causal-command')
    state = bridge.slots.get(client.credential.binding.slot_id)
    raw = client.state()
    body = dict(name=name, nonce='cause', args={'slot': '1-owned'} if name == 'load' else {},
                **{key: raw[key] for key in ('instance_id', 'reset_generation', 'command_replay_epoch')})
    assert client._post('/command', body)[0] == 200
    assert shim(client, 'GET', 'command')[1]['command']['nonce'] == 'cause'
    if name == 'start':
        assert state.reset(cause_nonce='cause')
        assert 'cancelled_result' not in state._recent_command_nonces['cause']
    receipt = dict(type='command_result', command=name, nonce='cause', success=True, execution_pending=False)
    if name == 'load':
        receipt.update(restore_id='owned-restore', slot='1-owned', presentation_ready=False)
        event = dict(type='game_resumed', reason='load', restore_id='owned-restore', command_nonce='cause')
    else:
        event = {'start':dict(type='game_started'), 'rewind':dict(type='game_resumed', reason='rollback'),
                 'quit':dict(type='process_exiting', reason='quit')}[name]
    assert shim(client, 'POST', 'event', receipt)[0] == 200
    assert shim(client, 'POST', 'event', event)[0] == 200
    result = observe(client, body)
    assert result['success'] and not result.get('command_retired')


def test_archive_backstop_ignores_deferred_duration_without_terminal_receipt(bridge):
    client, state, body = accepted_command(bridge, 'deferred')
    ack = observe(client, body)
    assert bridge.slots.free(client.credential.binding.slot_id)
    # Simulate missing terminal history, retaining only the earlier native ack.
    state.transcript = type(state.transcript)([row for row in state.transcript if not row.get('command_retired')])
    observer = BridgeClient(client.bridge_url, credential=client.credential)
    started = time.monotonic()
    answer = observer._wait_command_result(body['name'], timeout=.1, retained_result=ack,
        command_nonce=body['nonce'], match=lambda row: row.get('nonce') == body['nonce'],
        caller_timeout=2)
    assert time.monotonic() - started < 1
    assert answer['command_retired'] and answer['pending'] is False
    assert answer['outcome_unconfirmed'] and not answer['retry_safe']
    assert action_recovery(answer) == 'state'


def test_start_keeps_queued_session_setting(bridge):
    client, state, body = accepted_command(bridge, 'queued', name='set')
    assert shim(client, 'POST', 'event', dict(type='game_started'))[0] == 200
    assert shim(client, 'GET', 'command')[1]['command'] == body
    assert 'cancelled_result' not in state._recent_command_nonces[body['nonce']]


@pytest.mark.parametrize('stage', ['queued', 'dispatched', 'deferred'])
def test_real_cli_retired_command_exits_without_retry_loop(bridge, tmp_path, stage):
    client, state, body = accepted_command(bridge, stage)
    environment = agent_environment(client, tmp_path / 'agent', os.environ)
    environment['PYTHONDONTWRITEBYTECODE'] = '1'
    # The child imports this tree's package, also where the shell never set PYTHONPATH.
    environment['PYTHONPATH'] = os.pathsep.join(filter(None, (
        str(Path(__file__).resolve().parents[1] / 'src'), environment.get('PYTHONPATH'))))
    assert bridge.slots.free(client.credential.binding.slot_id)
    process = subprocess.run([sys.executable, '-B', '-m', 'vnflight.cli', '--json',
        'cmd', body['name'], 'amount=1', '--command-nonce', body['nonce']],
        env=environment, cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding='utf-8', timeout=10,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert process.returncode == (1 if stage == 'queued' else 3), process.stderr
    answer = json.loads(process.stdout)
    assert answer['command_retired'] and 'pending' not in answer  # friendly --json: no boolean pending
    assert answer['action_outcome'] == ('refused' if stage == 'queued' else 'unconfirmed')
    warning = answer.get('warning', '').lower()
    assert ('outcome remains unconfirmed' in warning) is (stage != 'queued')
    assert ('do not assume the action failed' in warning) is (stage != 'queued')
    assert 'retry_command' not in answer and 'retry with command_nonce' not in str(answer)
    assert not state.pending_commands
