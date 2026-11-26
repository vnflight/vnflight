"""Generic nonce recovery with the real shim executor, HTTP, client and CLI.

The registered owned counter calls no engine API. Native execution is not modeled.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import ModuleType, SimpleNamespace

import pytest
import vnflight

from credential_helpers import agent_environment, provision
from test_input_retirement_http import bridge, shim  # noqa: F401
from test_shim_static import load_shim_functions


def cli_environment(peer, directory):
    environment = agent_environment(peer, directory, os.environ)
    configuration = directory / 'config.json'
    configuration.write_text('{"games": {}, "profiles": {}}', encoding='utf-8')
    environment['VNFLIGHT_CONFIG'] = str(configuration)
    environment['PYTHONPATH'] = os.pathsep.join((str(Path(vnflight.__file__).resolve().parent.parent),
                                               os.environ.get('PYTHONPATH', '')))
    environment['PYTHONDONTWRITEBYTECODE'] = '1'
    return environment


class CounterPeer:
    def __init__(self, server):
        self.client = provision(server, 'owned-command-counter')
        self.state = server.slots.get(self.client.credential.binding.slot_id)
        self.effects, self.dispatches = [], []
        self.drop_receipt = False
        runtime = ModuleType('owned_counter_runtime')
        runtime.command_result_cache, runtime.command_result_order = {}, []
        runtime.command_result_lock = threading.RLock()
        runtime.command_poll_epoch = object()
        runtime.native_command_pending = runtime._vnf_back_pending = None

        def publish(event, **kwargs):
            if self.drop_receipt:
                return False
            assert shim(self.client, 'POST', 'event', event)[0] == 200
            return True

        self.namespace = load_shim_functions(
            '_vnf_is_mapping', '_vnf_add_command_handler', '_vnf_command_refusal',
            '_vnf_flow_command_refusal', '_vnf_receipt', '_vnf_remember_command_result',
            '_vnf_buffer_polled_command', '_vnf_reject_stale_polled_command',
            '_vnf_execute_pending_command', namespace=dict(
                _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list,
                _vnf_runtime=runtime, _vnf_pending_command_box=[None],
                _vnf_command_result_cache=runtime.command_result_cache,
                _vnf_command_result_order=runtime.command_result_order,
                _vnf_client=SimpleNamespace(push_event_sync=publish, push_event=publish,
                                           has_pending_critical_events=lambda: False),
                vnf_player=SimpleNamespace(enabled=True),
                _vnf_command_handlers={}, _vnf_command_capabilities={},
                _vnf_command_causal_boundaries={}, _vnf_flow_rules={},
                _vnf_log=lambda *args: None, _vnf_text=lambda value, *args: str(value),
                _VNF_CONTROL_EXCEPTIONS=()))

        def counter(name, args):
            self.effects.append(args['amount'])
            return dict(success=True, owned_effect_count=len(self.effects))

        self.namespace['_vnf_add_command_handler']('owned_counter', counter)
        self.namespace['_vnf_add_command_handler']('owned_noop', lambda name, args: dict(success=True))
        self.original = dict(name='owned_counter', nonce='original-counter', args={'amount': 1})

    def dispatch(self):
        code, body = shim(self.client, 'GET', 'command')
        assert code == 200
        command = body['command']
        if command is None:
            return False
        self.dispatches.append(command['nonce'])
        ns = self.namespace
        assert ns['_vnf_buffer_polled_command'](command, ns['_vnf_runtime'].command_poll_epoch)
        ns['_vnf_execute_pending_command']()
        return True

    def complete(self, command):
        assert self.client._post('/command', command)[0] == 200
        assert self.dispatch()

    def churn(self, count=64):
        for index in range(count):
            self.complete(dict(name='owned_noop', nonce='other-' + str(index)))
        assert 'original-counter' not in self.state._delivered_command_result_nonces
        assert 'original-counter' not in self.namespace['_vnf_command_result_cache']
        # Model a later retry after the original dispatch reservation expires.
        # The real 64-command churn is intentionally faster than that delay.
        # A wrongly recreated queue entry must be runnable in this bounded test.
        with self.state._lock:
            retained = self.state._recent_command_nonces.get('original-counter')
            if retained is not None:
                retained['reserved_at'] = 0

    def retry(self, *, cli_directory=None, amount=1):
        def invoke():
            if cli_directory is None:
                return None, self.client.command('owned_counter', amount=amount,
                    _nonce='original-counter', _deadline=time.monotonic() + 2)
            environment = cli_environment(self.client, cli_directory)
            try:
                process = subprocess.run([sys.executable, '-B', '-m', 'vnflight.cli', '--json',
                    'cmd', 'owned_counter', 'amount=' + str(amount), '--command-nonce', 'original-counter'],
                    env=environment, cwd=cli_directory, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, encoding='utf-8', timeout=8,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                return process.returncode, json.loads(process.stdout)
            finally:
                Path(environment['VNFLIGHT_SESSION_ENVELOPE']).unlink(missing_ok=True)

        # Keep the real shim polling during the public retry: a bad requeue
        # must demonstrate its effect, not merely time out in a dormant queue.
        before = len(self.dispatches)
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(invoke)
            stop = time.monotonic() + 8
            while not result.done() and time.monotonic() < stop:
                self.dispatch()
                time.sleep(.01)
            answer = result.result(timeout=2)
        self.dispatch()
        return answer, self.dispatches[before:]


@pytest.mark.parametrize('entrypoint', ['client', 'cli'])
def test_expired_receipt_caches_recover_original_result_without_executing(
        bridge, tmp_path, entrypoint):
    peer = CounterPeer(bridge)
    peer.complete(peer.original)
    prior, dispatched = peer.retry()
    assert prior[1]['owned_effect_count'] == 1 and dispatched == []
    peer.churn()
    assert 'original-counter' in peer.state._recent_command_nonces
    assert any(event.get('nonce') == 'original-counter' for event in peer.state.transcript)
    (code, result), dispatched = peer.retry(cli_directory=tmp_path / 'cli' if entrypoint == 'cli' else None)
    assert code == (0 if entrypoint == 'cli' else None)
    assert result['success'] is True and result['owned_effect_count'] == 1
    assert peer.effects == [1] and dispatched == [] and not peer.state.pending_commands


@pytest.mark.parametrize('missing', ['receipt', 'identity', 'reset', 'expired_reset'])
def test_missing_evidence_refuses_reexecution_and_reports_uncertainty(bridge, tmp_path, missing):
    peer = CounterPeer(bridge)
    peer.complete(peer.original)
    peer.churn(65 if missing in {'identity', 'expired_reset'} else 64)
    if missing == 'receipt':
        # Use real transcript retention, not a fabricated receipt-cache state.
        peer.state._max_transcript = 1
        for value in ('later', 'latest'):
            assert shim(peer.client, 'POST', 'event', dict(type='narration', text=value))[0] == 200
        assert not any(event.get('nonce') == 'original-counter' for event in peer.state.transcript)
        assert 'original-counter' in peer.state._recent_command_nonces
    elif missing == 'identity':
        assert 'original-counter' not in peer.state._recent_command_nonces
        assert any(event.get('nonce') == 'original-counter' for event in peer.state.transcript)
    else:
        before = peer.client.state()
        assert peer.client._post('/reset', dict(origin='client', request_id='owned-reset',
            issued_against={key: before[key] for key in ('instance_id', 'reset_generation')}))[0] == 200
        assert ('original-counter' in peer.state._recent_command_nonces) == (missing == 'reset')
        assert not peer.state._delivered_command_result_nonces and not peer.state.transcript
    (code, result), dispatched = peer.retry(cli_directory=tmp_path / 'cli')
    assert code == 3 and result['action_outcome'] == 'unconfirmed'
    assert result['outcome_unconfirmed'] is True and result['mutation_may_have_applied'] is True
    assert result['success'] is False and result['retry_safe'] is False
    assert result['reason'] == ('command_retry_identity_unavailable' if missing in {'identity', 'expired_reset'}
                                else 'command_result_unavailable')
    assert peer.effects == [1] and dispatched == [] and not peer.state.pending_commands


def test_retained_generic_receipt_cannot_be_borrowed_for_an_act(bridge):
    peer = CounterPeer(bridge)
    peer.complete(peer.original)
    peer.churn(65)
    assert 'original-counter' not in peer.state._recent_command_nonces
    assert any(row.get('nonce') == 'original-counter' for row in peer.state.transcript)
    assert shim(peer.client, 'POST', 'request', dict(type='choice_request', id='menu',
        choices=['First', 'Second']))[0] == 200
    shown = peer.client.state()
    code, response = peer.client._post('/command', dict(name='act', nonce='original-counter',
        instance_id=shown['instance_id'], reset_generation=shown['reset_generation'],
        args={'index': 1, 'decision': shown['decision']}))
    assert code == 409 and response['reason'] == 'nonce_family_mismatch'
    assert not peer.dispatch() and peer.effects == [1]


@pytest.mark.parametrize('args', [{}, {'amount': 1}])
def test_unknown_command_retry_never_submits_or_claims_not_applied(bridge, monkeypatch, args):
    peer = CounterPeer(bridge)
    monkeypatch.setattr(peer.client, '_post_continuation',
                        lambda *a, **kw: pytest.fail('Recovery submitted a mutation'))
    result = peer.client.command('owned_counter', _nonce='expired-or-unknown', **args)
    assert result['outcome_unconfirmed'] and result['mutation_may_have_applied']
    assert not result['pending'] and not result['retry_safe']
    assert not peer.dispatch() and peer.effects == []


def test_pending_command_observation_preserves_queue_and_waits_for_receipt(bridge):
    peer = CounterPeer(bridge)
    assert peer.client._post('/command', peer.original)[0] == 200
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(peer.client.command, 'owned_counter', _nonce='original-counter',
                             _deadline=time.monotonic() + 3)
        stop = time.monotonic() + 2
        while not peer.dispatch() and time.monotonic() < stop:
            time.sleep(.01)
        receipt = result.result(timeout=4)
    assert receipt['success'] and receipt['owned_effect_count'] == 1
    assert peer.effects == [1] and not peer.dispatch()


def test_evicted_receipt_does_not_authorize_changed_payload(bridge):
    peer = CounterPeer(bridge)
    peer.complete(peer.original)
    peer.churn()
    (_, result), dispatched = peer.retry(amount=99)
    assert result['ok'] is False and 'different command or argument' in result['error']
    assert peer.effects == [1] and dispatched == []


@pytest.mark.parametrize('receipt_lost', [False, True])
def test_inflight_retry_keeps_lease_and_replays_shim_receipt_once(bridge, receipt_lost):
    peer = CounterPeer(bridge)
    assert peer.client._post('/command', peer.original)[0] == 200
    if receipt_lost:
        peer.drop_receipt = True
        assert peer.dispatch()
        peer.drop_receipt = False
        assert peer.effects == [1]
    else:
        # HTTP delivery can be lost before the engine ever sees the command.
        assert shim(peer.client, 'GET', 'command')[1]['command']['nonce'] == 'original-counter'
        assert peer.effects == []
    assert len(peer.state.pending_commands) == 1
    assert peer.client._post('/command', peer.original)[0] == 200
    assert len(peer.state.pending_commands) == 1 and not peer.dispatch()
    with peer.state._lock:
        peer.state._recent_command_nonces['original-counter']['reserved_at'] = 0
    assert peer.dispatch()
    assert peer.effects == [1] and not peer.state.pending_commands
    assert peer.client.command('owned_counter', amount=1, _nonce='original-counter')['owned_effect_count'] == 1
    assert not peer.dispatch()


def test_evicted_deferred_ack_waits_for_terminal_receipt_without_resubmission(bridge):
    peer = CounterPeer(bridge)
    def deferred(name, args):
        peer.effects.append(args['amount'])
        return dict(success=True, execution_pending=True, expected_duration=1)
    peer.namespace['_vnf_add_command_handler']('owned_counter', deferred)
    peer.complete(peer.original)
    peer.churn()
    assert 'original-counter' in peer.state._recent_command_nonces
    before = len(peer.dispatches)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(peer.client.command, 'owned_counter', amount=1,
                             _nonce='original-counter', _deadline=time.monotonic() + 2)
        stop = time.monotonic() + .2
        while time.monotonic() < stop:
            peer.dispatch()
            time.sleep(.01)
        assert not future.done(), 'Deferred acknowledgement became terminal success'
        assert shim(peer.client, 'POST', 'event', dict(type='command_result', command='owned_counter',
            nonce='original-counter', success=True, execution_pending=False, owned_effect_count=len(peer.effects)))[0] == 200
        result = future.result(timeout=3)
    assert result['success'] and result['owned_effect_count'] == 1
    assert peer.effects == [1] and peer.dispatches[before:] == []
    assert not peer.state.pending_commands


def test_action_receipt_replay_still_waits_for_its_transaction_journal(bridge, monkeypatch):
    from vnflight.jsonl_store import JsonlStore

    peer = CounterPeer(bridge)
    assert shim(peer.client, 'POST', 'request', dict(type='choice_request', id='owned-menu',
        choices=['First', 'Second']))[0] == 200
    observed = peer.client.state()
    command = dict(name='act', nonce='journalled-action', instance_id=observed['instance_id'],
        reset_generation=observed['reset_generation'], args={'index': 1, 'decision': observed['decision']})
    code, admitted = peer.client._post('/command', command)
    assert code == 200
    assert shim(peer.client, 'GET', 'command')[1]['command']['nonce'] == 'journalled-action'
    entered, release = threading.Event(), threading.Event()
    sync = JsonlStore.sync

    def held(stream):
        if str(stream.name) == str(peer.state._transaction_log_path):
            entered.set()
            assert release.wait(8), 'Owned journal stall exceeded its finite budget'
        return sync(stream)

    monkeypatch.setattr(JsonlStore, 'sync', staticmethod(held))
    with ThreadPoolExecutor(max_workers=1) as pool:
        receipt = pool.submit(shim, peer.client, 'POST', 'event', dict(type='command_result',
            command='act', nonce='journalled-action', success=True, owned_receipt_marker='UNSYNCED'))
        try:
            assert entered.wait(2)
            code, response = peer.client._post('/command', command)
            assert code == 503 and response['outcome'] == 'unconfirmed'
            assert 'UNSYNCED' not in str(response) and 'command_result' not in response
            # Generic observation cannot borrow an action's in-memory receipt
            # while the action's terminal journal record is still unsynced.
            query = dict(name='owned_counter', nonce='journalled-action')
            code, response = peer.client._post('/command-result', query)
            assert code == 409 and response['reason'] == 'nonce_family_mismatch'
            assert 'UNSYNCED' not in str(response) and 'command_result' not in response
            assert shim(peer.client, 'POST', 'command-result', query)[0] == 403
            assert shim(peer.client, 'GET', 'command')[1]['command'] is None
        finally:
            release.set()
        assert receipt.result(timeout=3)[0] in (200, 503)
    peer.state._durability.barrier(3)
    code, response = peer.client._post('/command', command)
    assert code == 200 and response['action_id'] == admitted['action_id']
    assert response['deduplicated'] and 'command_result' not in response
    code, result = peer.client._get('/transaction', params={'action_nonce': 'journalled-action'})
    assert code == 200
    assert sum(row.get('owned_receipt_marker') == 'UNSYNCED'
               for row in result['transaction']['events']) == 1
    assert shim(peer.client, 'GET', 'command')[1]['command'] is None
