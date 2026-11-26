"""Public observations retain failed HTTP reads without changing polling policy."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from credential_helpers import agent_environment, provision
from test_session_runtime import running_bridge
from vnflight.credentials import update_session
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.mcp import _mcp_result_text
from vnflight.reservations import Busy


def unavailable_client(server, monkeypatch, failure):
    client = provision(server, 'owned-read-outcome', claim=failure != 'pending')
    if failure == 'busy':
        state = server.slots.get(client.credential.binding.slot_id)
        def unavailable(*args, **kwargs):
            raise Busy(not_applied=True)
        monkeypatch.setattr(state, 'get_state', unavailable)
    code, response = client._get('/state')
    assert code == (409 if failure == 'pending' else 503), response
    return client


def cli_read(client, directory, command, *, json_output=True, pending=False):
    environment = agent_environment(client, directory / 'session')
    environment['PYTHONDONTWRITEBYTECODE'] = '1'
    root = Path(__file__).resolve().parents[1]
    environment['PYTHONPATH'] = os.pathsep.join([
        str(root / 'src'), str(root / 'tests'), os.environ.get('PYTHONPATH', '')])
    if pending:
        identity = client.credential.binding.game_launch_id
        update_session(environment['VNFLIGHT_SESSION_ENVELOPE'],
                       lambda doc: doc['reservations'][identity].update(status='pending'))
    result = subprocess.run(
        [sys.executable, '-B', '-m', 'vnflight.cli', *(['--json'] if json_output else []), command],
        env=environment, cwd=directory, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
        timeout=8, creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    (directory / 'cli-output.json').write_text(json.dumps(dict(
        returncode=result.returncode, stdout=result.stdout, stderr=result.stderr), indent=2), encoding='utf-8')
    return result


@pytest.mark.parametrize('failure', ['pending', 'busy'])
@pytest.mark.parametrize('command', ['poll', 'state'])
@pytest.mark.parametrize('json_output', [True, False])
def test_cli_read_refusal_is_not_empty_success(running_bridge, tmp_path, monkeypatch,
                                              failure, command, json_output):
    client = unavailable_client(running_bridge, monkeypatch, failure)
    result = cli_read(client, tmp_path, command, json_output=json_output, pending=failure == 'pending')
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert 'no new events' not in result.stdout.lower()
    if json_output:
        payload = json.loads(result.stdout)
        assert payload['http_status'] == (409 if failure == 'pending' else 503)
        assert payload['reason'] == ('reservation_pending' if failure == 'pending' else 'reservation_busy')
        assert payload.get('action_outcome') != 'applied'
        if failure == 'busy':
            assert payload['error'] == 'reservation_busy'
            assert payload['retryable'] is True
        else:
            assert payload['retry_safe'] is True
    elif failure == 'pending':
        assert 'pending' in result.stdout.lower() and 'registered' in result.stdout.lower()
    else:
        assert 'busy' in result.stdout.lower() and 'no game' not in result.stdout.lower()


@pytest.mark.parametrize('fmt', ['json', 'text'])
def test_mcp_state_preserves_retryable_read_error(running_bridge, monkeypatch, fmt):
    client = unavailable_client(running_bridge, monkeypatch, 'busy')
    paths = []
    original = client._get
    def record_read(path, *args, **kwargs):
        paths.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(client, '_get', record_read)
    result = handle_tool(HandlerContext(client=client), 'state', {'format': fmt})
    assert paths == ['/state']  # No fallback frame may turn refusal into an observation.
    assert result['action_outcome'] != 'applied'
    assert result['http_status'] == 503 and result['retryable'] is True
    rendered = _mcp_result_text('state', {'format': fmt}, result, fmt)
    if fmt == 'json':
        payload = json.loads(rendered)
        assert payload['error'] == payload['reason'] == 'reservation_busy'
        assert payload['retryable'] is True and payload['action_outcome'] != 'applied'
        assert 'controls' not in payload
    else:
        assert 'busy' in rendered.lower()


def test_pending_state_keeps_startup_semantics(running_bridge, monkeypatch):
    client = unavailable_client(running_bridge, monkeypatch, 'pending')
    result = handle_tool(HandlerContext(client=client), 'state', {'format': 'json'})
    assert result['reason'] == 'reservation_pending' and result['retry_safe'] is True
    assert result['_data']['status'] == 'starting'
    assert result['action_outcome'] != 'applied'


def test_successful_empty_poll_stays_successful(running_bridge, tmp_path):
    client = provision(running_bridge, 'owned-quiet-read')
    result = cli_read(client, tmp_path, 'poll')
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout) == {'events': [], 'event_count': 0}


def test_busy_poll_still_retries_and_clears_error_on_success(running_bridge, monkeypatch):
    client = provision(running_bridge, 'owned-recovering-read')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state.push_event(dict(type='narration', text='After the short refusal.'))
    original = state.get_state
    calls = []
    def first_busy(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise Busy(not_applied=True)
        return original(*args, **kwargs)
    monkeypatch.setattr(state, 'get_state', first_busy)
    rows = client.poll(timeout=.5)
    assert len(calls) == 2 and [row['text'] for row in rows] == ['After the short refusal.']
    assert client.poll_error is None


def test_failed_fetch_keeps_held_events_and_success_clears_snapshot(running_bridge, monkeypatch):
    client = provision(running_bridge, 'owned-held-read')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    client.state()
    held = dict(type='narration', text='Unread buffered story.', _seq=1)
    client._hold_events([held])
    with monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            raise Busy(not_applied=True)
        patch.setattr(state, 'get_state', unavailable)
        assert client.state() == {} and client.poll() == []
        assert client._prefetched_events == [held]
        assert client.state_error['http_status'] == client.poll_error['http_status'] == 503
        assert client.state_error['retryable'] and client.poll_error['retryable']
    assert client.state()['instance_id'] == state.instance_id
    assert client.state_error is None
    assert client.poll() == [held] and client.poll_error is None
    assert not client._prefetched_events


@pytest.mark.parametrize('rebind', ['reset_binding', 'bind_credential'])
def test_rebinding_clears_read_error_snapshots(running_bridge, monkeypatch, rebind):
    client = unavailable_client(running_bridge, monkeypatch, 'busy')
    assert client.state() == {} and client.poll() == []
    assert client.state_error and client.poll_error
    if rebind == 'bind_credential':
        replacement = provision(running_bridge, 'owned-replacement-read')
        client.bind_credential(replacement.credential)
    else:
        client.reset_binding()
    assert client.state_error is None and client.poll_error is None
