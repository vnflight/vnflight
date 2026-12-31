"""Real CLI/MCP diagnostic outcomes retain HTTP evidence and recovery ids."""
from contextlib import contextmanager
import json
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

import pytest

from credential_helpers import provision
from test_command_eviction_http import cli_environment
from test_input_retirement_http import bridge, shim


@contextmanager
def diagnostic_mcp(peer, directory, *, reply_timeout=8.0):
    environment = cli_environment(peer, directory)
    process = subprocess.Popen([sys.executable, '-B', '-m', 'vnflight.mcp',
        '--bridge', peer.bridge_url, '--session-file', environment['VNFLIGHT_SESSION_ENVELOPE'],
        '--capabilities', 'play,diagnostic,admin'], env=environment, cwd=directory,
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

    def request(method, params, *, notification=False):
        nonlocal serial
        serial += 1
        message = dict(jsonrpc='2.0', method=method, params=params)
        if not notification:
            message['id'] = serial
        process.stdin.write(json.dumps(message) + '\n')
        process.stdin.flush()
        if notification:
            return None
        deadline = time.monotonic() + reply_timeout
        while time.monotonic() < deadline:
            response = replies.get(timeout=max(.001, deadline - time.monotonic()))
            if response.get('id') == serial:
                assert 'error' not in response, response
                return response['result']
        raise AssertionError('MCP response deadline exceeded')

    try:
        request('initialize', dict(protocolVersion='2024-11-05', capabilities={},
            clientInfo={'name': 'owned-diagnostic-test', 'version': '1'}))
        request('notifications/initialized', {}, notification=True)

        def call(name, arguments):
            result = request('tools/call', dict(name=name, arguments=arguments))
            return result, json.loads(result['content'][0]['text'])

        call('set_format', {'format': 'debug'})
        yield call
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.terminate()  # Only this owned, piped Python subprocess.
            process.wait(timeout=30)
        for reader in readers:
            reader.join(timeout=3)
            assert not reader.is_alive()
        process.stdout.close()
        process.stderr.close()
        Path(environment['VNFLIGHT_SESSION_ENVELOPE']).unlink(missing_ok=True)
        assert process.returncode == 0, ''.join(errors)


@contextmanager
def completing_peer(peer, success):
    """Supply one explicit native-result model, without executing a game."""
    stopped = threading.Event()
    commands, errors = [], []

    def complete():
        try:
            while not stopped.wait(.01):
                code, response = shim(peer, 'GET', 'command')
                assert code == 200
                command = response['command']
                if command is not None:
                    commands.append(command)
                    event = dict(type='command_result', command=command['name'], nonce=command['nonce'],
                                 success=success, owned_diagnostic=True)
                    if not success:
                        event.update(reason='owned_diagnostic_refusal', error='Owned diagnostic is unavailable')
                    assert shim(peer, 'POST', 'event', event)[0] == 200
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=complete)
    thread.start()
    try:
        yield commands
    finally:
        stopped.set()
        thread.join(timeout=3)
        assert not thread.is_alive() and not errors, errors


def test_mcp_progress_reports_read_failure_and_retains_the_late_receipt(bridge, tmp_path):
    peer = provision(bridge, 'owned-mcp-progress')
    # Ordinary commands now allow 45 seconds for slow engine work. Wait for
    # that real deadline; the old eight-second fixture killed the MCP early.
    with diagnostic_mcp(peer, tmp_path / 'mcp', reply_timeout=55) as call:
        envelope, body = call('progress', {})
        command = shim(peer, 'GET', 'command')[1]['command']
        assert command is not None and command['name'] == 'progress'
        assert envelope['isError'] is True and body['success'] is False
        assert body['action_outcome'] != 'unconfirmed'
        assert body['read_only'] and body['reason'] == 'query_unavailable'
        assert body['mutation_may_have_applied'] is False and body['retry_safe'] is True
        assert 'command_nonce' not in body and not body.get('acceptance_unknown')
        assert shim(peer, 'POST', 'event', dict(type='command_result', command='progress',
            nonce=command['nonce'], success=True, owned_diagnostic=True))[0] == 200
        recovered, result = call('command', {'name': 'progress', 'command_nonce': command['nonce']})
        assert recovered['isError'] is False and result['action_outcome'] == 'applied'
        assert result['nonce'] == command['nonce'] and result['owned_diagnostic']
        assert shim(peer, 'GET', 'command')[1]['command'] is None
        with completing_peer(peer, True) as fresh_commands:
            _, retried = call('progress', {})
        assert retried['success'] and retried['read_only']
        assert len(fresh_commands) == 1 and fresh_commands[0]['nonce'] != command['nonce']


