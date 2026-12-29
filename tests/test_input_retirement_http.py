"""Accepted input receipt recovery through retirement, HTTP, and the real CLI.

The shim peer supplies protocol events; this does not model native execution.
All bridge admission, retirement, authorization, client and public paths are real.
"""
from vnflight.cli import _cli_state_key
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from credential_helpers import agent_environment, provision, shim_request
from vnflight import handlers
from vnflight.bridge import BridgeHandler, SlotManager, ThreadedHTTPServer
from vnflight.client import BridgeClient
from vnflight.lib import ClientState


@pytest.fixture
def bridge(tmp_path):
    manager = SlotManager(storage_dir=str(tmp_path / 'bridge'), load_archives=False)
    server = ThreadedHTTPServer(('127.0.0.1', 0), BridgeHandler,
                                manager=manager, keep_alive=True)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
    thread.start()
    try:
        yield server
    finally:
        states = list(manager.slots.values()) + list(manager.transaction_archives.values())
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        for state in states:
            worker = state._durability._thread
            if worker is not None:
                worker.join(timeout=3)
                assert not worker.is_alive()
        assert not thread.is_alive()
        assert not server._journal_retry_thread.is_alive()
        assert not server._access_log_thread.is_alive()


def shim(peer, method, route, body=None):
    if method == 'POST':
        peer.fixture_source_sequence += 1
        body = dict(body, _shim_instance=peer.fixture_shim_instance,
                    _source_lane='story', _source_seq=peer.fixture_source_sequence)
    return shim_request(peer, method, peer.bridge_url + peer.slot_prefix + '/' + route, body)


def input_peer(bridge, monkeypatch, *, masked=False):
    peer = provision(bridge, 'owned-retired-input')
    game = bridge.slots.get(peer.credential.binding.slot_id)
    posts = []
    submit = game.submit_action

    def counted(body):
        posts.append(copy.deepcopy(body))
        return submit(body)

    monkeypatch.setattr(game, 'submit_action', counted)
    assert shim(peer, 'POST', 'request', dict(type='input_request', id='name',
        prompt='Name?', masked=masked))[0] == 200
    assert handlers.handle_tool(handlers.HandlerContext(peer, output_format='json'), 'state', {})['pending']['id'] == 'name'
    return peer, game, posts


def resolve(peer, *, success=True):
    first = shim(peer, 'GET', 'action?request_id=name')
    assert first == shim(peer, 'GET', 'action?request_id=name')
    action = first[1]['action']
    assert action is not None
    assert shim(peer, 'POST', 'event', dict(type='input_resolved', request_id='name',
        input_nonce=action['input_nonce'], success=success, value='validated-result',
        resolved_by='external'))[0] == 200
    assert shim(peer, 'GET', 'action?request_id=name')[1]['action'] is None
    return action


def retire(peer):
    assert shim(peer, 'POST', 'event', dict(type='process_exiting', reason='quit'))[0] == 200
    stop = time.monotonic() + 3
    while time.monotonic() < stop:
        code, final = peer._get('/state')
        if code == 200 and final.get('reservation_ended') is True:
            return final
        time.sleep(.01)
    pytest.fail('Owned reservation did not retire')


def public_input(peer, text='typed-value'):
    return handlers.handle_tool(handlers.HandlerContext(peer), 'input_text',
        dict(text=text, request_id='name', wait=False, timeout=1))


