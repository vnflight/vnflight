"""Generated real-HTTP admission traces against an independent event model."""
import pytest
from hypothesis import given, settings, strategies as st, HealthCheck, example
from test_bridge_http import provisioned_bridge, _assign_slot
from credential_helpers import shim_request
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def claim(bridge, slot, instance, replaces=None):
    client = bridge.clients[slot]
    code, body = shim_request(client, 'POST', client.bridge_url + '/slots/assign', dict(game_id=client.fixture_game_id,
        game_pid=client.fixture_game_pid, launch_id=client.credential.binding.game_launch_id,
        shim_protocol_version=SHIM_PROTOCOL_VERSION, shim_instance=instance, replaces=replaces))
    return code, body, None


def send(bridge, slot, instance, seq, *, route='event', kind='narration', **extra):
    body = dict(type=kind, text='row-%s' % seq, _shim_instance=instance, _source_seq=seq,
                _source_lane='screenshot' if kind=='screenshot' else 'story')
    if kind == 'screenshot':
        body['image'] = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=='
    body.update(extra)
    return bridge.post('/%s/%s' % (slot, route), body)


@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@example(steps=[('story', 7), ('reclaim', 1), ('reload', 1), ('frame', 20), ('delayed', 9), ('story', 1), ('retry', 1), ('reset', 3)])
@example(steps=[('abandoned', 7), ('reload', 1), ('abandoned', 2)])
@given(steps=st.lists(st.tuples(st.sampled_from(['story', 'frame', 'reset', 'reload', 'delayed', 'retry', 'reclaim', 'abandoned']),
                              st.integers(1, 20)), min_size=1, max_size=25))
def test_generated_reload_and_lane_delivery(provisioned_bridge, steps):
    bridge = provisioned_bridge
    if not hasattr(bridge, '_source_model_slot'):
        bridge._source_model_slot = _assign_slot(bridge)
        bridge._source_model_run = 0
    bridge._source_model_run += 1
    slot = bridge._source_model_slot
    client = bridge.clients[slot]
    instance = client.fixture_shim_instance + '-run-%s' % bridge._source_model_run
    assert claim(bridge, slot, instance, bridge.manager.get(slot)._shim_transport.instance)[0] == 200
    assert send(bridge, slot, instance, 1, route='reset')[0] == 200
    base_instance = instance
    old = []
    floors = {'story': 1, 'screenshot': 0}
    committed = {'story': {1}, 'screenshot': set()}
    serial = None
    for op, number in steps:
        gs = bridge.manager.get(slot)
        if op == 'reload':
            old.append(instance)
            instance = base_instance + '-reload-%s' % len(old)
            assert claim(bridge, slot, instance, old[-1])[0] == 200
            committed = {'story': set(), 'screenshot': set()}
            floors = {'story': 0, 'screenshot': 0}
            serial = None
        elif op == 'reclaim':
            assert claim(bridge, slot, instance)[0] == 200
        elif op == 'abandoned':
            # HTTP timeout does not cancel a server handler. The next POST may
            # complete first while the abandoned ordinary event arrives late.
            high = floors['story'] + 2
            for seq in (high, high - 1):
                text = 'abandoned-%s-%s' % (instance, seq)
                result = send(bridge, slot, instance, seq, text=text, timeline_serial=number)
                assert result[0] == 200 and result[1].get('status') != 'ignored'
                assert sum(event.get('text') == text for event in gs.transcript) == 1
                assert send(bridge, slot, instance, seq, text=text)[1]['status'] == 'ignored'
                committed['story'].add(seq)
            floors['story'] = high
            serial = max(serial or 0, number)
        elif op == 'delayed' and old:
            before = gs.get_state()
            for kind in ('narration', 'game_resumed', 'screenshot', 'game_ended'):
                result = send(bridge, slot, old[0], number+100, kind=kind,
                              reason='quit', timeline_serial=999)
                assert result[0] == 200 and result[1].get('status') == 'ignored'
            assert claim(bridge, slot, old[0])[0] == 409
            assert send(bridge, slot, old[0], 999, route='reset')[1]['status'] == 'ignored'
            assert bridge.manager.get(slot) is gs
            assert gs.get_state()['decision'] == before['decision']
        else:
            lane = 'screenshot' if op == 'frame' else 'story'
            route = 'reset' if op == 'reset' else 'event'
            kind = 'screenshot' if lane == 'screenshot' else 'narration'
            seq = floors[lane] if op == 'retry' and floors[lane] else number
            result = send(bridge, slot, instance, seq, route=route, kind=kind, timeline_serial=number)
            assert result[0] == 200
            if seq in committed[lane] or lane == 'screenshot' and seq <= floors[lane]:
                assert result[1].get('status') == 'ignored'
            else:
                committed[lane].add(seq)
                floors[lane] = max(floors[lane], seq)
                if route == 'reset':
                    serial = None
                elif lane == 'story':
                    serial = max(serial or 0, number)
        current = gs.get_state()['decision']
        assert current['shim_instance'] == instance
        assert current['timeline_serial'] == serial


