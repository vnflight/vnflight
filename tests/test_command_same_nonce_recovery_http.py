"""Lost first sends recover under one frozen nonce, payload and replay window."""
from vnflight.cli import _cli_state_key
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
import copy
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from test_command_eviction_http import CounterPeer, cli_environment
from test_input_retirement_http import bridge
from vnflight import cli
from vnflight.action_outcome import action_verdict
from vnflight.client import command_continuation_metadata
from vnflight.lib import ClientState


def drop_first(peer, monkeypatch, *, accepted=False, name="owned_counter", args=None):
    post = peer.client._post
    sent = []

    def lost_reply(path, body, **kwargs):
        if path == '/command':
            sent.append(copy.deepcopy(body))
            if len(sent) == 1:
                if accepted:
                    assert post(path, body, **kwargs)[0] == 200
                    assert peer.dispatch()
                return 0, {'error': 'Owned transport interruption'}
        return post(path, body, **kwargs)

    monkeypatch.setattr(peer.client, '_post', lost_reply)
    first = peer.client.command(name, _deadline=time.monotonic() + .5, **(args or {"amount": 1}))
    assert first['acceptance_unknown'] and not first['retry_safe']
    assert first['command_nonce'] == sent[0]['nonce']
    assert peer.client._uncertain_command_submissions[first['command_nonce']] == sent[0]
    return first['command_nonce'], sent


def finish(peer, invoke):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(invoke)
        deadline = time.monotonic() + 8
        while not future.done() and time.monotonic() < deadline:
            peer.dispatch()
            time.sleep(.01)
        return future.result(timeout=2)


@pytest.mark.parametrize('accepted', [False, True])
def test_lost_first_send_recovers_same_payload_once(bridge, monkeypatch, accepted):
    peer = CounterPeer(bridge)
    nonce, sent = drop_first(peer, monkeypatch, accepted=accepted)
    result = finish(peer, lambda: peer.client.command('owned_counter', _nonce=nonce,
                                                     _deadline=time.monotonic() + 2))
    assert result['nonce'] == nonce and result['owned_effect_count'] == 1
    assert peer.effects == [1] and not peer.state.pending_commands
    assert sent == [sent[0]] * (1 if accepted else 2)
    assert not peer.client._uncertain_command_submissions


@pytest.mark.parametrize('accepted', [False, True])
def test_old_command_evictions_do_not_block_a_lost_later_post(bridge, monkeypatch, accepted):
    peer = CounterPeer(bridge)
    peer.state._MAX_COMMAND_NONCES = peer.state._MAX_COMMAND_RESULT_NONCES = 4
    for index in range(8):
        peer.complete(dict(name='owned_noop', nonce='before-' + str(index)))
    nonce, sent = drop_first(peer, monkeypatch, accepted=accepted)
    for index in range(3):
        peer.complete(dict(name='owned_noop', nonce='after-' + str(index)))
    result = finish(peer, lambda: peer.client.command(
        'owned_counter', _nonce=nonce, _deadline=time.monotonic() + 2))
    assert result['success'] and peer.effects == [1]
    counter_posts = [command for command in sent if command['name'] == 'owned_counter']
    assert len(counter_posts) == (1 if accepted else 2)
    assert counter_posts == [counter_posts[0]] * len(counter_posts)
    assert not peer.client._uncertain_command_submissions


@pytest.mark.parametrize('replacement', [99, True])
def test_changed_retry_arguments_cannot_replace_a_lost_first_payload(bridge, monkeypatch, replacement):
    peer = CounterPeer(bridge)
    nonce, sent = drop_first(peer, monkeypatch)
    changed = peer.client.command('owned_counter', _nonce=nonce, amount=replacement)
    assert changed['reason'] == 'command_retry_payload_mismatch'
    assert action_verdict(changed).kind == 'unconfirmed'
    assert len(sent) == 1 and not peer.state.pending_commands
    result = finish(peer, lambda: peer.client.command('owned_counter', _nonce=nonce, amount=1,
                                                     _deadline=time.monotonic() + 2))
    assert result['success'] and peer.effects == [1] and sent[0] == sent[1]


@pytest.mark.parametrize('boundary', ['eviction', 'reset'])
def test_expired_replay_pins_never_refresh_or_reexecute(bridge, monkeypatch, boundary):
    peer = CounterPeer(bridge)
    nonce, sent = drop_first(peer, monkeypatch, accepted=True)
    peer.churn(65)
    # Remove the transcript through the real reset path, so neither bounded
    # result cache nor the retained event scan can recover the old outcome.
    if boundary == 'reset':
        assert peer.client.reset_bridge()
    else:
        peer.state._max_transcript = 1
        for text in ('later', 'latest'):
            peer.state.push_event(dict(type='narration', text=text))
    assert nonce not in peer.state._recent_command_nonces
    before = len(sent)
    result = peer.client.command('owned_counter', _nonce=nonce, amount=1,
                                 _deadline=time.monotonic() + .3)
    assert result['reason'] == 'command_replay_window_expired'
    assert action_verdict(result).kind == 'unconfirmed' and not result['retry_safe']
    assert peer.effects == [1] and not peer.state.pending_commands and len(sent) == before
    assert peer.client._uncertain_command_submissions[nonce] == sent[0]