@pytest.mark.parametrize('masked', [False, True])
def test_retired_receipt_confirms_original_attempt_once_without_resend(
        bridge, monkeypatch, masked):
    peer, game, posts = input_peer(bridge, monkeypatch, masked=masked)
    accepted = public_input(peer)
    assert accepted['accepted'] and accepted['input_pending'] and not accepted['confirmed']
    saved = copy.deepcopy(peer._pending_input)
    delivered = resolve(peer)
    final = retire(peer)
    assert sum(row.get('type') == 'input_resolved' for row in final['transcript']) == 1

    code, receipt = peer._get('/input-result', params=dict(request_id='name',
                               attempt_id=saved['body']['attempt_id']))
    assert code == 200 and receipt['reservation_ended'] is True
    assert receipt['status'] == 'resolved' and receipt['success'] is True
    assert receipt['input_nonce'] == delivered['input_nonce']
    for key in ('request_id', 'instance_id', 'reset_generation'):
        assert receipt[key] == saved['body'][key]
    assert 'attempt_id' not in receipt
    if masked:
        assert receipt['attempt_matches'] is True
        assert 'typed-value' not in json.dumps(game._input_results)
        assert 'validated-result' not in json.dumps(game._input_results)
        assert not {'submitted_text', 'value', 'text', 'current', 'default'} & receipt.keys()
        other = BridgeClient(peer.bridge_url, credential=peer.credential)
        other._pending_input = copy.deepcopy(saved)
        other._pending_input['body']['attempt_id'] = '0' * 32
        refused = public_input(other)
        assert refused['reason'] == 'input_attempt_mismatch' and not refused['confirmed']
    else:
        assert receipt['submitted_text'] == 'typed-value' and receipt['value'] == 'validated-result'

    answer = public_input(peer)
    assert answer['success'] is True and answer['confirmed'] is True
    assert answer['_input_outcome_replayed'] is False and peer._pending_input is None
    again = public_input(peer)
    assert again['_input_outcome_replayed'] is True
    if masked:
        assert again['previous_input_confirmed'] is True and not again['confirmed']
        assert again['execution_applied'] is False
    else:
        assert again['success'] is True
    assert peer._delivered_input_results == [delivered['input_nonce']]
    assert len(posts) == 1 and game.pending_action is None

    # Ended reads remain agent-only and bound to exactly this reservation.
    assert shim(peer, 'GET', 'input-result?request_id=name')[0] == 403
    other_peer = provision(bridge, 'owned-other-slot')
    assert other_peer._request('GET', peer.bridge_url + peer.slot_prefix +
                              '/input-result?request_id=name')[0] == 403
    assert peer._post('/act', posts[0])[0] == 410
    assert len(posts) == 1


@pytest.mark.parametrize('changed', ['instance_id', 'reset_generation'])
def test_retired_receipt_cannot_confirm_another_timeline(bridge, monkeypatch, changed):
    peer, game, posts = input_peer(bridge, monkeypatch)
    public_input(peer)
    resolve(peer)
    retire(peer)
    peer._pending_input['body'][changed] = 'other' if changed == 'instance_id' else 999
    answer = public_input(peer)
    assert answer['reason'] == 'input_superseded' and not answer['confirmed']
    assert peer._pending_input is None and len(posts) == 1 and game.pending_action is None


@pytest.mark.parametrize('finished', [False, True])
def test_unconfirmed_or_cancelled_input_cannot_become_success_on_retirement(
        bridge, monkeypatch, finished):
    peer, game, posts = input_peer(bridge, monkeypatch)
    public_input(peer)
    if finished:
        resolve(peer, success=False)
    retire(peer)
    answer = public_input(peer)
    assert answer['reason'] == ('input_cancelled' if finished else 'input_superseded')
    assert not answer['success'] and not answer['confirmed']
    assert peer._pending_input is None and len(posts) == 1 and game.pending_action is None


