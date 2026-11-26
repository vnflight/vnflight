"""Actual shim transport and bridge checks for terminal disable delivery."""
import ast
import json
import threading
import time
import urllib.request
from types import SimpleNamespace as NS

import pytest

from test_shim_static import exec_shim_nodes, load_shim_functions, parse_shim_python
from test_drag_bridge import scenario
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, shim_payload_error


@pytest.fixture
def transport():
    game = scenario()
    game.admit()
    calls, accepted, logs = [], [], []
    behavior = [None]
    runtime = NS(timeline_serial=0, drag_operation=None)

    def urlopen(request, timeout=0):
        payload = json.loads(request.data.decode('utf-8'))
        calls.append((request.full_url, payload))
        if behavior[0] is not None:
            behavior[0](payload)
        assert request.full_url.endswith('/1/event')
        assert shim_payload_error(payload) is None
        error = game.game._shim_transport.check('/event', payload)
        if error != 'duplicate_shim_position':
            assert error is None
            game.game.push_event(payload)
            game.game._shim_transport.commit('/event', payload)
            accepted.append(payload)
        return NS(read=lambda: b'{"ok":true}')

    ns = dict(os=__import__('os'), threading=threading, time=time, uuid=__import__('uuid'),
        _vnf_runtime=runtime, _VNF_HAS_URLLIB=True, _vnf_is_legacy=False,
        _VNFLIGHT_SHIM_PROTOCOL_VERSION=SHIM_PROTOCOL_VERSION,
        _vnf_urllib_request=NS(Request=urllib.request.Request, urlopen=urlopen),
        _vnf_log=logs.append)
    node = next(n for n in parse_shim_python().body if isinstance(n, ast.ClassDef)
                and n.name == 'VNFBridgeClient')
    exec_shim_nodes([node], ns)
    cfg = NS(enabled=False, bridge_url='http://127.0.0.1:1', shim_token='owned-test', debug=False)
    client = ns['VNFBridgeClient'](cfg)
    client.slot_id = 1
    client._source_id = 'drag-shim'
    client._source_event_serial = 1
    client._delivery_retry_delay = .001
    ns['_vnf_client'] = client
    owner = dict(client=client, nonce='one', terminal=True, timeline=0,
        source_control_id='input:Gem', target_control_id='input:Socket')
    runtime.drag_operation = owner
    receipt_ns = load_shim_functions('_vnf_receipt')
    receipt = receipt_ns['_vnf_receipt']('act', _owner=owner, operation='drag',
        resolved_as='input', interaction_type='drag', source_control_id='input:Gem',
        target_control_id='input:Socket', drag_phase='cancelled', reason='drag_disabled',
        cancellation_reason='drag_disabled', outcome='cancelled', success=False,
        execution_pending=False, execution_applied=True, input_started=True,
        press_delivered=True, movement_observed=True, release_delivered=False,
        gesture_completed=False, retry_safe=False, cleanup_status='retained')
    p = NS(game=game.game, client=client, cfg=cfg, owner=owner, receipt=receipt,
           runtime=runtime, ns=ns, calls=calls, accepted=accepted, behavior=behavior, logs=logs)
    yield p
    client._closed = True
    for condition in (client._outbox_condition, client._screenshot_outbox_condition):
        with condition:
            condition.notify_all()
    client._outbox_worker_thread.join(2)
    client._screenshot_worker_thread.join(2)
    item = client._disabled_drag_terminal
    if item is not None:
        assert item['done'].wait(2)


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.005)
    assert predicate()


def test_disabled_terminal_overtakes_paused_items_without_reordering_story_or_reviving_drag(transport):
    p = transport
    for text in ('earlier one', 'earlier two'):
        p.client._queue_post('/event', dict(type='narration', text=text, timeline_serial=0))
    for phase in ('prepared', 'pressed'):
        progress = dict(p.receipt, success=True, execution_pending=True, drag_phase=phase,
                        movement_observed=False, execution_applied=phase == 'pressed',
                        input_started=phase == 'pressed', press_delivered=phase == 'pressed')
        for key in ('reason', 'cancellation_reason', 'outcome', 'cleanup_status'):
            progress.pop(key)
        p.client._queue_post('/event', progress)
    time.sleep(.03)
    assert p.calls == [] and p.client._outbox_failure_streak == 0
    item = p.client._push_disabled_drag_terminal(p.receipt, p.owner)
    assert item['done'].wait(3) and item['status'] == 'delivered'
    assert len(p.calls) == 1 and p.calls[0][1]['drag_phase'] == 'cancelled'
    assert p.game.get_action_transaction('one')['transaction_state'] == 'failed'
    assert p.game._active_action_nonce is None
    p.cfg.enabled = True
    wait_until(lambda: len(p.accepted) == 5)
    assert [r['text'] for r in p.accepted if r['type'] == 'narration'] == ['earlier one', 'earlier two']
    assert [r['_source_seq'] for r in p.accepted] == [6, 2, 3, 4, 5]
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'failed' and tx['drag_phase'] == 'cancelled'
    assert not p.game.transport_status().get('suspended')
    assert p.client._transport_suspension is None


