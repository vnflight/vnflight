"""Load recovery uses original admission, not the observer's retained history."""
import pytest

from in_memory_bridge_transport import (
    CounterPeer,
    InMemoryBridgeTransport,
    fresh_observer as fresh,
    in_memory_shim_call as shim,
    load_command_payload as load_command,
)
from vnflight import client as client_mod
from vnflight.handlers import HandlerContext, handle_tool


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    transport = InMemoryBridgeTransport(tmp_path / 'bridge', load_archives=False).install(monkeypatch)
    try:
        yield transport
    finally:
        transport.close()


def _now():
    return client_mod.time.monotonic()


def ready(peer, command):
    for event in [dict(type='game_resumed', reason='load', restore_id='owned-restoration',
                       command_nonce=command['nonce']),
                  dict(type='command_result', command='load', nonce=command['nonce'],
                       success=True, slot='1-owned', restore_id='owned-restoration'),
                  dict(type='load_ready', restore_id='owned-restoration', command_nonce=command['nonce'],
                       screen_content={'screens': [], 'texts': ['Restored'], 'buttons': []},
                       game_state={}, pending_request=None)]:
        assert shim(peer.client, 'POST', 'event', event)[0] == 200


def observe(observer, command, entrypoint):
    if entrypoint == 'client':
        return observer.command('load', _nonce=command['nonce'], _deadline=_now() + .15)
    return handle_tool(HandlerContext(observer), 'load', dict(
        command_nonce=command['nonce'], _transport_deadline=_now() + .15))


@pytest.mark.parametrize('prior', [None, 'start', 'rollback'])
@pytest.mark.parametrize('entrypoint', ['client', 'handler'])
def test_stateless_observer_preserves_original_load_after_retained_history(
        bridge, monkeypatch, prior, entrypoint):
    peer = CounterPeer(bridge)
    if prior:
        event = dict(type='game_started') if prior == 'start' else dict(type='game_resumed', reason='rollback')
        assert shim(peer.client, 'POST', 'event', event)[0] == 200
    command = load_command(peer)
    accepted_after = peer.client.state()['event_counter']
    assert peer.client._post('/command', command)[0] == 200
    assert shim(peer.client, 'POST', 'event', dict(type='narration', text='After admission'))[0] == 200
    observer = fresh(peer)
    monkeypatch.setattr(observer, '_post_continuation', lambda *a, **kw: pytest.fail('Observer submitted work'))
    pending = observe(observer, command, entrypoint)
    assert pending['pending'] and pending['reason'] == 'load_confirmation_pending', pending
    if entrypoint == 'handler':
        assert pending['action_outcome'] == 'unconfirmed'
    assert observer._pending_load['start_seq'] == accepted_after
    assert observer._pending_load['start_seq'] < observer.cursor
    assert 'submission' not in observer._pending_load
    assert shim(peer.client, 'GET', 'command')[1]['command'] == command
    ready(peer, command)
    result = observe(observer, command, entrypoint)
    assert result['success'] and result['presentation_ready']
    assert not peer.state.pending_commands and observer._pending_load is None


@pytest.mark.parametrize('later', ['start', 'rollback'])
def test_true_later_boundary_supersedes_even_if_observer_already_read_it(bridge, later):
    peer = CounterPeer(bridge)
    command = load_command(peer)
    assert peer.client._post('/command', command)[0] == 200
    assert shim(peer.client, 'GET', 'command')[1]['command'] == command
    observer = fresh(peer)
    assert observe(observer, command, 'client')['pending']
    # The boundary survives cursor movement without falsely claiming
    # cancellation before dispatch.
    event = dict(type='game_started') if later == 'start' else dict(type='game_resumed', reason='rollback')
    assert shim(peer.client, 'POST', 'event', event)[0] == 200
    state = peer.client.state()
    record, = (row for row in state['restoration_invalidations']
               if row.get('command_nonce') == command['nonce'])
    assert record['dispatch_started'] is True
    observer.cursor = state['event_counter']
    result = observe(observer, command, 'client')
    assert result['reason'] == 'load_superseded'
    assert observer._pending_load is None and not peer.state.pending_commands


def test_fresh_acceptance_ack_replaces_preflight_boundary_and_replay_preserves_it(bridge, monkeypatch):
    peer = CounterPeer(bridge)
    observer = fresh(peer)
    post = observer._post
    bodies, admissions = [], []

    def after_preflight(path, body, **kwargs):
        if path == '/command':
            bodies.append(dict(body))
            assert shim(peer.client, 'POST', 'event', dict(type='game_started'))[0] == 200
            admissions.append(peer.client.state()['event_counter'])
        return post(path, body, **kwargs)

    monkeypatch.setattr(observer, '_post', after_preflight)
    result = observer.command('load', slot='1-owned', _deadline=_now() + .2)
    assert result['pending'] and result['reason'] == 'load_confirmation_pending'
    assert observer._pending_load['start_seq'] == admissions[0]
    assert len(bodies) == 1
    assert shim(peer.client, 'POST', 'event', dict(type='narration', text='Later'))[0] == 200
    code, reply = peer.client._post('/command', bodies[0])
    assert code == 200 and reply['start_seq'] == admissions[0]
    assert shim(peer.client, 'GET', 'command')[1]['command'] == bodies[0]


def test_missing_admission_evidence_does_not_invent_a_supersession_boundary(bridge):
    peer = CounterPeer(bridge)
    assert shim(peer.client, 'POST', 'event', dict(type='game_started'))[0] == 200
    # A late successful receipt alone proves neither its admission position
    # nor a coherent restored frame. It must not make old history terminal.
    assert shim(peer.client, 'POST', 'event', dict(type='command_result', command='load',
        nonce='late-load', success=True, slot='1-owned'))[0] == 200
    observer = fresh(peer)
    result = observer.command('load', _nonce='late-load', _deadline=_now() + .15)
    assert result['pending'] and result['reason'] == 'load_presentation_pending'
    assert result['applied'] and not result['presentation_ready']
    assert 'submission' not in observer._pending_load
    assert observer._pending_load.get('start_seq') is None
    assert not peer.state.pending_commands