@pytest.mark.parametrize('missing', ['receipt', 'archive'])
def test_missing_retired_evidence_is_terminal_uncertainty_not_pending(
        bridge, monkeypatch, missing):
    peer, game, posts = input_peer(bridge, monkeypatch)
    public_input(peer)
    resolve(peer)
    retire(peer)
    if missing == 'receipt':
        # Bounded receipt eviction may leave only story, without attempt proof.
        with game._lock:
            for index in range(256):
                game._remember_input_locked('later-' + str(index),
                    dict(request_id='later-' + str(index), status='resolved'))
        assert 'name' not in game._input_results
        assert peer._get('/input-result', params={'request_id': 'name'})[1]['status'] == 'unknown'
    else:
        bridge.slots._MAX_TRANSACTION_ARCHIVES = 0
        bridge.slots._prune_transaction_archives()
        code, unavailable = peer._get('/input-result', params={'request_id': 'name'})
        assert code == 410 and unavailable['error'] == 'result_unavailable'
    answer = public_input(peer)
    expected = 'input_outcome_unknown' if missing == 'receipt' else 'input_confirmation_unavailable'
    assert answer['reason'] == expected and answer['outcome_unconfirmed'] is True
    assert not answer['success'] and not answer['confirmed']
    assert answer['input_pending'] is False and answer['retry_safe'] is False
    assert peer._pending_input is None
    assert not public_input(peer).get('input_pending')
    assert peer._pending_input is None and len(posts) == 1 and game.pending_action is None


