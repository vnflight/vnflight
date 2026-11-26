"""Read-only recovery, pinned load delivery and authoritative retry guidance."""
from concurrent.futures import ThreadPoolExecutor
import copy
import threading
import time
from types import SimpleNamespace

import pytest

from credential_helpers import provision, shim_request
from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge, retire, shim
from vnflight.admission_outcome import SlotLifecycle
from vnflight.bridge import BridgeHandler
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_tool


def fresh(peer):
    return BridgeClient(peer.client.bridge_url, credential=peer.client.credential)


def load_command(peer, nonce='original-load', slot='1-owned'):
    state = peer.client.state()
    return dict(name='load', nonce=nonce, args={'slot': slot},
                instance_id=state['instance_id'], reset_generation=state['reset_generation'])


def failed_load(peer, command):
    assert peer.client._post('/command', command)[0] == 200
    assert shim(peer.client, 'GET', 'command')[1]['command'] == command
    assert shim(peer.client, 'POST', 'event', dict(type='command_result', command='load',
        nonce=command['nonce'], success=False, slot=command['args']['slot'],
        error='Owned missing-save outcome'))[0] == 200


def test_stateless_load_resume_after_reset_and_production_eviction_never_rebinds(bridge):
    peer = CounterPeer(bridge)
    command = load_command(peer)
    failed_load(peer, command)
    assert peer.client.reset_bridge()
    peer.churn(65)
    assert command['nonce'] not in peer.state._recent_command_nonces
    assert command['nonce'] not in peer.state._delivered_command_result_nonces
    observer = fresh(peer)
    result = handle_tool(HandlerContext(client=observer), 'load', dict(
        command_nonce=command['nonce'], slot='1-owned', _transport_deadline=time.monotonic() + .3))
    assert shim(peer.client, 'GET', 'command')[1]['command'] is None
    assert result['action_outcome'] == 'unconfirmed' and result['pending'] is False
    assert result['mutation_may_have_applied'] and not result['retry_safe']
    assert observer._pending_load is None


@pytest.mark.parametrize('args', [{}, {'slot': '1-owned'}])
def test_unknown_load_resume_never_submits_latest_or_named_save(bridge, args):
    peer = CounterPeer(bridge)
    result = handle_tool(HandlerContext(client=fresh(peer)), 'load', dict(
        args, command_nonce='unknown-load', _transport_deadline=time.monotonic() + .2))
    assert result['action_outcome'] == 'unconfirmed' and result['pending'] is False
    assert not peer.state.pending_commands
    assert 'unknown-load' not in peer.state._recent_command_nonces


@pytest.mark.parametrize('changed', [False, True])
def test_retained_failed_load_observation_validates_args_without_submission(bridge, changed):
    peer = CounterPeer(bridge)
    command = load_command(peer)
    failed_load(peer, command)
    observer = fresh(peer)
    result = handle_tool(HandlerContext(client=observer), 'load', dict(
        slot='1-other' if changed else '1-owned', command_nonce=command['nonce']))
    assert not result['success'] and not peer.state.pending_commands
    if changed:
        assert result['reason'] in {'command_retry_payload_mismatch', 'load_retry_payload_mismatch'}
    else:
        assert result['error'] == 'Owned missing-save outcome'
    assert observer._pending_load is None


def test_stateless_pending_load_observes_original_delivery_and_ready(bridge, monkeypatch):
    peer = CounterPeer(bridge)
    command = load_command(peer)
    assert peer.client._post('/command', command)[0] == 200
    assert shim(peer.client, 'GET', 'command')[1]['command'] == command
    before = copy.deepcopy(peer.state._recent_command_nonces[command['nonce']])
    observer = fresh(peer)
    post = observer._post
    posts = []

    def lookup(path, body, **kwargs):
        posts.append(path)
        assert path == '/command-result', 'A stateless load observer submitted a command'
        return post(path, body, **kwargs)

    monkeypatch.setattr(observer, '_post', lookup)
    pending = observer.command('load', _nonce=command['nonce'], _deadline=time.monotonic() + .15)
    assert pending['pending'] and not pending['confirmed']
    assert peer.state._recent_command_nonces[command['nonce']] == before
    assert 'submission' not in observer._pending_load
    assert observer._pending_load['args'] == command['args']
    assert posts == ['/command-result']
    for event in [dict(type='game_resumed', reason='load', restore_id='owned-restore',
                      command_nonce=command['nonce']),
                  dict(type='command_result', command='load', nonce=command['nonce'],
                       success=True, slot='1-owned', restore_id='owned-restore'),
                  dict(type='load_ready', restore_id='owned-restore', command_nonce=command['nonce'],
                       screen_content={'screens': [], 'texts': ['Owned restored'], 'main_menu': False,
                                       'buttons': []}, game_state={}, pending_request=None)]:
        assert shim(peer.client, 'POST', 'event', event)[0] == 200
    result = observer.command('load', _nonce=command['nonce'], slot=command['args']['slot'],
                              _deadline=time.monotonic() + .5)
    assert result['success'] and result['presentation_ready'] and result['slot'] == '1-owned'
    assert posts == ['/command-result'] and not peer.state.pending_commands


