"""Production acquisition/owner contracts; native responsiveness is a separate gate."""
import ast
import threading
import time
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_shim_static import load_shim_functions, parse_shim_python, shim_nodes


def fixture(kind='choice'):
    clock, events, released, starts = [100.0], [], [], []
    context = NS(current=object())
    config = NS(enabled=True, allow_user_override=False, action_timeout=2.0,
                shim_token='owned', bridge_url='http://127.0.0.1:9',
                poll_interval=.01, command_poll_interval=.01,
                fast_forward=False, turbo=False, debug=False)
    critical = [False]
    client = NS(slot_id=1, _cfg=config, _closed=False, command_poll_timeout=2.,
                has_pending_critical_events=lambda: critical[0],
                cancel_request_retry=lambda request: None, push_event=events.append)
    runtime = NS(active_menu_serial=1, timeline_serial=0, command_poll_epoch=object(),
                 _vnf_old_max_default=None, _vnf_active_choices=None,
                 _vnf_synthetic_input_req=None)
    ns = load_shim_functions('_vnf_set_active_choice_request', '_vnf_set_active_input_request',
        '_vnf_clear_active_request', '_vnf_periodic_action_poll', '_vnf_accept_input_action',
        '_vnf_begin_observation', '_vnf_poll_worker', '_vnf_command_poll_worker',
        '_vnf_6x_input_event', namespace=dict(
            vnf_player=config, _vnf_runtime=runtime, _vnf_client=client,
            _vnf_time_monotonic=lambda: clock[0], _vnf_time=NS(time=lambda: clock[0]),
            _vnf_is_renpy6=True, _vnf_block_mouse=lambda: None,
            _vnf_unblock_mouse=lambda: released.append(clock[0]),
            _vnf_preresolve=NS(reset=lambda: None),
            _vnf_current_menu_context=[None],
            renpy=NS(game=NS(context=lambda: context), display=NS(focus=NS(old_max_default=0)),
                     exports=NS(restart_interaction=lambda: None))))
    exec(compile(ast.Module(body=shim_nodes(classes=('_VNFRequestState',)), type_ignores=[]),
                 '<actual-request-state>', 'exec'), ns)
    ns['_vnf_request'] = ns['_VNFRequestState']()
    ns['_vnf_start_poll_worker'] = lambda kind: starts.append(kind) or {'wake': threading.Event()}
    ns['_vnf_report_pending_choice'] = lambda *args, **kw: None

    def activate(request_id, scope=None):
        if scope is None:
            scope = ns['_VNFRequestScope']('input_request' if kind == 'input' else 'choice_request')
            scope.request_id = request_id
        if kind == 'input':
            ns['_vnf_set_active_input_request'](request_id, scope=scope)
        else:
            ns['_vnf_current_menu_context'][0] = dict(req_id=request_id, scope=scope,
                native_input=(runtime.active_menu_serial, runtime.timeline_serial, context, 1))
            ns['_vnf_set_active_choice_request'](request_id, {1: False, 2: 0},
                choices=['First', 'Second'], external_mode=True, scope=scope)
        return scope, runtime.request_poll_owner
    return ns, activate, clock, events, released, starts, critical, context


def test_modal_can_swallow_legacy_wake_without_hiding_the_accepted_input(monkeypatch):
    import sys
    ns, activate, clock, events, *_ = fixture('input')
    posted, modal = [], ['log']
    ns['_vnf_has_modal_overlay'] = lambda *args: modal[0]
    monkeypatch.setitem(sys.modules, 'pygame', NS(KEYDOWN=2,
        event=NS(post=posted.append, Event=lambda kind, **kw: NS(type=kind, **kw))))
    activate('input')
    ns['_vnf_accept_input_action']({'input_nonce': 'once', 'text': 'owned'})
    for _ in range(3):
        ns['_vnf_wake_legacy_input']()
        clock[0] += .25
    blocked = [e for e in events if e['type'] == 'input_blocked']
    assert len(blocked) == 1 and blocked[0]['input_nonce'] == 'once'
    assert blocked[0]['modal'] == 'log' and not posted
    assert not ns['_vnf_request'].input_delivery.get('outcome_reported')
    modal[0] = None
    ns['_vnf_wake_legacy_input']()
    assert len(posted) == 1 and posted[0]._vnf_input_nonce == 'once'
    assert 'blocked_modal' not in ns['_vnf_request'].input_delivery