def test_rejected_payload_does_not_consume_position(provisioned_bridge):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    instance = bridge.clients[slot].fixture_shim_instance
    assert send(bridge, slot, instance, 1, route='request', kind='choice_request', id='r', choices=5)[0] == 400
    assert send(bridge, slot, instance, 1, route='request', kind='choice_request', id='r', choices=['Go'])[0] == 200
    assert bridge.manager.get(slot).get_state()['pending_request']['id'] == 'r'


def test_journal_failure_does_not_consume_reset_position(provisioned_bridge, monkeypatch):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    instance = bridge.clients[slot].fixture_shim_instance
    gs = bridge.manager.get(slot)
    generation = gs.reset_generation
    with monkeypatch.context() as patch:
        patch.setattr(gs, '_persist_transaction_meta', lambda **kw: False)
        status, body, _ = send(bridge, slot, instance, 1, route='reset')
        assert status == 503
        assert body['error'] == 'generation_commit_pending'
        assert body['retryable'] is True and body['outcome'] == 'unconfirmed'
    assert send(bridge, slot, instance, 1, route='reset')[0] == 200
    assert gs.reset_generation == generation+1
    assert send(bridge, slot, instance, 1, route='reset')[1]['status'] == 'ignored'
    assert gs.reset_generation == generation+1


def test_real_shim_outbox_stamps_both_lanes_with_one_incarnation():
    import ast
    import threading
    import time
    import uuid
    from types import SimpleNamespace
    from test_shim_static import parse_shim_python, exec_shim_nodes
    tree = parse_shim_python()
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'VNFBridgeClient')
    ns = exec_shim_nodes([node], dict(os=__import__('os'), threading=threading, time=time, uuid=uuid))
    client = ns['VNFBridgeClient'](SimpleNamespace(enabled=True))
    client.slot_id = 1
    sent = []
    reset_sent = threading.Event()
    def post(path, body, timeout=2):
        sent.append((path, dict(body)))
        if path == '/reset':
            reset_sent.set()
        return {'ok': True}
    client._post = post
    try:
        client._queue_post('/event', {'type': 'screenshot'}, wait=True)
        client._queue_post('/request', {'type': 'choice_request'}, wait=True)
        client.reset_bridge()
        assert reset_sent.wait(2), 'Asynchronous reset must follow the queued story request'
        assert {body['_shim_instance'] for _, body in sent} == {client._source_id}
        assert [(body['_source_lane'], body['_source_seq']) for _, body in sent] == [
            ('screenshot', 1), ('story', 1), ('story', 2)]
    finally:
        client._closed = True
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()
        for worker in (client._outbox_worker_thread, client._screenshot_worker_thread):
            worker.join(2)
            assert not worker.is_alive()



