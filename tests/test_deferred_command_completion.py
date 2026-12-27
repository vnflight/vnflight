import time
from types import SimpleNamespace

from test_shim_static import load_shim_functions
from vnflight.client import BridgeClient
from credential_helpers import provision
from scripted_game import install_virtual_host_clock
from test_session_runtime import running_bridge


def test_quit_label_ack_allows_continuing_without_claiming_exit():
    client = BridgeClient('http://127.0.0.1:1')
    ack = dict(type='command_result', command='quit', nonce='quit',
               success=True, execution_pending=True, reason='quit_requested')
    client.poll = lambda **kw: [ack]
    result = client._wait_command_result('quit', timeout=1, match=lambda e:e.get('nonce')=='quit')
    assert result['execution_pending'] is True and result['accepted'] is True
    assert result['success'] is False and result['confirmed'] is False
    from vnflight.action_outcome import action_verdict
    assert action_verdict(result).accepted
    assert not action_verdict(dict(result, execution_pending=False, accepted=False,
                                   reason='quit_declined')).accepted
    final = dict(ack, execution_pending=False, reason='process_exiting')
    client.poll = lambda **kw: [ack, final]
    assert client._wait_command_result('quit', timeout=1, match=lambda e:e.get('nonce')=='quit') == final


def test_deferred_final_survives_ack_retry_in_real_outbox():
    import ast
    import os
    import threading
    import uuid
    from test_shim_static import parse_shim_python, exec_shim_nodes
    from vnflight.bridge import GameState
    tree = parse_shim_python()
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'VNFBridgeClient')
    ns = exec_shim_nodes([node], dict(os=os, threading=threading, time=time, uuid=uuid,
        _vnf_event_hooks=[], _vnf_pending_command_box=[None],
        _vnf_command_causal_boundaries={'inventory_scan':True},
        _vnf_command_result_cache={}, _vnf_command_result_order=[]))
    ns = load_shim_functions('_vnf_defer_command', '_vnf_remember_command_result', namespace=ns)
    client = ns['VNFBridgeClient'](SimpleNamespace(enabled=True, debug=False))
    client.slot_id = 1
    ns['_vnf_client'] = client
    state = GameState()
    allow = threading.Event()
    finished = threading.Event()
    def post(path, event, timeout=2.0):
        if not allow.is_set():
            return None
        state.push_event(dict(event))
        if event.get('execution_pending') is False:
            finished.set()
        return {'ok':True}
    client._post = post
    client._delivery_retry_delay = .05
    client._delivery_attempt_limit = 1000
    try:
        handle = ns['_vnf_defer_command']('inventory_scan', {'nonce':'scan'})
        handle.finish(success=True, items=['Sword'])
        allow.set()
        assert finished.wait(4)
        results = [e for e in state.transcript if e.get('nonce') == 'scan']
        assert [e['execution_pending'] for e in results] == [True, False]
        assert results[-1]['items'] == ['Sword']
        assert results[-1]['causal_boundary'] is True
    finally:
        allow.set()
        client._closed = True
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()
        workers = (client._outbox_worker_thread, client._screenshot_worker_thread)
        for worker in workers:
            worker.join(2)
        state._close_log()
        assert all(not worker.is_alive() for worker in workers)



def test_deferred_ack_extends_observation_past_five_seconds(running_bridge, monkeypatch):
    clock = install_virtual_host_clock(monkeypatch, server=running_bridge)
    client = provision(running_bridge, 'slow-deferred-scan')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    ack = dict(type='command_result', command='inventory_scan', nonce='slow',
               success=True, execution_pending=True, expected_duration=10)
    state.push_event(ack)
    final = dict(ack, execution_pending=False, items=['Sword description'])
    clock.after(6.0, lambda: state.push_event(final))
    result = client._wait_command_result('inventory_scan', timeout=5,
        match=lambda e:e.get('nonce')=='slow', caller_timeout=12)
    assert result['items'] == ['Sword description']


def test_bridge_replaces_ack_with_final_result_and_never_regresses(running_bridge):
    client = provision(running_bridge, 'deferred-scan')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    pending = dict(type='command_result', command='inventory_scan', nonce='scan', success=True, execution_pending=True)
    final = dict(pending, execution_pending=False, items=[{'texts':['A sharp sword.']}])
    state.push_event(pending)
    state.push_event(final)
    state.push_event(pending)
    state.push_event(final)
    result = client._wait_command_result('inventory_scan', timeout=1, match=lambda e:e.get('nonce')=='scan')
    assert result['items'] == final['items']
    assert state._delivered_command_result_nonces['scan']['execution_pending'] is False
    assert len([e for e in state.transcript if e.get('nonce')=='scan']) == 2