def test_ordinary_disabled_traffic_has_no_terminal_permission(transport):
    p = transport
    for event in (p.receipt, dict(type='narration', text='hidden'), dict(type='game_state')):
        assert p.client.push_event(event) is None
        assert p.client._post('/event', event) is None
    assert p.client._get('/commands') is None
    assert p.calls == []
    forged = dict(p.receipt, operation='act')
    assert p.client._push_disabled_drag_terminal(forged, p.owner) is None
    assert p.client._push_disabled_drag_terminal(p.receipt, dict(p.owner)) is None
    assert p.client._disabled_drag_terminal is None


@pytest.mark.parametrize('failure', ['transient', 'busy', 'lost_ack'])
def test_terminal_retries_same_occurrence_without_disabled_transport_diagnostics(transport, failure):
    p = transport
    attempts = [0]

    class Busy(Exception):
        code = 503

        def read(self):
            return b'{"retryable":true,"error":"reservation_busy"}'

    def fail(payload):
        attempts[0] += 1
        if failure == 'lost_ack' and attempts[0] == 1:
            assert p.game._shim_transport.check('/event', payload) is None
            p.game.push_event(payload)
            p.game._shim_transport.commit('/event', payload)
            p.accepted.append(payload)
            raise OSError('reply lost after commit')
        if failure == 'transient' and attempts[0] <= 6:
            raise OSError('temporary outage beyond ordinary attempt limit')
        if failure == 'busy' and attempts[0] <= 6:
            raise Busy()

    p.behavior[0] = fail
    item = p.client._push_disabled_drag_terminal(p.receipt, p.owner)
    assert item['done'].wait(3) and item['status'] == 'delivered'
    assert attempts[0] == (2 if failure == 'lost_ack' else 7)
    assert len(p.accepted) == 1 and len({r['_source_seq'] for _, r in p.calls}) == 1
    assert all(url.endswith('/event') for url, _ in p.calls)
    assert p.game.get_action_transaction('one')['transaction_state'] == 'failed'
    assert p.client._transport_suspension is None


def test_existing_transport_suspension_does_not_block_or_gain_privilege_from_terminal(transport):
    p = transport
    prior = dict(state='suspended', suspension_id='unrelated-existing-delivery')
    p.client._transport_suspension = prior
    item = p.client._push_disabled_drag_terminal(p.receipt, p.owner)
    assert item['done'].wait(3) and item['status'] == 'delivered'
    assert len(p.calls) == 1 and p.calls[0][0].endswith('/event')
    assert p.client._transport_suspension is prior
    assert p.game.get_action_transaction('one')['transaction_state'] == 'failed'


@pytest.mark.parametrize('retirement', ['closed', 'client', 'source', 'slot', 'timeline'])
def test_terminal_permission_stops_when_original_delivery_owner_retires(transport, retirement):
    p = transport

    def retire(payload):
        if retirement == 'closed': p.client._closed = True
        elif retirement == 'client': p.ns['_vnf_client'] = object()
        elif retirement == 'source': p.client._source_id = 'replacement'
        elif retirement == 'slot': p.client.slot_id = 2
        else: p.runtime.timeline_serial += 1
        raise OSError('owner retired during request')

    p.behavior[0] = retire
    item = p.client._push_disabled_drag_terminal(p.receipt, p.owner)
    assert item['done'].wait(3) and item['status'] == 'owner_retired'
    assert len(p.calls) == 1 and p.accepted == []


def test_pending_terminal_cannot_be_overwritten_by_another_disable(transport):
    p = transport
    entered, release = threading.Event(), threading.Event()

    def block(payload):
        entered.set()
        assert release.wait(2)

    p.behavior[0] = block
    item = p.client._push_disabled_drag_terminal(p.receipt, p.owner)
    try:
        assert entered.wait(2)
        p.cfg.enabled = True
        assert p.client.has_pending_critical_events()
        ns = load_shim_functions('_vnf_native_pending', namespace={'_vnf_runtime': p.runtime, '_vnf_client': p.client})
        p.runtime.drag_operation = None
        assert ns['_vnf_native_pending']()
        other = dict(p.owner, nonce='two')
        p.runtime.drag_operation = other
        assert p.client._push_disabled_drag_terminal(dict(p.receipt, nonce='two'), other) is None
        assert p.client._disabled_drag_terminal is item
    finally:
        release.set()
    assert item['done'].wait(3)
    wait_until(lambda: not p.client.has_pending_critical_events())


def test_disable_racing_inflight_story_pauses_failure_accounting_and_preserves_queue(transport):
    p = transport
    entered, release = threading.Event(), threading.Event()
    first = [True]

    def request(payload):
        if payload['type'] == 'narration' and first[0]:
            first[0] = False
            entered.set()
            assert release.wait(2)
            raise OSError('disable raced a request already in flight')

    p.behavior[0] = request
    p.cfg.enabled = True
    p.client._queue_post('/event', dict(type='narration', text='earlier', timeline_serial=0))
    try:
        assert entered.wait(2)
        p.cfg.enabled = False
        release.set()
        item = p.client._push_disabled_drag_terminal(p.receipt, p.owner)
        assert item['done'].wait(3) and item['status'] == 'delivered'
        time.sleep(.03)
        assert p.client._outbox_failure_streak == 0
        assert p.client._transport_suspension is None
        assert [r['type'] for r in p.accepted] == ['command_result']
        p.cfg.enabled = True
        wait_until(lambda: len(p.accepted) == 2)
        assert p.accepted[-1]['text'] == 'earlier'
    finally:
        release.set()