@pytest.mark.parametrize('kind', ['choice', 'input'])
@pytest.mark.parametrize('arrival', ['early', 'late', 'none'])
def test_main_thread_deadline_orders_delivery_by_receipt_time(kind, arrival):
    ns, activate, clock, events, released, starts, critical, _ = fixture(kind)
    scope, owner = activate('same')
    clock[0] = 101
    activate('same', scope)
    assert len(starts) == 1  # No duplicate worker/deadline on same-owner resync.
    if arrival != 'none':
        when = 101.9 if arrival == 'early' else 102.1
        assert ns['_vnf_publish_polled_action'](owner, {'type': 'input', 'text': 'x'}, when)
        assert not ns['_vnf_publish_polled_action'](owner, {'text': 'second'}, when)
    critical[0] = True
    clock[0] = 104
    ns['_vnf_collect_request_poll']()
    ns['_vnf_collect_request_poll']()
    assert len(events) == (1 if arrival == 'none' else 0)
    assert released == []  # A deadline is diagnostic, not permission for human input.
    assert ns['_vnf_request'].received_action is None
    critical[0] = False
    ns['_vnf_collect_request_poll']()
    assert (ns['_vnf_request'].received_action is not None) is (arrival != 'none')
    assert len(events) == (1 if arrival == 'none' else 0)


@pytest.mark.parametrize('accepted_path', ['raw_input', 'native_observation'])
def test_native_acceptance_stops_delivery_timeout_and_acquisition(accepted_path):
    ns, activate, clock, events, *_ = fixture('input')
    _, owner = activate('input')
    if accepted_path == 'raw_input':
        ns['_vnf_accept_input_action']({'text': 'x', 'input_nonce': 'nonce'})
    else:
        ns['_vnf_begin_observation']('x')
    clock[0] = 200
    ns['_vnf_collect_request_poll']()
    assert events == []
    assert not ns['_vnf_publish_polled_action'](owner, {'text': 'other'}, 201)


@pytest.mark.parametrize('finished', [False, True])
def test_late_rollback_watcher_only_rearms_the_live_native_invocation(finished):
    ns, activate, clock, events, *_ = fixture()
    scope, old_owner = activate('same')
    scope.finished = finished
    clock[0] = 101
    saved = ns['_vnf_capture_request_poll_boundary']()
    ns['_vnf_runtime'].timeline_serial += 1
    ns['_vnf_runtime'].command_poll_epoch = object()
    ns['_vnf_current_menu_context'][0] = None  # Actual timeline reset clears this.
    ns['_vnf_rearm_request_poll_boundary'](saved)
    assert not ns['_vnf_publish_polled_action'](old_owner, {'index': 1}, 101)
    if finished:
        assert ns['_vnf_runtime'].request_poll_owner is None
    else:
        clock[0] = 102.1  # Preserved original deadline, not a fresh2s grant.
        ns['_vnf_collect_request_poll']()
        assert [event['type'] for event in events] == ['external_timeout']


@settings(max_examples=60, deadline=None)
@given(st.lists(st.sampled_from(['new', 'same', 'tick', 'reply', 'old_reply', 'accept', 'clear']),
                min_size=1, max_size=35))
def test_generated_request_history_never_revives_prior_delivery(history):
    ns, activate, clock, events, released, starts, _, _ = fixture()
    retained = []
    current, scope, serial, deadline, accepted, timed_out = None, None, 0, None, False, False
    timeout_count = 0
    for operation in history:
        if operation == 'new':
            serial += 1
            scope, current = activate(str(serial))
            retained.append(current)
            deadline, accepted, timed_out = clock[0] + 2, False, False
        elif operation == 'same' and current is not None:
            activate(str(serial), scope)
        elif operation == 'clear':
            ns['_vnf_clear_active_request']()
            current = None
        elif operation in ('reply', 'old_reply') and retained:
            owner = current if operation == 'reply' else retained[0]
            if owner is not None:
                result = ns['_vnf_publish_polled_action'](owner, {'index': 1}, clock[0])
                assert result is (owner is current and not accepted)
                if result:
                    accepted = True
                    if clock[0] <= deadline:
                        deadline = None
        elif operation == 'accept' and current is not None:
            ns['_vnf_begin_observation'](1)
            accepted, deadline = True, None
        elif operation == 'tick':
            clock[0] += 1
            if current is not None and deadline is not None and clock[0] >= deadline and not timed_out:
                timeout_count += 1
                timed_out = True
            ns['_vnf_collect_request_poll']()
            # A late delivered mailbox is still consumed after the fallback.
            if current is not None and ns['_vnf_request'].received_action is not None:
                deadline = None
        assert len(events) == timeout_count
        assert all(event['type'] == 'external_timeout' for event in events)