def test_deferred_command_keeps_nonce_until_final_result_and_finishes_once():
    events = []
    ns = load_shim_functions('_vnf_defer_command', '_vnf_remember_command_result', namespace={
        '_vnf_client': SimpleNamespace(push_event_sync=lambda event: events.append(dict(event))),
        '_vnf_command_result_cache': {}, '_vnf_command_result_order': [],
        '_vnf_command_causal_boundaries': {'inventory_scan': True},
    })
    completion = ns['_vnf_defer_command']('inventory_scan', {'nonce':'scan'})
    assert events[-1]['execution_pending'] is True
    completion.finish(success=True, items=[{'texts':['A sharp sword.']}])
    completion.finish(success=False, error='late duplicate')
    assert len(events) == 2
    assert {event['nonce'] for event in events} == {'scan'}
    assert ns['_vnf_command_result_cache']['scan'] == events[-1]
    client = BridgeClient('http://127.0.0.1:1')
    batches = iter([[dict(events[0], _seq=1)], [dict(events[1], _seq=2)]])
    client.poll = lambda **kw: next(batches, [])
    result = client._wait_command_result('inventory_scan', timeout=1,
                                        match=lambda e: e.get('nonce')=='scan')
    assert result['items'][0]['texts'] == ['A sharp sword.']
    assert result['execution_pending'] is False



def test_deferred_wait_hint_cannot_extend_explicit_caller_deadline(running_bridge, monkeypatch):
    clock = install_virtual_host_clock(monkeypatch, server=running_bridge)
    client = provision(running_bridge, 'bounded-deferred-scan')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state.push_event(dict(type='command_result', command='inventory_scan', nonce='bounded',
                         success=True, execution_pending=True, expected_duration=300))
    started = clock.monotonic()
    result = client._wait_command_result('inventory_scan', timeout=.1,
        match=lambda event: event.get('nonce') == 'bounded', caller_timeout=.3)
    assert result is None
    assert clock.monotonic() - started < 2


def test_deferred_hint_keeps_every_read_inside_caller_deadline(monkeypatch):
    import vnflight.client as client_module
    client = BridgeClient('http://127.0.0.1:1')
    now = [100.0]
    caller_end = now[0] + .3
    reads = []
    ack = dict(type='command_result', command='inventory_scan', nonce='bounded',
               success=True, execution_pending=True, expected_duration=300)
    def sleep(seconds):
        now[0] += seconds
    def poll(*, timeout, **kwargs):
        reads.append(timeout)
        assert timeout <= caller_end - now[0] + 1e-9
        now[0] += min(timeout, .01)
        return [ack] if len(reads) == 1 else []
    monkeypatch.setattr(client_module, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=sleep))
    monkeypatch.setattr(client, 'poll', poll)
    def get(path, *, timeout):
        assert timeout <= caller_end - now[0] + 1e-9
        now[0] += timeout
        return 200, {}
    monkeypatch.setattr(client, '_get', get)
    result = client._wait_command_result('inventory_scan', timeout=.1,
        match=lambda event: event.get('nonce') == 'bounded', caller_timeout=.3)
    assert result is None and len(reads) >= 2
    assert now[0] < caller_end + .11


def test_nonce_resume_uses_retained_ack_hint_without_reexecuting(running_bridge, monkeypatch):
    clock = install_virtual_host_clock(monkeypatch, server=running_bridge)
    client = provision(running_bridge, 'resume-deferred-scan')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    assert state.submit_command(dict(name='inventory_scan', nonce='resume'))[0]
    assert state.consume_command()['nonce'] == 'resume'
    ack = dict(type='command_result', command='inventory_scan', nonce='resume',
               success=True, execution_pending=True, expected_duration=10)
    state.push_event(ack)
    final = dict(ack, execution_pending=False, items=['Sword description'])
    clock.after(6.0, lambda: state.push_event(final))
    result = client.command('inventory_scan', _nonce='resume', _deadline=clock.monotonic()+12)
    assert result['items'] == ['Sword description']
    assert not state.consume_command()


def test_nonce_resume_hint_keeps_caller_deadline(running_bridge, monkeypatch):
    clock = install_virtual_host_clock(monkeypatch, server=running_bridge)
    client = provision(running_bridge, 'bounded-resume-scan')
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    assert state.submit_command(dict(name='inventory_scan', nonce='bounded-resume'))[0]
    assert state.consume_command()['nonce'] == 'bounded-resume'
    state.push_event(dict(type='command_result', command='inventory_scan', nonce='bounded-resume',
                         success=True, execution_pending=True, expected_duration=300))
    started = clock.monotonic()
    result = client.command('inventory_scan', _nonce='bounded-resume', _deadline=started+.4)
    assert result['confirmed'] is False
    assert result['command_nonce'] == 'bounded-resume'
    assert clock.monotonic()-started < 2
    # The bridge may re-serve the same nonce; the shim replays its cached ack.
    # Resuming must never mint a second operation.
    queued = state.consume_command()
    assert queued is None or queued['nonce'] == 'bounded-resume'
    assert not state.consume_command()
