"""Advertised defaults through the MCP dispatcher and real gameplay handlers."""
import pytest
from types import SimpleNamespace

from vnflight import handlers, mcp
from test_handlers import MockClient, MockWaitResult
from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime


TOOLS = [tool for tool in mcp._TOOLS + mcp._DEBUG_TOOLS
         if any('default' in prop for prop in tool['parameters'].get('properties', {}).values())
         or tool['name'] == 'launch']


@pytest.mark.parametrize('tool', TOOLS, ids=lambda tool: tool['name'])
def test_schema_defaults_reach_real_handler_without_argument_refusal(monkeypatch, tmp_path, tool):
    params = {key: prop['default'] for key, prop in tool['parameters']['properties'].items()
              if 'default' in prop}
    params.update({key: {'source': 'Gem', 'target': 'Continue', 'value': 60, 'path': str(tmp_path), 'game_id': 'fixture'}[key]
                   for key in tool['parameters'].get('required', []) if key not in params})
    client = MockClient()
    client._screenshot = "aW1hZ2U="
    pending = dict(type='choice_request', id='choice', choices=['Continue', 'Wait'])
    client._pending = pending
    client._state = dict(pending_request=pending,
        decision={'timeline_serial': 1, 'request_id': 'choice'},
        game_state={'interactions': [dict(id=str(i), index=i, source='choice', type='choice', display_label=label)
                                    for i, label in enumerate(pending['choices'], 1)]})
    client._wait_result = MockWaitResult(pending=pending)
    if tool['name'] == 'adjust':
        from test_adjust_client import handler_context
        client = handler_context().client
        params['target'] = 'Power'
    elif tool['name'] == 'drag':
        from test_drag_client import context as drag_context
        client = drag_context().client
        params.update(source='Gem', target='Socket')
    client.is_up = lambda **kwargs: True
    client._get = lambda *args, **kwargs: (200, {'state': 'healthy'})
    client.bind_credential = lambda credential: None
    client.session_runtime = SimpleNamespace(refresh=lambda: None,
        client=lambda **kwargs: SimpleNamespace(credential=object()))
    from vnflight import act_binding_handlers, lifecycle_handlers
    monkeypatch.setattr(act_binding_handlers, '_load_config', lambda *_a, **_kw: {})
    monkeypatch.setattr(lifecycle_handlers, '_load_config', lambda *_a, **_kw: {})
    results = []
    def dispatch(ctx, name, arguments):
        ctx.client = client
        ctx.hooks.run_cli = lambda *args, **kwargs: {'ok': True, 'slot_id': 1}
        if name == 'drag':
            # Both endpoints must have been presented before the gesture.
            handlers.handle_tool(ctx, 'state', {'format': 'json'})
        result = handlers.handle_tool(ctx, name, arguments)
        results.append(result)
        return result
    _capture_tool_arguments(monkeypatch, mcp, tool['name'], params,
                            capabilities='all', on_dispatch=dispatch)
    assert len(results) == 1, results
    assert not results[0].get('error'), results[0]
    assert results[0].get('success', True) is not False, results[0]
