"""Actual MCP JSON-RPC envelopes agree with shared public outcome semantics."""
from contextlib import contextmanager
import json
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

from credential_helpers import provision
from test_command_eviction_http import cli_environment
import pytest

from test_input_retirement_http import bridge, shim  # noqa: F401


def retire(peer):
    # The quit callback publishes process_exiting, which closes the stream
    # and retires the owned reservation (game_ended no longer exists).
    assert shim(peer, 'POST', 'event', dict(type='process_exiting', reason='quit'))[0] == 200
    stop = time.monotonic() + 3
    while time.monotonic() < stop:
        code, final = peer._get('/state')
        if code == 200 and final.get('reservation_ended') is True:
            return final
        time.sleep(.01)
    pytest.fail('Owned reservation did not retire')


@contextmanager
def mcp_peer(peer, directory, *, capabilities=None, bound=True, games_dir=None):
    environment = cli_environment(peer, directory)
    if not bound:
        from vnflight.credentials import update_session
        # This newly created test session has never launched a process. Model
        # an unbound agent without mutating the bridge fixture's reservation.
        update_session(environment['VNFLIGHT_SESSION_ENVELOPE'],
                       lambda doc: doc.update(active_reservation=None, reservations={},
                                              launcher_token=peer.fixture_launcher_token))
    process = subprocess.Popen([sys.executable, '-B', '-m', 'vnflight.mcp',
        '--bridge', peer.bridge_url, '--session-file', environment['VNFLIGHT_SESSION_ENVELOPE'],
        *(['--slot', str(peer.credential.binding.slot_id)] if bound else []),
        *(['--games-dir', str(games_dir)] if games_dir is not None else []),
        *(['--capabilities', capabilities] if capabilities else [])], env=environment, cwd=directory,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    replies, errors = queue.Queue(), []

    def stdout():
        for line in process.stdout:
            if line.strip():
                replies.put(json.loads(line))

    def stderr():
        for line in process.stderr:
            errors.append(line)
            del errors[:-20]

    readers = [threading.Thread(target=stdout), threading.Thread(target=stderr)]
    for reader in readers:
        reader.start()
    serial = 0
    received = {}

    def receive(identity):
        if identity in received:
            return received.pop(identity)
        stop = time.monotonic() + 8
        while time.monotonic() < stop:
            response = replies.get(timeout=max(.001, stop - time.monotonic()))
            if response.get('id') == identity:
                return response
            received[response.get('id')] = response
        raise AssertionError('MCP response deadline exceeded')

    def request(method, params, *, notification=False, wait=True):
        nonlocal serial
        serial += 1
        message = dict(jsonrpc='2.0', method=method, params=params)
        if not notification:
            message['id'] = serial
        process.stdin.write(json.dumps(message) + '\n')
        process.stdin.flush()
        if notification:
            return None
        if not wait:
            return serial
        response = receive(serial)
        assert 'error' not in response, response
        return response['result']

    try:
        request('initialize', dict(protocolVersion='2024-11-05', capabilities={},
            clientInfo={'name': 'owned-outcome-test', 'version': '1'}))
        request('notifications/initialized', {}, notification=True)

        def call(name, arguments):
            result = request('tools/call', dict(name=name, arguments=arguments))
            content = json.loads(result['content'][0]['text'])
            return result, content
        call.start = lambda name, arguments: request('tools/call', dict(name=name, arguments=arguments), wait=False)
        call.cancel = lambda identity: request('notifications/cancelled', {'requestId': identity}, notification=True)
        call.receive = receive
        call.errors = errors

        yield call
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()  # Only this fixture's Popen-owned subprocess.
            process.wait(timeout=30)
        for reader in readers:
            reader.join(timeout=3)
            assert not reader.is_alive()
        process.stdout.close()
        process.stderr.close()
        Path(environment['VNFLIGHT_SESSION_ENVELOPE']).unlink(missing_ok=True)
        assert process.returncode == 0, ''.join(errors)


def test_stdio_definite_refusals_are_errors_but_pending_and_uncertainty_are_not(bridge, tmp_path):
    peer = provision(bridge, 'owned-mcp-outcomes')
    with mcp_peer(peer, tmp_path / 'mcp') as call:
        applied, applied_body = call('set_format', {'format': 'debug'})
        refused, refused_body = call('load', {'slot': ''})
        disabled, disabled_body = call('owned_disabled_tool', {})
        assert shim(peer, 'POST', 'request', dict(type='input_request', id='name', prompt='Name?'))[0] == 200
        denied, hidden = call('input_text', {'text': 'unseen', 'wait': False})
        # A binding refusal is an ordinary MCP result, with no text submitted.
        assert not denied['isError'] and hidden['reason'] == 'input_prompt_changed'
        assert hidden['action_outcome'] == 'refused' and hidden['accepted'] is False
        assert shim(peer, 'GET', 'action?request_id=name')[1]['action'] is None
        _, shown = call('state', {})
        assert shown['pending']['id'] == 'name'
        pending, pending_body = call('input_text', {'text': 'owned text', 'wait': False, 'timeout': .2})
        assert shim(peer, 'GET', 'action?request_id=name')[1]['action'] is not None
        retire(peer)
        bridge.slots._MAX_TRANSACTION_ARCHIVES = 0
        bridge.slots._prune_transaction_archives()
        uncertain, uncertain_body = call('input_text', {'text': 'owned text', 'wait': False, 'timeout': .2})

    assert applied['isError'] is False and applied_body['action_outcome'] == 'applied'
    assert applied_body['format'] == 'debug'
    assert pending['isError'] is False and pending_body['action_outcome'] == 'pending'
    assert pending_body['accepted'] is True and pending_body['confirmed'] is False
    assert uncertain['isError'] is False and uncertain_body['action_outcome'] == 'unconfirmed'
    assert uncertain_body['success'] is False and uncertain_body['outcome_unconfirmed'] is True
    assert uncertain_body['input_pending'] is False and uncertain_body['retry_safe'] is False
    assert refused_body['reason'] == 'invalid_load_arguments'
    assert refused_body['success'] is False and refused_body['mutation_may_have_applied'] is False
    assert refused['isError'] is True
    assert disabled_body['error'] == 'tool_not_enabled' and disabled['isError'] is True


def test_stdio_disabled_choice_is_a_normal_game_result(bridge, tmp_path):
    peer = provision(bridge, 'owned-mcp-disabled-choice')
    game = bridge.slots.get(peer.credential.binding.slot_id)
    game.push_event(dict(type='context', context='in_game'))
    game.set_pending_request(dict(type='choice_request', id='menu', choices=['Available']))
    game.push_event(dict(type='game_state', interactions=[
        dict(id='blocked', type='choice', source='choice', display_label='Unavailable',
             disabled=True, binding_revision=1),
        dict(id='available', type='choice', source='choice', display_label='Available',
             disabled=False, binding_revision=2)]))
    with mcp_peer(peer, tmp_path / 'mcp') as call:
        call('set_format', {'format': 'json'})
        call('state', {})
        envelope, body = call('act', {'target': 'Unavailable', 'wait': False})
    assert 'disabled' in body['error']
    assert body['action_outcome'] in {'failed', 'refused'} and envelope['isError'] is False
    assert not game.pending_commands and not game._act_transactions


def test_stdio_reserved_command_arguments_are_tool_errors_without_submission(bridge, tmp_path):
    peer = provision(bridge, 'owned-mcp-reserved-arguments')
    game = bridge.slots.get(peer.credential.binding.slot_id)
    with mcp_peer(peer, tmp_path / 'mcp', capabilities='all') as call:
        call('set_format', {'format': 'debug'})
        for name in ('_nonce', '_private', 'self', 'ctx', 'params', 'command_name', 'cmd_name'):
            envelope, body = call('command', {'name': 'owned_counter', 'args': {name: 'reserved'}})
            assert envelope['isError'] is True
            assert body.get('reason') == 'invalid_arguments' and body.get('success') is False, body
    assert not game.pending_commands and not game._recent_command_nonces


def test_stdio_expired_claim_and_unreachable_bridge_are_tool_errors(bridge, tmp_path):
    peer = provision(bridge, 'owned-mcp-tool-failure')
    with mcp_peer(peer, tmp_path / 'mcp') as call:
        call('set_format', {'format': 'json'})
        retire(peer)
        bridge.slots._MAX_TRANSACTION_ARCHIVES = 0
        bridge.slots._prune_transaction_archives()
        envelope, body = call('state', {})
        assert envelope['isError'] is True and body['reason'] == 'reservation_ended'
        bridge.shutdown()
        bridge.server_close()
        envelope, body = call('state', {})
        assert envelope['isError'] is True and body['reason'] == 'bridge_unavailable'
        # The default play tools have no lifecycle controls.
        assert 'bridge_connect' not in body['error'] and 'operator' in body['error']
        assert body['action_outcome'] == 'refused'


@pytest.mark.parametrize('route', ['set_format', 'per_call'])
def test_stdio_save_and_load_run_under_the_debug_format(bridge, tmp_path, route):
    """The debug reply format is frontend bookkeeping, never an unknown save/load argument."""
    peer = provision(bridge, 'owned-mcp-debug-save-load')
    results = []
    with mcp_peer(peer, tmp_path / 'mcp', capabilities='all') as call:
        if route == 'set_format':
            call('set_format', {'format': 'debug'})
        for name, arguments in (('save', {'name': 'owned'}), ('load', {'name': 'owned'}),
                                ('command', {'name': 'load', 'args': {'slot': 'owned'}})):
            if route == 'per_call':
                arguments = dict(arguments, format='debug')
            identity = call.start(name, arguments)
            delivered = None
            deadline = time.monotonic() + 8
            while delivered is None and time.monotonic() < deadline:
                code, response = shim(peer, 'GET', 'command')
                assert code == 200
                delivered = response['command']
                if delivered is None:
                    time.sleep(.01)
            assert delivered is not None, (name, call.errors)
            # No game runs here: the owned shim refuses the delivered command.
            assert shim(peer, 'POST', 'event', dict(
                type='command_result', command=delivered['name'], nonce=delivered['nonce'],
                success=False, reason='owned_probe_refusal', error='Owned probe did not run it'))[0] == 200
            response = call.receive(identity)
            results.append((name, delivered['name'], json.loads(response['result']['content'][0]['text'])))
    for name, delivered, body in results:
        assert delivered == ('load' if name == 'command' else name)
        assert 'Unknown' not in str(body.get('error')), (name, body)
        assert body.get('reason') not in {'invalid_load_arguments', 'invalid_save_arguments'}, (name, body)
