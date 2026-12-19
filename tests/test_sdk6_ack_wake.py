"""Actual ACK worker interleaving; no SDL/native-cancellation attribution.

The trace hook pauses the unmodified worker immediately before its existing
``if _has_pending_command``. It never changes a worker local or a receipt.
"""
import ast
import os
import threading
import time
import uuid
from types import SimpleNamespace as NS

import pytest

from test_shim_static import exec_shim_nodes, parse_shim_python


@pytest.mark.parametrize('sdk6,pending,dispatch_during_pause', [
    (True, True, True),
    (True, True, False),
    (True, False, False),
    (False, True, False),
    (False, False, False),
], ids=['sdk6_dispatch_race', 'sdk6_pending', 'sdk6_empty', 'modern_pending', 'modern_empty'])
def test_actual_ack_worker_preserves_barrier_and_sdk6_periodic_dispatch(
        sdk6, pending, dispatch_during_pause):
    tree = parse_shim_python()
    client_node = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                       and n.name == 'VNFBridgeClient')
    worker_node = next(n for n in client_node.body if isinstance(n, ast.FunctionDef)
                       and n.name == '_outbox_worker')
    wake_if = [n for n in ast.walk(worker_node) if isinstance(n, ast.If)
               and isinstance(n.test, ast.Name) and n.test.id == '_has_pending_command']
    assert len(wake_if) == 1, 'Expected one actual ACK wake decision'
    functions = [next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                      and n.name == name) for name in
                 ('_vnf_6x_poll_and_execute', '_vnf_execute_pending_command')]

    post_entered, allow_ack = threading.Event(), threading.Event()
    wake_paused, resume_worker = threading.Event(), threading.Event()
    waiter_started, waiter_notified = threading.Event(), threading.Event()
    sentinel_sent = threading.Event()
    errors, wakes, dispatches, posts, observed = [], [], [], [], []
    command = dict(name='owned_probe', args=dict(value='unchanged'), nonce='owned-command')
    mailbox = [command if pending else None]
    cfg = NS(enabled=True)
    runtime = NS(_vnf_back_pending=None, native_command_pending=None)
    client = None
    waiter = None

    def handler(name, arguments):
        # This controlled command sink marks actual dispatch, not native drag
        # admission or a manufactured SDL effect.
        assert mailbox[0] is None
        dispatches.append((name, dict(arguments), threading.get_ident()))
        return dict(success=True)

    def restart():
        wakes.append(dict(thread=threading.get_ident(), dispatched=len(dispatches),
                          mailbox_empty=mailbox[0] is None))

    ns = dict(os=os, threading=threading, time=time, uuid=uuid,
        _vnf_is_renpy6=sdk6, _vnf_runtime=runtime, vnf_player=cfg,
        _vnf_command_poll_stop=False,
        _vnf_pending_command_box=mailbox, _vnf_command_handlers={'owned_probe': handler},
        _vnf_command_result_cache={}, _vnf_command_causal_boundaries={},
        _vnf_log=lambda message: None,
        renpy=NS(exports=NS(restart_interaction=restart)))
    exec_shim_nodes([client_node] + functions, ns)
    ns["_vnf_start_poll_worker"] = lambda kind: None
    worker_code = ns['VNFBridgeClient']._outbox_worker.__code__

    def trace(frame, event, arg):
        if (frame.f_code is worker_code and event == 'line'
                and frame.f_lineno == wake_if[0].lineno and not wake_paused.is_set()):
            observed.append(dict(has_pending=frame.f_locals['_has_pending_command'],
                                 resume_pending=frame.f_locals['resume_pending_command'],
                                 thread=threading.get_ident()))
            wake_paused.set()
            if not resume_worker.wait(5):
                errors.append('Main thread failed to release worker trace gate')
        return trace

    def post(path, payload, timeout=2):
        posts.append((path, dict(payload)))
        if path == '/request':
            post_entered.set()
            if not allow_ack.wait(5):
                errors.append('Main thread failed to release transport ACK')
            return {'ok': True}
        assert path == '/event'
        if payload['type'] == 'command_result':
            assert payload['command'] == 'owned_probe'
            assert payload['nonce'] == 'owned-command' and payload['success'] is True
            return {'ok': True}
        assert payload['type'] == 'game_state'
        sentinel_sent.set()
        return {'ok': True}

    def barrier_waiter():
        with client._outbox_condition:
            waiter_started.set()
            while client._critical_event_items and not client._closed:
                client._outbox_condition.wait()
        waiter_notified.set()

    old_trace = threading.gettrace()
    try:
        threading.settrace(trace)
        try:
            client = ns['VNFBridgeClient'](cfg)
        finally:
            threading.settrace(old_trace)
        client.slot_id = 1
        client._post = post
        ns['_vnf_client'] = client
        request = client._queue_post('/request', dict(id='owned-request'), return_item=True)
        assert post_entered.wait(3), 'Actual outbox worker did not send request'
        assert client.has_pending_critical_events()
        original_stamp = (request['data']['_source_id'], request['data']['_source_seq'])
        if sdk6:
            ns['_vnf_6x_poll_and_execute']()
            assert not dispatches and mailbox[0] is (command if pending else None)

        waiter = threading.Thread(target=barrier_waiter, daemon=True)
        waiter.start()
        assert waiter_started.wait(3)
        allow_ack.set()
        assert wake_paused.wait(3), 'Worker did not reach real ACK wake decision'
        assert waiter_notified.wait(3), 'Barrier waiters were not notified after ACK'
        assert request['done'].is_set() and request['result'][0] == {'ok': True}
        assert not client.has_pending_critical_events() and not client._critical_event_items
        assert (request['data']['_source_id'], request['data']['_source_seq']) == original_stamp
        assert observed[0]['resume_pending'] is True
        assert observed[0]['thread'] == client._outbox_worker_thread.ident
        assert observed[0]['thread'] != threading.get_ident()

        if dispatch_during_pause:
            ns['_vnf_6x_poll_and_execute']()
            assert dispatches == [('owned_probe', {'value': 'unchanged', 'nonce': 'owned-command'},
                                   threading.get_ident())]
            assert mailbox[0] is None
        # A subsequent queued item establishes that the paused decision and
        # any restart call finished before the final assertions.
        client._queue_post('/event', dict(type='game_state'))
        resume_worker.set()
        assert sentinel_sent.wait(3), 'Ordered worker did not continue after ACK'
        assert not errors
        assert [(path, row.get('type')) for path, row in posts] == (
            [('/request', None)]
            + ([('/event', 'command_result')] * 2 if dispatch_during_pause else [])
            + [('/event', 'game_state')])
        if dispatch_during_pause:
            admission, terminal = [row for path, row in posts
                                   if row.get('type') == 'command_result']
            assert admission['execution_pending'] is True and admission['status'] == 'started'
            assert admission['retry_safe'] is False
            assert terminal['execution_pending'] is False and terminal['success'] is True
            assert admission['_source_seq'] < terminal['_source_seq'] < posts[-1][1]['_source_seq']
        assert client._outbox_failure_streak == 0
        assert len(wakes) == int(pending and not sdk6), wakes
        assert [row['has_pending'] for row in observed] == [pending and not sdk6]
        if wakes:
            assert wakes[0]['thread'] == client._outbox_worker_thread.ident
            assert wakes[0]['dispatched'] == 0 and not wakes[0]['mailbox_empty']
        if sdk6:
            ns['_vnf_6x_poll_and_execute']()
            ns['_vnf_6x_poll_and_execute']()
            assert len(dispatches) == int(pending), 'SDK6 dispatch must happen exactly once without restart'
            assert mailbox[0] is None
        else:
            assert not dispatches and mailbox[0] is (command if pending else None)
    finally:
        allow_ack.set()
        resume_worker.set()
        threading.settrace(old_trace)
        if client is not None:
            client._closed = True
            for condition in (client._outbox_condition, client._screenshot_outbox_condition):
                with condition:
                    condition.notify_all()
            client._outbox_worker_thread.join(3)
            client._screenshot_worker_thread.join(3)
            assert not client._outbox_worker_thread.is_alive()
            assert not client._screenshot_worker_thread.is_alive()
        if waiter is not None:
            waiter.join(3)
            assert not waiter.is_alive()
