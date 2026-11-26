"""Caller data cannot become the MCP server's policy or decision metadata."""
import pytest

from vnflight import mcp
from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime


def test_input_value_is_delivered(monkeypatch):
    arguments = {'text': 'private input value', '_prompt': 'private prompt'}
    received = _capture_tool_arguments(monkeypatch, mcp, 'input_text', arguments, capabilities='all')
    assert received['text'] == arguments['text']


@pytest.mark.parametrize('tool,public', [
    ('launch', {'game_id': 'fixture'}),
    ('act', {'target': 'Continue', 'wait': False}),
    ('state', {'format': 'json'}),
    ('save', {'slot': '1-1', 'overwrite': True}),
    ('command', {'name': 'inspect', 'args': {'_game_variable': 'value'}}),
])
def test_public_dispatch_drops_caller_private_policy_but_keeps_public_data(monkeypatch, tool, public):
    injected = {
        '_stop_existing': 'caller', '_expected_interaction': {'id': 'forged'},
        '_presentation': {'decision': 'forged'}, '_result_deadline': -1,
        '_transport_deadline': -1, '_response_deadline': -1,
        '_mcp_server_instance_id': 'caller', '_mcp_call_id': 'caller',
        '_mcp_original_target': 'other target', '_unknown_future_policy': 'caller',
    }
    supplied = dict(public, **injected)
    received = _capture_tool_arguments(monkeypatch, mcp, tool, supplied, capabilities='all')
    for key, value in public.items():
        assert received[key] == value
    for key, value in injected.items():
        assert key not in received or received[key] != value
    assert '_stop_existing' not in received  # This fixture uses a shared bridge.
    if tool == 'act':
        assert received['_mcp_original_target'] == public['target']
        assert received['_result_deadline'] > 0
    assert supplied == dict(public, **injected)


def test_server_private_launch_policy_is_added_after_public_normalization():
    public = mcp.normalize_tool_arguments({'game_id': 'fixture', '_stop_existing': False})
    assert mcp.apply_private_launch_policy('launch', public, shared_bridge=False)['_stop_existing'] is True
    assert '_stop_existing' not in mcp.apply_private_launch_policy('launch', public, shared_bridge=True)