def test_replacement_during_blocking_action_get_drops_response_without_new_worker():
    ns, activate, _, events, _, _, _, _ = fixture()
    first_scope, first = activate('first')
    entered, release = threading.Event(), threading.Event()
    calls, failures = [], []
    def get(worker, path, params, request_owner=None):
        calls.append(params['request_id'])
        entered.set()
        release.wait(3)
        return 200, {'action': {'index': 1}}
    ns['_vnf_raw_poll_get'] = get
    worker = ns['_vnf_new_poll_worker']('action')
    def run():
        try:
            ns['_vnf_poll_worker'](worker)
        except BaseException as exc:
            failures.append(exc)
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(2)
        activate('second')
        # Retire the process while its old response is in flight.
        worker['shutdown'].set()
        release.set()
        thread.join(2)
        assert not thread.is_alive() and failures == []
        assert calls == ['first']
        ns['_vnf_collect_request_poll']()
        assert ns['_vnf_request'].received_action is None and events == []
    finally:
        worker['shutdown'].set()
        release.set()
        thread.join(3)


def test_legacy_input_reissue_keeps_nonce_and_rejects_same_id_replacement(monkeypatch):
    import sys
    ns, activate, clock, events, *_ = fixture('input')
    posted, finished = [], []
    class Ignore(Exception):
        pass
    widget = object()
    ns['renpy'].display.core = NS(IgnoreEvent=Ignore)
    ns['_vnf_find_input_widget'] = lambda: widget
    ns['_vnf_finish_observation'] = lambda: finished.append(True)
    ns['_vnf_original_6x_input_event'] = lambda *args: None
    monkeypatch.setitem(sys.modules, 'pygame', NS(KEYDOWN=2,
        event=NS(post=posted.append, Event=lambda kind, **kw: NS(type=kind, **kw))))
    scope, owner = activate('same')
    ns['_vnf_accept_input_action']({'input_nonce': 'nonce', 'text': 'owned'})
    ns['_vnf_wake_legacy_input']()
    ns['_vnf_wake_legacy_input']()
    clock[0] += .21
    ns['_vnf_wake_legacy_input']()  # First event swallowed by modal.
    assert len(posted) == 2 and posted[0]._vnf_input_nonce == posted[1]._vnf_input_nonce
    assert posted[0].key == 0 and posted[0].unicode == ''
    ns['_vnf_retire_request_poll']()
    activate('same')  # Same wire ID, new native invocation and local token.
    ns['_vnf_accept_input_action']({'input_nonce': 'nonce', 'text': 'successor'})
    with pytest.raises(Ignore):
        ns['_vnf_6x_input_event'](widget, posted[0], 0, 0, 0)
    assert not finished


@pytest.mark.parametrize('kind', ['command', 'action'])
@pytest.mark.parametrize('status', [403, 410])
def test_old_terminal_response_cannot_retire_replacement_client(kind, status):
    ns, activate, *_ = fixture()
    activate('old')
    old = ns['_vnf_client']
    retired = []
    old._retire_slot = lambda code: retired.append(('old', code))
    replacement = NS(**vars(old))
    replacement._retire_slot = lambda code: retired.append(('replacement', code))
    worker = ns['_vnf_new_poll_worker'](kind)
    ns['_vnf_command_poll_stop'] = False
    ns['_vnf_command_poll_gen'] = [object()]
    ns['_vnf_pending_command_box'] = [None]
    def get(*args, **kwargs):
        ns['_vnf_client'] = replacement
        return status, {}
    ns['_vnf_raw_poll_get'] = get
    ns['_vnf_command_poll_worker' if kind == 'command' else '_vnf_poll_worker'](worker)
    assert retired == []
    assert ns['_vnf_pending_command_box'] == [None]


