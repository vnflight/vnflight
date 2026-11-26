"""An observation failure cannot revoke an acknowledged action in MCP."""
import json

import pytest

from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime  # noqa: F401
from vnflight import mcp


@pytest.mark.parametrize('state', ('applied', 'accepted'))
@pytest.mark.parametrize('failure', (
    dict(ok=False, _state_unavailable=True, error='Bridge state could not be read.'),
    dict(ok=False, _state_unavailable=True, reason='reservation_pending', http_status=409),
))
def test_followup_read_keeps_acknowledged_action_result(monkeypatch, state, failure):
    body = dict(ok=True, success=True, action_nonce='owned-action',
        transaction=dict(action_nonce='owned-action', transaction_state=state), wait=failure)
    captured = _capture_tool_arguments(monkeypatch, mcp, 'act', {'target': 'Owned'},
        before_calls=[('set_format', {'format': 'debug'})],
        on_dispatch=lambda *_: body, return_capture=True)
    envelope = captured['result']
    result = json.loads(envelope.content[0].text)
    assert envelope.isError is False, result
    assert result['action_outcome'] == ('pending' if state == 'accepted' else 'applied')
    assert result['action_nonce'] == 'owned-action'
    assert result['wait']['ok'] is False  # Keep the failed read visible.


@pytest.mark.parametrize('body', (
    dict(wait=dict(_state_unavailable=True, error='No action evidence.')),
    dict(transaction=dict(transaction_state='applied'), _state_unavailable=True),
    dict(transaction=dict(transaction_state='accepted'), _tool_error=True),
    dict(outcome_unconfirmed=True, wait=dict(_state_unavailable=True)),
    dict(transaction=dict(transaction_state='read_unavailable', http_status=503)),
))
def test_followup_rule_preserves_tool_failures_without_proof(monkeypatch, body):
    captured = _capture_tool_arguments(monkeypatch, mcp, 'act', {'target': 'Owned'},
        before_calls=[('set_format', {'format': 'debug'})],
        on_dispatch=lambda *_: body, return_capture=True)
    assert captured['name'] == 'act'
    assert captured['result'].isError is True
    public = json.loads(captured['result'].content[0].text)
    for key, value in body.items():
        if not key.startswith('_'):
            if isinstance(value, dict):
                value = {k: v for k, v in value.items() if not k.startswith('_')}
            assert public[key] == value