def test_terminal_thread_start_failure_releases_private_admission_guard(transport):
    p = transport

    class BrokenThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            raise RuntimeError('thread unavailable')

    p.ns['_vnf_threading_module'] = NS(Thread=BrokenThread, Event=threading.Event)
    assert p.client._push_disabled_drag_terminal(p.receipt, p.owner) is None
    assert p.client._disabled_drag_terminal is None
    assert not p.client.has_pending_critical_events()
    assert p.calls == [] and p.logs


@pytest.mark.parametrize('previous_failures', [0, 3])
def test_paused_synchronous_observation_expires_without_late_delivery(transport, previous_failures):
    p = transport
    p.client._outbox_failure_streak = previous_failures
    outcome = p.client._queue_post('/event', dict(type='game_state', timeline_serial=0),
                                   wait=True, timeout=.03)
    assert outcome is None or outcome[0] is p.client.POST_ACCEPTANCE_UNKNOWN
    p.cfg.enabled = True
    time.sleep(.15)
    assert p.calls == [] and p.client._outbox_failure_streak == previous_failures


@pytest.mark.parametrize('callback_raises', [False, True])
@pytest.mark.parametrize('reason', ['drag_disabled', 'drag_context_changed'])
def test_finish_inside_observed_callback_freezes_valid_receipt_before_callback_returns(transport, callback_raises, reason):
    p = transport
    p.cfg.enabled = reason != 'drag_disabled'
    names = {'_vnf_drag_observe_run', '_vnf_drag_return_value', '_vnf_drag_readback',
             '_vnf_drag_finish', '_vnf_receipt', '_vnf_binding_instance_dict'}
    nodes = [n for n in parse_shim_python().body
             if isinstance(n, ast.FunctionDef) and n.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<actual drag receipt path>', 'exec'), p.ns)
    remembered = {}
    p.ns.update(vnf_player=p.cfg, _vnf_drag_scope_current=lambda owner: False,
                _vnf_drag_cleanup=lambda owner, retained: 'retained',
                _vnf_remember_command_result=lambda nonce, receipt: remembered.update({nonce: receipt}),
                _vnf_types=__import__('types'),
                _vnf_slider_number=lambda value: type(value) in (int, float))
    class NativeInstance:
        pass
    source = NativeInstance()
    source.x, source.y = 151, 100
    assert p.ns['_vnf_binding_instance_dict'](source) is source.__dict__
    assert p.ns['_vnf_binding_instance_dict'](None) is None
    p.owner.update(terminal=False, source=source, source_locator=None,
        dispatching=True, pressed=True, moved=False, released=False, input_started=True,
        initial_position=(100, 100), pending={'type': 1}, callbacks=[], callback_status='complete')
    p.runtime.drag_pygame = NS(MOUSEBUTTONUP=2)
    p.runtime.drag_originals = {'run': lambda action, *args, **kwargs: action(*args, **kwargs)}
    invocations = []
    emitted = []

    def callback(drags):
        assert len(drags) == 1 and drags[0] is source
        invocations.append(True)
        if len(invocations) == 1:
            return False
        p.ns['_vnf_drag_finish'](p.owner, reason, True)
        # Require the real worker to deliver while this invocation is still
        # on the stack, reproducing the native disable/context race exactly.
        wait_until(lambda: len(p.accepted) == 1)
        receipt = remembered['one']
        assert shim_payload_error(receipt) is None
        assert receipt['callback_observation_status'] == 'truncated'
        assert receipt['callback_observations'] == [dict(name='dragging',
            source_control_ids=['input:Gem'], status='returned',
            return_value={'type': 'bool', 'value': False})]
        emitted.append(json.dumps(receipt, sort_keys=True))
        if callback_raises:
            raise RuntimeError('native callback error after cancellation')
        return None

    source.dragging = callback
    assert p.ns['_vnf_drag_observe_run'](callback, [source]) is False
    if callback_raises:
        with pytest.raises(RuntimeError, match='native callback error'):
            p.ns['_vnf_drag_observe_run'](callback, [source])
    else:
        assert p.ns['_vnf_drag_observe_run'](callback, [source]) is None
    assert p.owner['callbacks'][-1]['status'] == ('raised' if callback_raises else 'returned')
    # Freeze nested wire containers as well as the list and record itself.
    p.owner['callbacks'][0]['source_control_ids'].append('input:later')
    p.owner['callbacks'][0]['return_value']['value'] = True
    assert json.dumps(remembered['one'], sort_keys=True) == emitted[0]
    assert p.game.get_action_transaction('one')['transaction_state'] == 'failed'
    assert p.client._transport_suspension is None
