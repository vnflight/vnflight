"""MCP replies render in the format their call was composed in."""
from test_mcp_capabilities import provisioned_mcp_runtime  # noqa: F401


def _mcp_calls(monkeypatch, calls, handler):
    from contextlib import asynccontextmanager
    from mcp import types
    from mcp.server import Server, stdio
    from vnflight import mcp
    replies = []

    @asynccontextmanager
    async def streams():
        yield None, None

    async def dispatch(server, *args):
        call = server.request_handlers[types.CallToolRequest]
        for name, arguments in calls:
            request = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
            replies.append((await call(request)).root)

    monkeypatch.setattr(mcp, 'handle_tool', handler)
    monkeypatch.setattr(mcp.BridgeClient, '_get', lambda *args, **kwargs: (503, {}))
    monkeypatch.setattr(stdio, 'stdio_server', streams)
    monkeypatch.setattr(Server, 'run', dispatch)
    mcp.run_server(bridge_url='http://127.0.0.1:9')
    return replies


def test_a_format_change_during_a_call_does_not_change_that_calls_reply(monkeypatch, provisioned_mcp_runtime):
    import json
    composed = []

    def handler(ctx, name, params, **kwargs):
        if name != 'wait':
            return {'ok': True}
        composed.append(params.get('format', ctx.output_format))
        # A set_format completes after this handler left the lane and before
        # the reply is rendered.
        ctx.output_format = 'json'
        return {'ok': True, 'text': 'The gate opens.'}

    replies = _mcp_calls(monkeypatch, [('wait', {})], handler)
    text = replies[0].content[0].text
    assert composed == ['text']
    try:
        json.loads(text)
    except ValueError:
        pass
    else:
        raise AssertionError('rendered in the new format: ' + text)
    assert 'The gate opens.' in text