def test_first_envelope_is_durable_before_send_and_a_fresh_cli_process_recovers_it(
        bridge, monkeypatch, tmp_path):
    peer = CounterPeer(bridge)
    directory = tmp_path / 'cli'
    environment = cli_environment(peer.client, directory)
    store = ClientState(str(directory))
    peer.client.state()
    # The in-process writer and the subprocess CLI must share the session's row.
    from credential_helpers import cli_state_key_for
    session_key = cli_state_key_for(peer.client, environment)
    monkeypatch.setattr(cli, '_cli_state_key', lambda session: session_key)
    peer.client._continuation_writer = lambda: cli._save_session(peer.client, Namespace(), store)
    original = peer.client._post
    first_bodies = []

    def lost(path, body, **kwargs):
        assert path == '/command'
        first_bodies.append(copy.deepcopy(body))
        checkpoint = ClientState(str(directory)).data[session_key]
        assert checkpoint['uncertain_command_submissions'][body['nonce']] == body
        return 0, {'error': 'Owned lost first send before arrival'}

    monkeypatch.setattr(peer.client, '_post', lost)
    first = peer.client.command('owned_counter', amount=1, _deadline=time.monotonic() + .5)
    monkeypatch.setattr(peer.client, '_post', original)
    nonce = first['command_nonce']

    def invoke():
        return subprocess.run([sys.executable, '-B', '-m', 'vnflight.cli', '--debug-json',
            'cmd', 'owned_counter', '--command-nonce', nonce], env=environment, cwd=directory,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding='utf-8', timeout=8,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

    try:
        process = finish(peer, invoke)
        assert process.returncode == 0, (process.stdout, process.stderr)
        result = json.loads(process.stdout)
        assert result['nonce'] == nonce and result['owned_effect_count'] == 1
        assert peer.effects == [1] and peer.dispatches == [nonce]
        accepted = json.loads(peer.state._recent_command_nonces[nonce]['signature'])
        assert dict(accepted, nonce=nonce) == first_bodies[0]
    finally:
        Path(environment['VNFLIGHT_SESSION_ENVELOPE']).unlink(missing_ok=True)


@pytest.mark.parametrize('name', ['input', 'input_text'])
def test_generic_text_input_is_never_written_into_command_continuation(monkeypatch, name):
    from vnflight.client import BridgeClient
    client = BridgeClient('http://127.0.0.1:1')
    snapshots = []
    client._continuation_writer = lambda: snapshots.append(command_continuation_metadata(
        client._uncertain_command_submissions))
    monkeypatch.setattr(client, '_post', lambda *a, **k: (0, {'error': 'Offline'}))
    client._post_continuation('/command', dict(name=name, nonce='private-input',
        args={'text': 'owned private value'}, instance_id='owned', reset_generation=1,
        command_replay_epoch=0))
    assert snapshots == [{}] and not client._uncertain_command_submissions


@pytest.mark.parametrize('epoch', [None, False, -1])
def test_fresh_command_reports_missing_or_invalid_replay_protocol(monkeypatch, epoch):
    from vnflight.client import BridgeClient
    from vnflight.action_outcome import mcp_tool_failed
    client = BridgeClient('http://127.0.0.1:1')
    state = dict(instance_id='owned', reset_generation=1)
    if epoch is not None:
        state['command_replay_epoch'] = epoch
    monkeypatch.setattr(client, '_get', lambda *a, **k: (200, state))
    monkeypatch.setattr(client, '_post', lambda *a, **k: pytest.fail('Unpinned command submitted'))
    result = client.command('owned_counter', amount=1)
    assert result['reason'] == 'command_replay_protocol_mismatch'
    assert 'Restart the bridge with this vnflight build' in result['error']
    assert result['submission_attempted'] is result['mutation_may_have_applied'] is False
    assert mcp_tool_failed('command', result)


@pytest.mark.parametrize('status', [0, 503])
def test_failed_first_state_read_is_retryable_without_submitting(monkeypatch, status):
    from vnflight.client import BridgeClient
    client = BridgeClient('http://127.0.0.1:1')
    monkeypatch.setattr(client, '_get', lambda *a, **k: (status, {'error': 'Owned read failure'}))
    monkeypatch.setattr(client, '_post', lambda *a, **k: pytest.fail('Command submitted without a read'))
    result = client.command('owned_counter', amount=1)
    assert result['reason'] == 'command_identity_unavailable'
    assert 'Read state and retry' in result['error']
    assert result['submission_attempted'] is result['mutation_may_have_applied'] is False


@pytest.mark.parametrize("name,args", [("owned_counter", {"amount": 1}), ("save", {"slot": "1-owned"})])
@pytest.mark.parametrize("during_retry", [False, True])
def test_retired_timeline_proves_a_lost_post_was_never_admitted(bridge, monkeypatch, name, args, during_retry):
    peer = CounterPeer(bridge)
    nonce, sent = drop_first(peer, monkeypatch, name=name, args=args)
    if during_retry:
        post = peer.client._post

        def retire_after_lookup(path, body, **kwargs):
            code, reply = post(path, body, **kwargs)
            if path == "/command-result" and reply.get("reason") == "command_not_received":
                peer.state.push_event(dict(type="left_to_title"))
            return code, reply

        monkeypatch.setattr(peer.client, "_post", retire_after_lookup)
    else:
        peer.state.push_event(dict(type="left_to_title"))
    for _ in range(2):
        result = peer.client.command(name, _nonce=nonce, _deadline=time.monotonic() + 5, **args)
        assert result["reason"] == "command_replay_window_expired"
        assert result["confirmed"] and result["accepted"] is False
        assert not result["outcome_unconfirmed"] and not result["mutation_may_have_applied"]
        assert result["retry_safe"] is False and action_verdict(result).kind == "refused"
        assert peer.client._uncertain_command_submissions[nonce] == sent[0]
    assert sent == [sent[0]] * (2 if during_retry else 1)
    assert not peer.effects and not peer.state.pending_commands