def test_shim_refuses_decision_from_previous_incarnation():
    from types import SimpleNamespace
    from test_shim_static import load_shim_functions
    ns = load_shim_functions('_vnf_act_decision_is_current', namespace={
        '_vnf_client': SimpleNamespace(_source_id='current'),
        '_vnf_runtime': SimpleNamespace(timeline_serial=0)})
    check = ns['_vnf_act_decision_is_current']
    row = {'source': 'button'}
    assert check({'shim_instance': 'current', 'timeline_serial': 0}, row)
    assert not check({'shim_instance': 'retired', 'timeline_serial': 0}, row)


def test_public_client_reset_preserves_source_authority(provisioned_bridge):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    client = bridge.clients[slot]
    instance = client.fixture_shim_instance
    assert send(bridge, slot, instance, 7, timeline_serial=4)[0] == 200
    assert client.reset_bridge() is True
    assert send(bridge, slot, instance, 7, timeline_serial=4)[1]['status'] == 'ignored'
    assert send(bridge, slot, instance, 8, timeline_serial=4)[0] == 200
    assert bridge.manager.get(slot).get_state()['decision']['shim_instance'] == instance


@pytest.mark.parametrize('field,value', [('_source_lane', []), ('_source_lane', {}),
    ('_source_seq', True), ('_source_seq', 0), ('_source_seq', '1'), ('_shim_instance', [])])
def test_bad_envelope_refused_without_poisoning_slot(provisioned_bridge, field, value):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    instance = bridge.clients[slot].fixture_shim_instance
    body = dict(type='narration', text='test', _shim_instance=instance,
                _source_lane='story', _source_seq=1)
    body[field] = value
    assert bridge.post('/%s/event' % slot, body)[0] == 400
    assert send(bridge, slot, instance, 1, timeline_serial=1)[0] == 200


def test_retired_reset_cannot_masquerade_as_client_by_adding_origin(provisioned_bridge):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    old = bridge.clients[slot].fixture_shim_instance
    assert claim(bridge, slot, 'replacement', old)[0] == 200
    gs = bridge.manager.get(slot)
    generation = gs.reset_generation
    assert send(bridge, slot, old, 5, route='reset', origin='client')[0] == 403
    assert gs.reset_generation == generation


@pytest.mark.parametrize('defect', ['accept_retired', 'accept_duplicate', 'keep_old_positions'])
def test_generated_oracle_detects_transport_regressions(provisioned_bridge, monkeypatch, defect):
    from vnflight.shim_transport import ShimTransportWindow
    if defect == 'keep_old_positions':
        original = ShimTransportWindow.claim
        def broken(self, instance, replaces=None):
            positions = dict(self.positions)
            committed = {lane: set(values) for lane, values in self.committed.items()}
            result = original(self, instance, replaces)
            self.positions.update(positions)
            self.committed.update(committed)
            return result
        monkeypatch.setattr(ShimTransportWindow, 'claim', broken)
    else:
        original = ShimTransportWindow.check
        def broken(self, route, payload):
            reason = original(self, route, payload)
            ignored = 'retired_shim_instance' if defect == 'accept_retired' else 'duplicate_shim_position'
            return None if reason == ignored else reason
        monkeypatch.setattr(ShimTransportWindow, 'check', broken)
    with pytest.raises(AssertionError):
        test_generated_reload_and_lane_delivery.hypothesis.inner_test(provisioned_bridge,
            [('story', 7), ('retry', 7), ('reload', 1), ('story', 7), ('delayed', 9)])


def test_unseen_lower_story_is_not_a_duplicate(provisioned_bridge, monkeypatch):
    from vnflight.shim_transport import ShimTransportWindow
    original = ShimTransportWindow.check
    def old_floor(self, route, payload):
        reason = original(self, route, payload)
        if reason is None and payload.get('_source_seq', 1) <= self.positions.get('story', 0):
            return 'duplicate_shim_position'
        return reason
    with monkeypatch.context() as patch:
        patch.setattr(ShimTransportWindow, 'check', old_floor)
        with pytest.raises(AssertionError):
            test_generated_reload_and_lane_delivery.hypothesis.inner_test(
                provisioned_bridge, [('abandoned', 3)])


