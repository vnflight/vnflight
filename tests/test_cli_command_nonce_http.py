"""CLI omission is fresh work; an explicit invalid recovery id is refused."""
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from credential_helpers import provision
from test_command_eviction_http import cli_environment
from test_input_retirement_http import bridge, shim


def invoke(peer, directory, arguments):
    environment = cli_environment(peer, directory)
    deliveries = []
    try:
        process = subprocess.Popen([sys.executable, '-B', '-m', 'vnflight.cli', '--json', *arguments],
            env=environment, cwd=directory, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            deadline = time.monotonic() + 8
            while process.poll() is None and time.monotonic() < deadline:
                code, response = shim(peer, 'GET', 'command')
                assert code == 200
                command = response['command']
                if command is not None:
                    deliveries.append(command)
                    # No game is executed: an owned peer supplies a matching
                    # completion. Start succeeds; other commands refuse safely.
                    success = command['name'] == 'start'
                    event = dict(type='command_result', command=command['name'], nonce=command['nonce'],
                                 success=success, owned_cli_probe=True)
                    if command['name'] == 'back':
                        # Back receipts are bound to the delivered presentation
                        # timeline, even when the native action refuses.
                        event.update(instance_id=command['instance_id'],
                                     reset_generation=command['reset_generation'])
                    if not success:
                        event.update(reason='owned_probe_refusal', error='Owned probe did not execute a game command')
                    assert shim(peer, 'POST', 'event', event)[0] == 200
                time.sleep(.01)
            stdout, stderr = process.communicate(timeout=2)
            assert process.returncode in (0, 1), (process.returncode, stdout, stderr)
            return process.returncode, json.loads(stdout), deliveries
        finally:
            if process.poll() is None:
                process.terminate()  # Only this owned, piped Python child.
                process.communicate(timeout=3)
            for stream in (process.stdout, process.stderr):
                stream.close()
    finally:
        Path(environment['VNFLIGHT_SESSION_ENVELOPE']).unlink(missing_ok=True)


@pytest.mark.parametrize('arguments,command', [
    pytest.param(['cmd', 'start'], 'start', id='generic-start'),
    pytest.param(['cmd', 'save', 'slot=owned'], 'save', id='generic-save'),
    pytest.param(['cmd', 'load', 'slot=owned'], 'load', id='generic-load'),
    pytest.param(['cmd', 'back'], 'back', id='generic-back'),
    pytest.param(['save', 'owned'], 'save', id='named-save'),
    pytest.param(['load', 'owned'], 'load', id='named-load'),
    pytest.param(['back'], 'back', id='named-back'),
    pytest.param(['advance'], 'advance', id='named-advance'),
    pytest.param(['rewind'], 'rewind', id='named-rewind'),
    pytest.param(['replay'], 'replay', id='named-replay'),
    pytest.param(['set', 'text_speed', '5'], 'set', id='named-set'),
])
def test_ordinary_cli_command_omits_recovery_identity(bridge, tmp_path, arguments, command):
    peer = provision(bridge, 'owned-cli-default-nonce')
    code, result, deliveries = invoke(peer, tmp_path / 'cli', arguments)
    assert len(deliveries) == 1, result
    delivered = deliveries[0]
    assert delivered['name'] == command and isinstance(delivered['nonce'], str) and delivered['nonce']
    assert result.get('reason') != 'invalid_command_nonce' and result['owned_cli_probe'] is True
    assert code == (0 if command == 'start' else 1)
    # Friendly --json: an action tool's verdict is action_outcome.
    applied = result['success'] if 'success' in result else result['action_outcome'] == 'applied'
    assert applied is (command == 'start')
    assert shim(peer, 'GET', 'command')[1]['command'] is None


@pytest.mark.parametrize('arguments', [
    ['cmd', 'start', '--command-nonce='],
    ['cmd', 'load', '--command-nonce='],
    ['cmd', 'save', '--command-nonce='],
    ['cmd', 'back', '--command-nonce='],
    ['cmd', 'load', 'command_nonce=null'],
])
def test_cli_explicit_invalid_recovery_identity_never_admits(bridge, tmp_path, arguments):
    peer = provision(bridge, 'owned-cli-explicit-nonce')
    code, result, deliveries = invoke(peer, tmp_path / 'cli', arguments)
    assert code == 1 and result['reason'] == 'invalid_command_nonce'
    assert result['submission_attempted'] is False and deliveries == []
    game = bridge.slots.get(peer.credential.binding.slot_id)
    assert not game.pending_commands and not game._recent_command_nonces
