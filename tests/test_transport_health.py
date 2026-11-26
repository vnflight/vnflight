"""Error classes, lane outcomes and their public health contract."""
import threading
from types import SimpleNamespace as NS
import pytest

from test_bridge_http import provisioned_bridge, _assign_slot
from test_story_server_errors import http_transport
from test_transport_recovery import shim_client, eventually
from vnflight.bridge import GameState, BridgeHandler
from vnflight.handlers import _surface_transport_suspension, handle_recover_transport, render_tool_result_text
from vnflight.shim_schema import TRANSPORT_HEALTH, BRIDGE_ERROR_CLASSES, transport_health, bridge_error_payload


@pytest.mark.parametrize('status', [400, 404, 409, 422])
def test_rejected_gap_is_sent_once_then_receipts_drain_with_visible_loss(shim_client, status):
    game = GameState()
    def respond(path, row):
        if path == '/transport':
            return 200, game.transport_status(row)
        if row['type'] == 'narration':
            return 500, bridge_error_payload({'error': 'broken story handler'}, 'bridge_fault')
        if row['type'] == 'delivery_gap':
            return status, bridge_error_payload({'error': 'definite rejection'}, 'invalid_payload')
        return 200, {'ok': True}
    sent = http_transport(shim_client, respond)
    shim_client._queue_post('/event', dict(type='narration', text='lost'))
    shim_client._queue_post('/event', dict(type='command_result', nonce='after'))
    eventually(lambda: any(row.get('nonce') == 'after' for _, row in sent))
    eventually(lambda: not shim_client.has_pending_critical_events() and not shim_client._story_event_items)
    assert sum(row.get('type') == 'delivery_gap' for path,row in sent if path == '/event') == 1
    state = game.transport_status()
    assert state['state'] == 'healthy' and state['rejected_gap_count'] == 1
    out = {}
    _surface_transport_suspension(out, state)
    assert 'transcript may be incomplete' in render_tool_result_text(out)
    assert not transport_health(state)['blocks_commands']


def test_persistent_journal_retry_becomes_visible_and_recovers_without_manual_step(shim_client):
    game, repaired = GameState(), threading.Event()
    shim_client.DELIVERY_HEALTH_RETRY_SECONDS = .01
    shim_client.DELIVERY_HEALTH_DEGRADED_SECONDS = .05
    def respond(path,row):
        if path == '/transport': return 200, game.transport_status(row)
        if not repaired.is_set():
            return 503, bridge_error_payload({'error':'event_journal_unavailable'}, 'event_journal_unavailable')
        return 200, {'ok':True}
    sent = http_transport(shim_client, respond)
    shim_client._queue_post('/event', dict(type='narration',text='retained'))
    shim_client._queue_post('/event', dict(type='command_result',nonce='after'))
    eventually(lambda: game.transport_status()['state'] == 'degraded')
    assert transport_health(game.transport_status())['blocks_commands']
    repaired.set()
    eventually(lambda: not shim_client.has_pending_critical_events() and not shim_client._story_event_items)
    assert game.transport_status()['state'] == 'healthy'
    assert not any(row.get('type') == 'delivery_gap' for _,row in sent)
    assert any(row.get('nonce') == 'after' for _,row in sent)


@pytest.mark.parametrize('state', list(TRANSPORT_HEALTH))
def test_health_contract_reaches_admission_text_and_recovery(provisioned_bridge, state):
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    game = fx.manager.get(slot)
    report = dict(state=state, retryable=True)
    if state == 'suspended': report['suspension_id'] = 'owned'
    game.transport_status(report)
    policy = transport_health(report)
    if policy['blocks_commands']:
        for route in ('act','command'):
            status, body, _ = fx.post('/%s/%s' % (slot,route), {})
            assert status == 409 and body['reason'] == 'shim_transport_' + state
    out = {}
    _surface_transport_suspension(out, report)
    assert ('transport' in out) == policy['visible']
    if policy['visible']: assert policy['message'] in render_tool_result_text(out)
    posted = []
    client = NS(_get=lambda *a,**k: (200, report),
                _post=lambda *a,**k: (posted.append(a) or (200, {'accepted':True})))
    result = handle_recover_transport(NS(client=client), {'retry':True})
    assert bool(posted) == (policy['recovery'] == 'manual')
    if not posted: assert result['message'] == policy['message']


def test_bridge_journal_health_is_visible_even_before_shim_report(monkeypatch, capsys):
    messages = []
    monkeypatch.setattr('vnflight.bridge.diagnostic', lambda *args, **kw: messages.append(str(args)))
    game = GameState()
    game._note_journal_failure()
    game._note_journal_failure()
    assert sum('Journal unavailable' in message for message in messages) == 1
    assert game.transport_status()['state'] == 'retrying'
    game._journal_attempt['_failure_started'] -= 11
    assert game.transport_status()['state'] == 'degraded'
    game.transport_status({'state':'healthy'})
    assert game.transport_status()['state'] == 'degraded'
    game._note_journal_attempt(True)
    assert game.transport_status()['state'] == 'healthy'


@pytest.mark.parametrize('code,body,expected', [
    ('event_journal_unavailable', {'error':'event_journal_unavailable'}, 'retry'),
    ('reservation_busy', {'error':'reservation_busy'}, 'retry'),
    ('bridge_fault', {'error':'unknown exception'}, 'fault'),
    ('invalid_payload', {'error':'invalid payload'}, 'reject'),
    ('shim_protocol_mismatch', {'error':'shim_protocol_mismatch'}, 'reject'),
])
def test_bridge_owns_error_classification(code, body, expected):
    result = bridge_error_payload(body, code)
    assert result['error_class'] == expected and result['error'] == body['error']


@pytest.mark.parametrize('code', [400,401,403,404,409,410,422,500,502,503])
def test_every_json_error_is_classified_before_buffering(code):
    handler = NS(_buffer_response=True)
    BridgeHandler._respond_json(handler, {'error':'owned failure'}, status=code, error_reason='bridge_fault')
    kind, body, status = handler._credential_response
    assert kind == 'json' and status == code
    assert body['error_class'] == BRIDGE_ERROR_CLASSES[body['error_reason']]


def test_state_and_expiry_read_health_under_existing_lock():
    game = GameState()
    game.transport_status({'state':'degraded'})
    assert game.get_state()['transport']['state'] == 'degraded'
    with game._lock:
        assert game._expire_stale_transactions_locked() == []