def test_retained_unknown_load_redelivers_only_original_envelope(bridge, monkeypatch):
    peer = CounterPeer(bridge)
    observer = fresh(peer)
    post = observer._post
    submissions = []

    def dropped_once(path, body, **kwargs):
        assert path == '/command'
        submissions.append(copy.deepcopy(body))
        if len(submissions) == 1:
            return 0, {'error': 'Owned lost transport before delivery'}
        return post(path, body, **kwargs)

    monkeypatch.setattr(observer, '_post', dropped_once)
    first = observer.command('load', slot='1-owned', _deadline=time.monotonic() + .3)
    assert first['acceptance_unknown'] and not first['retry_safe']
    nonce = first['command_nonce']
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(observer.command, 'load', _nonce=nonce, _deadline=time.monotonic() + 2)
        end = time.monotonic() + 1
        while time.monotonic() < end:
            delivered = shim(peer.client, 'GET', 'command')[1]['command']
            if delivered:
                break
            time.sleep(.01)
        assert delivered == submissions[0]
        assert shim(peer.client, 'POST', 'event', dict(type='command_result', command='load',
            nonce=nonce, success=False, error='Owned missing-save outcome'))[0] == 200
        result = future.result(timeout=3)
    assert not result['success'] and result['error'] == 'Owned missing-save outcome'
    assert len(submissions) == 2 and submissions[0] == submissions[1]
    assert not peer.state.pending_commands


def test_authoritative_busy_refusal_guides_same_nonce_recovery(bridge, monkeypatch):
    peer = CounterPeer(bridge)
    client = peer.client
    gate = bridge.slots.authority.operation_lock(client.credential.binding.slot_id)
    locked, release = threading.Event(), threading.Event()
    original = client._request
    ordinary_lock_timeout = BridgeHandler.OPERATION_LOCK_TIMEOUT
    monkeypatch.setattr(BridgeHandler, 'OPERATION_LOCK_TIMEOUT', .01)

    def holder():
        with gate:
            locked.set()
            assert release.wait(4)

    thread = threading.Thread(target=holder)
    started = False

    def request(method, url, **kwargs):
        nonlocal started
        if method == 'POST' and url.endswith('/command') and not started:
            started = True
            thread.start()
            assert locked.wait(1)
        return original(method, url, **kwargs)

    monkeypatch.setattr(client, '_request', request)
    ctx = HandlerContext(client=client)
    try:
        initial = handle_tool(ctx, 'command', dict(name='owned_counter', args={'amount': 1},
            _transport_deadline=time.monotonic() + .3))
    finally:
        release.set()
        if started:
            thread.join(2)
            assert not thread.is_alive()
        # The 10ms lock budget injects the first admission refusal only. The
        # recovery phase uses the normal policy, including receipt delivery.
        monkeypatch.setattr(BridgeHandler, 'OPERATION_LOCK_TIMEOUT', ordinary_lock_timeout)
    assert initial['reason'] == 'reservation_busy' and initial['retry_safe']
    assert initial['resume_with'] == {'command_nonce': initial['command_nonce'], 'same_call': True}
    assert initial['accepted'] is False and not initial['mutation_may_have_applied']
    assert not peer.state.pending_commands and not peer.effects

    # Following the advertised instruction admits the original payload once.
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(handle_tool, ctx, 'command', dict(name='owned_counter', args={'amount': 1},
                             command_nonce=initial['command_nonce'],
                             _transport_deadline=time.monotonic() + 2))
        end = time.monotonic() + 2
        while not future.done() and time.monotonic() < end:
            peer.dispatch()
            time.sleep(.01)
        completed = future.result(timeout=1)
    assert completed['success'] and peer.effects == [1]
    assert completed['nonce'] == initial['command_nonce']
    unresolved = handle_tool(ctx, 'command', dict(name='owned_counter', command_nonce='unknown'))
    assert unresolved['action_outcome'] == 'unconfirmed' and not unresolved['retry_safe']
    assert unresolved['mutation_may_have_applied'] and not peer.state.pending_commands