@pytest.mark.parametrize('boundary', ['epoch', 'timeline', 'binding', 'enabled', 'reset'])
def test_response_owner_invalidated_before_publication(boundary):
    ns, activate, clock, events, *_ = fixture('input')
    _, owner = activate('wire-id')
    ns['_vnf_accept_input_action']({'text': 'old', 'input_nonce': 'n'})
    token = ns['_vnf_request'].poll_token
    if boundary == 'epoch':
        ns['_vnf_runtime'].command_poll_epoch = None
    elif boundary == 'timeline':
        ns['_vnf_runtime'].timeline_serial += 1
    elif boundary == 'binding':
        ns['_vnf_client']._cfg.shim_token = 'replacement'
    elif boundary == 'enabled':
        ns['_vnf_runtime'].poll_enabled_token = object()
        ns['_vnf_retire_request_poll']()
    else:
        ns['_vnf_request'].reset()
    assert not ns['_vnf_publish_polled_action'](owner, {'text': 'stale'}, clock[0])
    ns['_vnf_collect_request_poll']()
    assert ns['_vnf_request'].received_action is None and events == []
    if boundary in ('enabled', 'reset'):
        assert ns['_vnf_request'].poll_token is not token
        assert not ns['_vnf_request'].input_delivery


@pytest.mark.parametrize('mode', ['close', 'deadline'])
def test_actual_raw_socket_close_and_absolute_chunk_deadline(mode):
    import socket
    ns, _, *_ = fixture()
    ns['_vnf_time_monotonic'] = time.monotonic
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
    ns['_VNFLIGHT_SHIM_PROTOCOL_VERSION'] = SHIM_PROTOCOL_VERSION
    ns['_vnf_client'].command_poll_timeout = 3 if mode == 'close' else .22
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    listener.settimeout(3)
    ns['_vnf_client']._cfg.bridge_url = 'http://127.0.0.1:%d' % listener.getsockname()[1]
    accepted, stop = threading.Event(), threading.Event()
    errors, requests = [], []
    def server():
        try:
            conn, _ = listener.accept()
            with conn:
                requests.append(conn.recv(4096))
                accepted.set()
                if mode == 'deadline':
                    conn.sendall(b'HTTP/1.0 200 OK\r\n\r\n{')
                    while not stop.wait(.08):
                        conn.sendall(b' ')
                else:
                    stop.wait(3)
        except OSError:
            pass  # Expected when the absolute deadline closes a trickling peer.
    server_thread = threading.Thread(target=server)
    server_thread.start()
    worker = ns['_vnf_new_poll_worker']('command')
    def acquire():
        try:
            ns['_vnf_raw_poll_get'](worker, '/action', {'request_id': 'space / unicode \u00e9'})
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=acquire)
    started = time.monotonic()
    thread.start()
    try:
        assert accepted.wait(2)
        if mode == 'close':
            ns['_vnf_close_poll_socket'](worker)
        thread.join(1)
        assert not thread.is_alive() and errors
        assert time.monotonic() - started < 1.5
        assert worker['socket'] is None
        request = requests[0].decode('ascii')
        assert '/1/action?request_id=space+%2F+unicode+%C3%A9' in request
        assert 'X-VNFlight-Shim-Token: owned' in request
        assert 'X-VNFlight-Shim-Protocol:' in request
    finally:
        stop.set()
        ns['_vnf_close_poll_socket'](worker)
        thread.join(2)
        listener.close()
        server_thread.join(2)
    assert not server_thread.is_alive()


