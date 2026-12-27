"""Error meanings belong to producers, never to the HTTP status code."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_bridge_http import provisioned_bridge, _assign_slot
from test_story_server_errors import http_transport
from test_transport_recovery import shim_client
from vnflight.bridge import BridgeHandler
from vnflight.shim_schema import BRIDGE_ERROR_RULES, bridge_error_payload


def test_every_error_producer_declares_a_registered_reason():
    root = Path(__file__).parents[1]
    for filename in ('bridge.py', 'slot_manager.py', 'bridge_http.py', 'reservations.py'):
        tree = ast.parse((root / 'src' / 'vnflight' / filename).read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr == '_respond_error':
                assert len(node.args) == 3, (filename, node.lineno)
                reason = node.args[1]
                assert isinstance(reason, ast.Constant) and reason.value in BRIDGE_ERROR_RULES, node.lineno
            if isinstance(node.func, ast.Name) and node.func.id == 'ReservationError':
                reason = node.args[1]
                if isinstance(reason, ast.Constant):
                    assert reason.value in BRIDGE_ERROR_RULES, (filename, node.lineno, reason.value)


@pytest.mark.parametrize('reason', [None, 503, 'unregistered_reason'])
def test_missing_reason_cannot_silently_become_reject_or_fault(reason):
    with pytest.raises(ValueError, match='declared reason'):
        bridge_error_payload({'error': 'journal temporarily unavailable'}, reason)


@pytest.mark.parametrize('status', [400, 409, 500, 503])
@pytest.mark.parametrize('reason,kind,repairable', [
    ('transaction_storage_unavailable', 'retry', True),
    ('invalid_payload', 'reject', True),
    ('slot_closed', 'reject', False),
    ('bridge_fault', 'fault', True),
])
def test_response_boundary_and_shim_follow_declared_reason(shim_client, status, reason, kind, repairable):
    handler = SimpleNamespace(_buffer_response=True)
    BridgeHandler._respond_json(handler, {'error': 'owned condition'}, status, error_reason=reason)
    _, payload, returned_status = handler._credential_response
    assert returned_status == status
    assert payload['error_class'] == kind and payload['repairable'] == repairable
    http_transport(shim_client, lambda path, row: (status, payload))
    result = shim_client._post('/event', {'type': 'narration'})
    assert shim_client._delivery_result_kind(result) == {'retry': 'busy', 'reject': 'rejected', 'fault': 'server_error'}[kind]
    if kind == 'reject':
        assert result['repairable'] == repairable


def test_unknown_http_error_is_uncertain_not_definite_rejection(shim_client):
    http_transport(shim_client, lambda path, row: (400, {'error': 'unclassified proxy'}))
    result = shim_client._post('/event', {'type': 'narration'})
    assert result['reason'] == 'error_contract_missing'
    assert shim_client._delivery_result_kind(result) == 'server_error'


def test_real_http_transaction_journal_error_declares_retry(provisioned_bridge, monkeypatch):
    from vnflight.bridge import TransactionJournalError
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    def unavailable(*args, **kwargs):
        raise TransactionJournalError('owned unavailable storage')
    monkeypatch.setattr(fx.manager.get(slot), 'get_action_transaction', unavailable)
    status, body, _ = fx.get('/%s/transaction?action_nonce=owned' % slot)
    assert status == 503
    assert body['error_reason'] == 'transaction_storage_unavailable'
    assert body['error_class'] == 'retry'