def test_large_payload_same_changed_and_nonce_only_recovery_are_bounded_reads(bridge, monkeypatch):
    peer = CounterPeer(bridge)
    amount = 'owned-' + 'x' * 66000
    command = dict(name='owned_counter', nonce='owned-large', args={'amount': amount})
    peer.complete(command)
    trace = []
    original = peer.client._request

    def request(method, url, **kwargs):
        code, result = original(method, url, **kwargs)
        trace.append((method, url.rsplit('/', 1)[-1].split('?')[0], len(url), code))
        return code, result

    monkeypatch.setattr(peer.client, '_request', request)
    ctx = HandlerContext(client=peer.client)
    recovered = handle_tool(ctx, 'command', dict(name='owned_counter', args={'amount': amount},
                                                command_nonce='owned-large'))
    assert recovered['success'] and recovered['owned_effect_count'] == 1, trace
    changed = handle_tool(ctx, 'command', dict(name='owned_counter', args={'amount': amount + 'changed'},
                                              command_nonce='owned-large'))
    assert not changed.get('success', changed.get('ok'))
    assert 'different command or argument' in changed['error']
    nonce_only = handle_tool(ctx, 'command', dict(name='owned_counter', command_nonce='owned-large'))
    assert nonce_only['success'] and nonce_only['owned_effect_count'] == 1
    assert len(peer.effects) == 1 and not peer.state.pending_commands
    observations = [row for row in trace if row[1] == 'command-result']
    assert [row[0] for row in observations] == ['POST'] * 3
    assert [row[3] for row in observations] == [200, 409, 200]
    assert all(row[2] < 200 for row in trace)


def test_malformed_body_observation_cannot_create_or_consume_work(bridge):
    peer = CounterPeer(bridge)
    assert peer.client._post('/command', peer.original)[0] == 200
    before = copy.deepcopy((peer.state.pending_commands, peer.state._recent_command_nonces))
    for body, status in [([], 400), ('invalid', 400), ({}, 409),
                         (dict(peer.original, args=[]), 400),
                         (dict(peer.original, unexpected_field=0), 409),
                         (dict(name='act', nonce='unknown'), 409)]:
        code, response = peer.client._post('/command-result', body)
        assert code == status and 'command_result' not in response
        assert (peer.state.pending_commands, peer.state._recent_command_nonces) == before
    assert peer.dispatch() and peer.effects == [1]
    assert not peer.dispatch()


@pytest.mark.parametrize('boundary', ['fence', 'closing', 'ended'])
def test_body_observation_remains_read_only_and_scoped_at_lifecycle_boundaries(bridge, boundary):
    peer = CounterPeer(bridge)
    peer.complete(peer.original)
    assert peer.client._post('/command', dict(name='owned_noop', nonce='unconsumed'))[0] == 200
    if boundary == 'ended':
        retire(peer.client)
    else:
        with peer.state._lock:
            if boundary == 'fence':
                peer.state._generation_fence = SimpleNamespace(kind='reset', source=None, record={})
            else:
                peer.state._slot_phase = SlotLifecycle.SEALING
    before = copy.deepcopy((peer.state.pending_commands, peer.state._recent_command_nonces,
                            peer.state._delivered_command_result_nonces))
    try:
        assert peer.state.request_kind('/command-result', peer.original) == 'read'
        assert BridgeHandler.ROUTES['POST', 'command-result'] == dict(
            gate='none', delivery=False, incarnation=False)
        code, result = peer.client._post('/command-result', peer.original)
        assert code == 200 and result['command_result']['owned_effect_count'] == 1
        unknown = dict(name='owned_counter', nonce='never-accepted', args={'amount': 3})
        code, result = peer.client._post('/command-result', unknown)
        assert code == 409 and result['outcome_unconfirmed']
        assert shim_request(peer.client, 'POST', peer.client._url('/command-result'), peer.original)[0] == 403
        foreign = provision(bridge, 'foreign-observer')
        assert foreign._request('POST', peer.client._url('/command-result'), data=peer.original)[0] == 403
        assert peer.client._get('/command-result')[0] == 400
        after = (peer.state.pending_commands, peer.state._recent_command_nonces,
                 peer.state._delivered_command_result_nonces)
        assert after == before
        assert peer.effects == [1]
    finally:
        with peer.state._lock:
            peer.state._generation_fence = None
            if boundary == 'closing':
                peer.state._slot_phase = SlotLifecycle.OPEN