def test_replacement_requires_locally_known_predecessor(provisioned_bridge):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    old = bridge.clients[slot].fixture_shim_instance
    assert send(bridge, slot, old, 1, timeline_serial=7)[0] == 200
    before = bridge.manager.get(slot).get_state()['decision']
    for replaces in (None, 'unrelated', [], ['unrelated'], {'id': old}, [old] * 9):
        code, result, _ = claim(bridge, slot, 'stray', replaces)
        assert code == 409 and result['error'] == 'shim_predecessor_mismatch'
        assert bridge.manager.get(slot).get_state()['decision'] == before
    assert claim(bridge, slot, 'reload', old)[0] == 200
    # Successful claim with a lost reply: retry still names the old predecessor.
    assert claim(bridge, slot, 'reload', old)[0] == 200
    assert claim(bridge, slot, old, 'reload')[0] == 409
    assert send(bridge, slot, 'reload', 1, timeline_serial=0)[0] == 200


@pytest.mark.parametrize('intermediate_claimed', [False, True])
def test_reload_after_uncertain_intermediate_registration(provisioned_bridge, intermediate_claimed):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    old = bridge.clients[slot].fixture_shim_instance
    if intermediate_claimed:
        assert claim(bridge, slot, 'middle', old)[0] == 200
    # This lineage comes from local old-client objects, never from server state.
    assert claim(bridge, slot, 'latest', ['middle', old])[0] == 200
    assert send(bridge, slot, 'latest', 1)[0] == 200


def test_sequence_retention_is_bounded_and_expiry_is_not_success(provisioned_bridge, monkeypatch):
    from vnflight.shim_transport import ShimTransportWindow
    monkeypatch.setattr(ShimTransportWindow, 'RETENTION', 4)
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    instance = bridge.clients[slot].fixture_shim_instance
    for seq in (1, 2, 4, 5, 6):
        assert send(bridge, slot, instance, seq)[0] == 200
    assert send(bridge, slot, instance, 3)[0] == 200  # Late and still knowable.
    assert send(bridge, slot, instance, 3)[1]['status'] == 'ignored'
    code, result, _ = send(bridge, slot, instance, 1, route='reset')
    assert code == 409 and result['error'] == 'expired_shim_position'
    assert len(bridge.manager.get(slot)._shim_transport.committed['story']) <= 4


def test_an_expired_late_row_is_refused_not_acknowledged(provisioned_bridge, monkeypatch):
    # Past the retention window the bridge cannot tell a lost reply from a
    # row it never received: here position 1 never arrived. "ignored" would
    # tell the shim it is settled and the row would vanish; the refusal is
    # classed reject, so the shim records an explicit transcript gap.
    from vnflight.shim_schema import BRIDGE_ERROR_CLASSES
    from vnflight.shim_transport import ShimTransportWindow
    monkeypatch.setattr(ShimTransportWindow, 'RETENTION', 4)
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    instance = bridge.clients[slot].fixture_shim_instance
    for seq in range(2, 8):
        assert send(bridge, slot, instance, seq)[0] == 200
    for kind, extra in (('narration', {}), ('command_result', dict(command='rewind', nonce='late-1', success=True))):
        code, result, _ = send(bridge, slot, instance, 1, kind=kind, late_delivery='connection', **extra)
        assert code == 409 and result['error'] == 'expired_shim_position', (kind, result)
    assert BRIDGE_ERROR_CLASSES['expired_shim_position'] == 'reject'
    texts = [row.get('text') for row in bridge.manager.get(slot).get_state()['transcript']]
    assert 'row-1' not in texts