@pytest.mark.parametrize('retained', [False, True])
def test_real_cli_resumes_masked_input_after_exit_then_retires_continuation(
        bridge, monkeypatch, tmp_path, retained):
    peer, game, posts = input_peer(bridge, monkeypatch, masked=True)
    directory = tmp_path / 'agent'
    environment = agent_environment(peer, directory, os.environ)
    environment['PYTHONPATH'] = os.pathsep.join((str(Path(__file__).resolve().parents[1] / 'src'),
                                               os.environ.get('PYTHONPATH', '')))
    environment['PYTHONDONTWRITEBYTECODE'] = '1'

    def cli(*args):
        process = subprocess.run([sys.executable, '-B', '-m', 'vnflight.cli',
            '--debug-json', *args], env=environment, cwd=tmp_path,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding='utf-8',
            timeout=10, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return process.returncode, json.loads(process.stdout)

    code, shown = cli('state')
    assert code == 0 and shown['pending']['id'] == 'name'
    code, pending = cli('input', 'owned-private-value', '--timeout', '1')
    assert code == 0 and pending['accepted'] is True and pending['confirmed'] is False
    from credential_helpers import cli_state_key_for
    state_key = cli_state_key_for(peer, environment)  # the subprocess CLI's own row
    saved = ClientState(str(directory)).data[state_key]
    assert saved['pending_input']['body']['attempt_id'] == posts[0]['attempt_id']
    assert 'owned-private-value' not in json.dumps(saved)
    delivered = resolve(peer)
    retire(peer)
    if not retained:
        bridge.slots._MAX_TRANSACTION_ARCHIVES = 0
        bridge.slots._prune_transaction_archives()

    code, answer = cli('input', 'different retry text', '--timeout', '1')
    saved = ClientState(str(directory)).data[state_key]
    assert saved['pending_input'] is None
    assert 'owned-private-value' not in json.dumps(answer)
    if retained:
        assert code == 1 and answer['success'] is False and answer['confirmed'] is False
        assert answer['previous_input_confirmed'] is True and answer['execution_applied'] is False
        assert saved['delivered_input_results'] == [delivered['input_nonce']]
    else:
        assert code == 3 and answer['reason'] == 'input_confirmation_unavailable'
        assert answer['input_pending'] is False and answer['retry_safe'] is False
        assert answer['outcome_unconfirmed'] is True and answer['success'] is False
    code, again = cli('input', 'another retry text', '--timeout', '1')
    assert not again.get('input_pending')
    if retained:
        # The saved continuation was already resolved. A new CLI invocation
        # without an active prompt must not borrow that historical success.
        assert code == 1 and again['reason'] == 'input_not_requested'
        assert not again['confirmed'] and not again['success']
        assert ClientState(str(directory)).data[state_key]['delivered_input_results'] == [delivered['input_nonce']]
    else:
        assert code == 1 and not again.get('success')
    assert ClientState(str(directory)).data[state_key]['pending_input'] is None
    assert len(posts) == 1 and game.pending_action is None


@pytest.mark.parametrize("selector", ["", "   "])
def test_blank_retry_request_id_is_refused_before_any_text_is_queued(bridge, selector):
    reader = provision(bridge, "blank-retry-id")
    ctx = handlers.HandlerContext(reader)
    assert shim(reader, "POST", "request", {
        "type": "input_request", "id": "old-field", "prompt": "What is your name?"})[0] == 200
    assert shim(reader, "POST", "event", {
        "type": "input_resolved", "request_id": "old-field", "success": True,
        "resolved_by": "user", "value": "Earlier answer"})[0] == 200
    assert shim(reader, "POST", "request", {
        "type": "input_request", "id": "new-field", "prompt": "What is your destination?"})[0] == 200

    result = handlers.handle_tool(ctx, "input_text",
                                  {"text": "Ada", "wait": False, "timeout": 2, "request_id": selector})

    assert result["reason"] == "invalid_arguments" and result["execution_applied"] is False
    assert "Omit request_id" in result["error"]
    code, reply = shim(reader, "GET", "action?request_id=new-field")
    assert code == 200 and reply.get("action") is None
    # Omitting it answers the current prompt, once its story is read.
    handlers.handle_tool(ctx, "wait", {"timeout": .2, "_min_wait": 0})
    handlers.handle_tool(ctx, "input_text", {"text": "Ada", "wait": False, "timeout": 2})
    action = shim(reader, "GET", "action?request_id=new-field")[1].get("action")
    assert action and action["request_id"] == "new-field" and action["text"] == "Ada"


@pytest.mark.parametrize('masked,late_mask', [(False, False), (False, True), (True, False)])
def test_input_link_receipt_survives_http_and_redacts_under_original_mask(bridge, monkeypatch, masked, late_mask):
    peer, game, posts = input_peer(bridge, monkeypatch, masked=masked)
    public_input(peer)
    action = shim(peer, 'GET', 'action?request_id=name')[1]['action']
    url = 'https://example.invalid/' + action['text']
    event = dict(type='input_resolved', request_id='name', input_nonce=action['input_nonce'],
                 success=False, outcome_unconfirmed=True, reason='Enter interrupted.',
                 external_link_returned=True, opened=False, urls=[url], masked=late_mask)
    assert shim(peer, 'POST', 'event', event)[0] == 200
    answer = public_input(peer)
    assert len(posts) == 1 and not answer['success']
    assert answer['external_link_returned'] and answer['opened'] is False
    assert answer['outcome_unconfirmed'] is True
    assert game.get_input_result('name')['masked'] is masked
    assert answer['urls'] == (['[masked]'] if masked or late_mask else [url])
    rendered = handlers.render_tool_result_text(answer)
    assert answer['urls'][0] in rendered
    if masked:
        assert action['text'] not in repr((rendered, answer, game.get_input_result('name'), game.transcript))


def test_masked_link_before_enter_stays_private_on_resume(bridge, monkeypatch):
    from vnflight.client import input_continuation_metadata
    peer, _, posts = input_peer(bridge, monkeypatch, masked=True)
    public_input(peer)
    action = shim(peer, 'GET', 'action?request_id=name')[1]['action']
    event = dict(type='input_resolved', request_id='name', input_nonce=action['input_nonce'],
                 success=False, outcome_unconfirmed=True, reason='Enter was not pressed.',
                 external_link_returned=True, opened=False, urls=['[masked]'])
    assert shim(peer, 'POST', 'event', event)[0] == 200
    new = BridgeClient(peer.bridge_url, credential=peer.credential)
    new._pending_input = input_continuation_metadata(peer._pending_input)
    result = public_input(new, 'retry')
    assert len(posts) == 1
    assert 'Enter was pressed' not in str(result) and 'do not resend' in result['message']
    assert result['urls'] == ['[masked]'] and result['opened'] is False
    assert result['previous_input_outcome_unconfirmed']