@pytest.mark.parametrize('success', [False, True])
def test_mcp_progress_keeps_definite_receipt_outcomes(bridge, tmp_path, success):
    peer = provision(bridge, 'owned-mcp-progress-receipt')
    with diagnostic_mcp(peer, tmp_path / 'mcp') as call, completing_peer(peer, success) as commands:
        envelope, body = call('progress', {})
    assert len(commands) == 1
    assert envelope['isError'] is False  # A native refusal is a normal game result.
    assert body['success'] is success and body['owned_diagnostic']
    assert body['nonce'] == commands[0]['nonce']
    assert body['action_outcome'] == ('applied' if success else 'failed')


def test_mcp_inspect_propagates_failed_state_read_after_live_control(bridge, tmp_path):
    peer = provision(bridge, 'owned-mcp-inspect')
    with diagnostic_mcp(peer, tmp_path / 'mcp') as call:
        live, live_body = call('inspect', {})
        assert live['isError'] is False and live_body['action_outcome'] == 'applied'
        assert 'config' in live_body
        bridge.shutdown()
        bridge.server_close()
        failed, failed_body = call('inspect', {})
        assert failed['isError'] is True
        # The read keeps its concrete transport reason; closed loopback ports
        # may refuse immediately or exhaust the bounded connect retry.
        assert failed_body['reason'] in ('state_read_failed', 'request_timeout', 'bridge_unreachable')
        assert failed_body['http_status'] == 0
        assert failed_body['success'] is False and failed_body['action_outcome'] == 'failed'
        assert 'config' not in failed_body


@pytest.mark.parametrize('success', [None, False, True])
def test_cli_inspect_preserves_uncertainty_and_definite_receipts(bridge, tmp_path, success):
    peer = provision(bridge, 'owned-cli-inspect')
    directory = tmp_path / 'cli'
    environment = cli_environment(peer, directory)

    def invoke(arguments):
        return subprocess.run([sys.executable, '-B', '-m', 'vnflight.cli', '--debug-json', *arguments],
            env=environment, cwd=directory, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding='utf-8', timeout=8,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

    try:
        if success is None:
            process = invoke(['inspect'])
            command = shim(peer, 'GET', 'command')[1]['command']
            body = json.loads(process.stdout)
            assert command is not None and command['name'] == 'inspect'
            # inspect is a read-only query: a lost reply is a failed read to
            # retry (exit 1), never an unconfirmed action (matches progress/MCP).
            assert process.returncode == 1
            assert body['success'] is False and body['read_only'] is True
            assert body['mutation_may_have_applied'] is False and body['retry_safe'] is True
            assert shim(peer, 'POST', 'event', dict(type='command_result', command='inspect',
                nonce=command['nonce'], success=True, owned_diagnostic=True))[0] == 200
            recovered = invoke(['cmd', 'inspect', '--command-nonce', command['nonce']])
            assert recovered.returncode == 0
            result = json.loads(recovered.stdout)
            assert result['nonce'] == command['nonce'] and result['owned_diagnostic']
            assert shim(peer, 'GET', 'command')[1]['command'] is None
        else:
            with completing_peer(peer, success) as commands:
                process = invoke(['inspect'])
            body = json.loads(process.stdout)
            assert len(commands) == 1
            assert process.returncode == (0 if success else 1)
            assert body['success'] is success and body['owned_diagnostic']
            assert body['nonce'] == commands[0]['nonce']
    finally:
        Path(environment['VNFLIGHT_SESSION_ENVELOPE']).unlink(missing_ok=True)