def add_production(ns, *names):
    from test_shim_static import shown_input_helpers
    names += tuple(shown_input_helpers(names, ns))
    nodes = [n for n in parse_shim_python().body
             if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(nodes) == len(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<production-boundary>', 'exec'), ns)


@pytest.mark.parametrize('boundary', ['disable_enable', 'rollback', 'successor'])
def test_native_wrapper_completion_follows_its_scope_after_rearm(boundary):
    ns, activate, clock, events, *_ = fixture('input')
    add_production(ns, '_vnf_input_wrapper', '_vnf_set_config_key')
    ns['_vnf_transform_input_prompt'] = lambda prompt, default, screen: prompt
    ns['_vnf_refresh_dialogue_advance_preferences'] = lambda: None
    ns['_vnf_restore_turbo'] = lambda: None
    ns['_vnf_disable_fast_forward'] = lambda: None
    ns['_vnf_pref_restore_all'] = lambda: None
    ns['renpy'].text = NS(extras=NS(filter_text_tags=lambda text, **kw: text))
    ns['_vnf_client'].push_request = lambda *args, **kw: 'same'
    ns['_vnf_client'].push_event_sync = events.append
    ns['_vnf_is_legacy'] = False
    original_delivery = []
    def native(*args, **kwargs):
        draw(args[0])
        original_scope = ns['_vnf_request'].poll_scope
        original_delivery.append(ns['_vnf_request'].input_delivery)
        if boundary == 'disable_enable':
            ns['_vnf_set_config_key']('enabled', False, remote=False)
            assert not ns['_vnf_request'].input_delivery
            ns['_vnf_set_config_key']('enabled', True, remote=False)
        elif boundary == 'rollback':
            saved = ns['_vnf_capture_request_poll_boundary']()
            ns['_vnf_runtime'].timeline_serial += 1
            ns['_vnf_runtime'].command_poll_epoch = object()
            ns['_vnf_rearm_request_poll_boundary'](saved)
        else:
            activate('same')  # Distinct invocation, identical wire id.
        ns['_vnf_accept_input_action']({'text': 'returned', 'input_nonce': 'new-nonce'})
        ns['_vnf_request'].input_delivery['submitted'] = True
        ns['_vnf_request'].input_delivery['submitted_value'] = 'returned'
        if boundary != 'successor':
            assert ns['_vnf_request'].poll_scope is original_scope
            assert ns['_vnf_request'].input_delivery['screen'] == 'custom_screen'
        return 'returned'
    ns['_vnf_original_input'] = native
    from native_input_helpers import install_prompt_draw
    draw = install_prompt_draw(ns)
    assert ns['_vnf_input_wrapper']('Name?', screen='custom_screen') == 'returned'
    outcome = next(e for e in events if e['type'] == 'input_resolved')
    if boundary == 'successor':
        assert outcome['resolved_by'] == 'user' and 'input_nonce' not in outcome
        assert ns['_vnf_request'].request_id == 'same'
        assert ns['_vnf_request'].input_delivery['input_nonce'] == 'new-nonce'
    else:
        assert outcome['resolved_by'] == 'external' and outcome['input_nonce'] == 'new-nonce'
        assert ns['_vnf_request'].request_id is None


@pytest.mark.parametrize('accepted', [True, False])
def test_synthetic_rearm_requires_current_field_discovery_and_keeps_live_delivery(accepted):
    from test_custom_input_screen import _NativeField
    ns, _, clock, events, *_ = fixture('input')
    add_production(ns, '_vnf_refresh_screen_inputs', '_vnf_input_screen_still_filled',
                   '_vnf_input_field_key')
    runtime = ns['_vnf_runtime']
    runtime._vnf_synthetic_input_req = None
    for name in ('tag', 'key', 'widget', 'owner'):
        ns['_vnf_screen_input_' + name] = [None]
    ns['_vnf_filled_input_screen'] = [None]
    ns['_vnf_transform_input_prompt'] = lambda text: text
    ns['_vnf_client'].push_request = lambda *args, **kw: 'field'
    ns['_vnf_client'].push_event_sync = events.append
    screen = object()
    ns['renpy'].exports.get_screen = lambda tag, layer=None: screen
    widget = _NativeField(editable=True, content='')
    def scrape():
        ns['_vnf_refresh_screen_inputs']([dict(_tag='form', modal=True, texts=['Name'],
            _input_widgets=[((0,), widget)])])
    scrape()
    old = runtime.request_poll_owner
    if accepted:
        ns['_vnf_accept_input_action']({'input_nonce': 'first', 'text': 'owned'})
    scrape()
    assert runtime.request_poll_owner is old
    if accepted:
        assert ns['_vnf_request'].input_delivery['input_nonce'] == 'first'
    runtime.poll_enabled_token = object()
    ns['_vnf_retire_request_poll']()
    scrape()
    assert runtime.request_poll_owner is not old
    assert not ns['_vnf_publish_polled_action'](old, {'text': 'stale'}, clock[0])
    acquired = ns['_vnf_publish_polled_action'](runtime.request_poll_owner,
        {'text': 'current'}, clock[0])
    if accepted:
        assert not acquired and ns['_vnf_request'].input_delivery['input_nonce'] == 'first'
    else:
        assert acquired


@pytest.mark.parametrize('stage', ['before_attach', 'connect', 'recv', 'before_publish'])
def test_request_replacement_cancels_only_old_socket_before_next_acquisition(monkeypatch, stage):
    import socket
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
    ns, activate, clock, events, *_ = fixture()
    ns['_VNFLIGHT_SHIM_PROTOCOL_VERSION'] = SHIM_PROTOCOL_VERSION
    _, old = activate('old')
    worker = ns['_vnf_new_poll_worker']('action')
    sockets, replaced = [], []
    def replace():
        if not replaced:
            replaced.append(activate('new')[1])
    class Socket:
        def __init__(self):
            self.closed = False
            self.sent = False
            self.reads = 0
            sockets.append(self)
        def settimeout(self, seconds):
            pass
        def connect(self, address):
            if stage == 'connect' and not replaced:
                replace()
        def sendall(self, data):
            self.sent = True
        def recv(self, size):
            if stage == 'recv' and not replaced:
                replace()
            self.reads += 1
            return b'HTTP/1.0 200 OK\r\n\r\n{"action":{"index":1}}' if self.reads == 1 else b''
        def shutdown(self, how):
            self.closed = True
        def close(self):
            self.closed = True
    def resolve(*args):
        if stage == 'before_attach' and not replaced:
            replace()
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 9))]
    monkeypatch.setattr(socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(socket, 'socket', lambda *args: Socket())
    if stage == 'before_publish':
        status, body = ns['_vnf_raw_poll_get'](worker, '/action', request_owner=old)
        replace()
        assert not ns['_vnf_publish_polled_action'](old, body['action'], clock[0])
    else:
        with pytest.raises(IOError):
            ns['_vnf_raw_poll_get'](worker, '/action', request_owner=old)
    assert not worker['retired']  # Same process worker can acquire its successor.
    assert all(sock.closed for sock in sockets)
    if stage == 'before_attach':
        assert sockets == []
    status, body = ns['_vnf_raw_poll_get'](worker, '/action', request_owner=replaced[0])
    assert status == 200 and body['action']['index'] == 1
    assert ns['_vnf_publish_polled_action'](replaced[0], body['action'], clock[0])
    assert worker['socket'] is None


@pytest.mark.parametrize('kind', ['command', 'action'])
@pytest.mark.parametrize('status', [403, 410])
def test_actual_plain_text_terminal_response_retires_captured_worker(kind, status):
    import socket
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
    ns, activate, *_ = fixture()
    ns['_VNFLIGHT_SHIM_PROTOCOL_VERSION'] = SHIM_PROTOCOL_VERSION
    ns['_vnf_time_monotonic'] = time.monotonic
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    listener.settimeout(2)
    client = ns['_vnf_client']
    client._cfg.bridge_url = 'http://127.0.0.1:%d' % listener.getsockname()[1]
    activate('request')
    retired = []
    def retire(code):
        retired.append(code)
        client._closed = True
    client._retire_slot = retire
    ns['_vnf_command_poll_stop'] = False
    ns['_vnf_command_poll_gen'] = [object()]
    ns['_vnf_pending_command_box'] = [None]
    failures = []
    def server():
        try:
            conn, _ = listener.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(('HTTP/1.0 %d Rejected\r\nContent-Type: text/plain\r\n\r\nForbidden' % status).encode('ascii'))
        except OSError as exc:
            failures.append(exc)
    worker = ns['_vnf_new_poll_worker'](kind)
    def run():
        try:
            ns['_vnf_command_poll_worker' if kind == 'command' else '_vnf_poll_worker'](worker)
        except BaseException as exc:
            failures.append(exc)
    server_thread = threading.Thread(target=server)
    poll_thread = threading.Thread(target=run)
    server_thread.start()
    poll_thread.start()
    try:
        poll_thread.join(2)
        assert not poll_thread.is_alive(), 'Terminal response did not stop polling'
        assert retired == [status] and failures == []
    finally:
        worker['shutdown'].set()
        ns['_vnf_close_poll_socket'](worker)
        listener.close()
        poll_thread.join(3)
        server_thread.join(3)
    assert not poll_thread.is_alive() and not server_thread.is_alive()


@pytest.mark.parametrize('slot,url', [
    (None, 'http://127.0.0.1'), (1, 'http://example.invalid'), (1, 'ftp://localhost')])
def test_raw_poll_rejects_invalid_binding_before_resolution(monkeypatch, slot, url):
    ns, *_ = fixture()
    worker = ns['_vnf_new_poll_worker']('action')
    worker['binding'] = slot, url, 'test'
    monkeypatch.setattr('socket.getaddrinfo', lambda *args: pytest.fail('unexpected resolution'))
    with pytest.raises(ValueError):
        ns['_vnf_raw_poll_get'](worker, '/action')
