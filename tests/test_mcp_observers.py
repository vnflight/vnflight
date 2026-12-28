"""run_server observers watch tool calls and may interrupt wait, nothing else."""
from format_helpers import patch_text_interface
import json
import sys
from types import ModuleType, SimpleNamespace

import anyio
import pytest

from vnflight import mcp
from test_mcp_capabilities import provisioned_mcp_runtime  # noqa: F401 (autouse fixture)


@pytest.fixture(autouse=True)
def _restore_text_interface(monkeypatch):
    # run_server marks the process as MCP; later CLI-wording tests must not see it.
    from vnflight import format as vnflight_format
    patch_text_interface(monkeypatch, list(vnflight_format._TEXT_INTERFACE))


def _fake_sdk(monkeypatch, calls):
    """Install a fake MCP SDK whose server.run drives the given tool calls."""
    capture = {}

    class Server:
        def __init__(self, **info):
            pass
        def list_tools(self):
            return lambda fn: fn
        def call_tool(self):
            def register(fn):
                capture['call_tool'] = fn
                return fn
            return register
        def create_initialization_options(self):
            return {}
        async def run(self, *args):
            tool = capture['call_tool']
            with anyio.fail_after(5):
                capture['responses'] = [await tool(name, dict(arguments)) for name, arguments in calls]

    class Stdio:
        async def __aenter__(self):
            return object(), object()
        async def __aexit__(self, *args):
            return False

    server_module, stdio_module = ModuleType('mcp.server'), ModuleType('mcp.server.stdio')
    server_module.Server = Server
    stdio_module.stdio_server = Stdio
    types_module = ModuleType('mcp.types')
    types_module.TextContent = types_module.ImageContent = types_module.Tool = SimpleNamespace
    types_module.CallToolResult = SimpleNamespace
    for name, module in [('mcp.server', server_module), ('mcp.server.stdio', stdio_module),
                         ('mcp.types', types_module)]:
        monkeypatch.setitem(sys.modules, name, module)
    return capture


def _fake_handler(monkeypatch, contexts):
    def handle(ctx, name, arguments, *, admission_check=None):
        contexts.append(ctx)
        return {'ok': True, 'success': True, 'resolved_as': 'button', 'label': 'Continue'}
    monkeypatch.setattr(mcp, 'handle_tool', handle)


def test_observers_see_public_arguments_and_results_and_cannot_fail_a_call(monkeypatch):
    capture = _fake_sdk(monkeypatch, [
        ('state', {'format': 'json', '_private_test': 'NEVER_OBSERVED'}),
        ('act', {'target': 'Continue', 'wait': False}),
    ])
    contexts = []
    _fake_handler(monkeypatch, contexts)
    seen, closed = [], []

    class Broken:
        def on_tool_result(self, name, arguments, result):
            raise RuntimeError('observer bug')
        def close(self):
            raise RuntimeError('close bug')

    class Recorder:
        def on_tool_result(self, name, arguments, result):
            seen.append((name, dict(arguments), dict(result)))
        def close(self):
            closed.append(True)

    mcp.run_server(bridge_url='http://127.0.0.1:9', observers=[Broken(), Recorder()])

    assert [row[0] for row in seen] == ['state', 'act']
    assert seen[0][1] == {'format': 'json'}
    assert seen[1][1] == {'target': 'Continue', 'wait': False}
    assert 'NEVER_OBSERVED' not in json.dumps(seen)
    assert '_response_deadline' not in json.dumps(seen)
    assert seen[1][2]['resolved_as'] == 'button'
    assert closed == [True]
    first, second = capture['responses']
    assert json.loads(first.content[0].text)['ok'] is True
    assert 'Action outcome: applied.' in second.content[0].text
    assert first.isError is second.isError is False
    # Neither observer asked to interrupt wait, so wait keeps its default.
    assert contexts[0].hooks.on_event is None


def test_should_interrupt_wait_becomes_the_wait_interrupt(monkeypatch):
    _fake_sdk(monkeypatch, [('state', {})])
    contexts = []
    _fake_handler(monkeypatch, contexts)
    pending = []

    class Mailbox:
        def should_interrupt_wait(self):
            return bool(pending)

    class Broken:
        def should_interrupt_wait(self):
            raise OSError('mailbox unavailable')

    mcp.run_server(bridge_url='http://127.0.0.1:9', observers=[Broken(), Mailbox()])

    on_event = contexts[0].hooks.on_event
    assert on_event([]) is None
    pending.append('operator message')
    assert on_event([]) is True
    assert on_event([{'type': 'say'}]) is True


def test_mcp_main_passes_observers_and_rejects_unknown_flags(monkeypatch):
    captured = {}
    monkeypatch.setattr(mcp, 'run_server', lambda **kwargs: captured.update(kwargs))
    observer = object()
    assert mcp.mcp_main(['--bridge', 'http://127.0.0.1:8385'], observers=[observer]) == 0
    assert captured['observers'] == [observer]
    assert mcp.mcp_main(['--bridge', 'http://127.0.0.1:8385']) == 0
    assert captured['observers'] is None
    for flag in (['--relay', 'http://127.0.0.1:9500'], ['--relay-agent', 'x']):
        with pytest.raises(SystemExit):
            mcp.mcp_main(['--bridge', 'http://127.0.0.1:8385'] + flag)


def _observe(monkeypatch, calls, handler=None, **server_options):
    capture = _fake_sdk(monkeypatch, calls)
    if handler is None:
        _fake_handler(monkeypatch, [])
    else:
        monkeypatch.setattr(mcp, 'handle_tool', handler)
    seen = []
    observer = SimpleNamespace(on_tool_result=lambda name, arguments, result: seen.append(
        (name, dict(arguments), result)))
    mcp.run_server(bridge_url='http://127.0.0.1:9', observers=[observer], **server_options)
    return seen, capture['responses']


def test_observers_see_every_completed_call_once(monkeypatch):
    # Success through the dispatch, an early-return success (set_format), an
    # argument refusal before dispatch, and refusals inside set_format.
    seen, responses = _observe(monkeypatch, [
        ('state', {}),
        ('set_format', {'format': 'text'}),
        ('act', {'target': 'Continue', 'timeout': 1}),
        ('set_format', {'anomalies': 'loud'}),
        ('state', {'format': 'nonsense'}),
    ])
    assert [reply.isError for reply in responses] == [False, False, True, True, True]
    assert [name for name, _, _ in seen] == ['state', 'set_format', 'act', 'set_format', 'state']
    assert seen[1][1] == {'format': 'text'} and seen[1][2]['ok'] is True
    assert seen[2][1] == {'target': 'Continue', 'timeout': 1}
    assert seen[2][2]['reason'] == 'invalid_argument'
    assert seen[3][2]['reason'] == 'invalid_argument'
    assert seen[4][1] == {'format': 'nonsense'}


def test_observers_see_bridge_connect(monkeypatch):
    monkeypatch.setattr(mcp, 'run_presentation_transition',
                        lambda ctx, fn, **kwargs: {'ok': True, 'connected': 'fake'})
    seen, responses = _observe(monkeypatch, [('bridge_connect', {})], capabilities='lifecycle')
    assert [name for name, _, _ in seen] == ['bridge_connect']
    assert seen[0][2] == {'ok': True, 'connected': 'fake'}
    assert responses[0].isError is False


def test_observers_see_handler_exceptions_as_error_results(monkeypatch):
    def broken(ctx, name, arguments, *, admission_check=None):
        raise RuntimeError('handler bug')
    seen, responses = _observe(monkeypatch, [('state', {})], handler=broken)
    assert seen == [('state', {}, {'error': 'handler bug', '_tool_error': True})]
    assert responses[0].isError is True


def test_observers_see_argument_errors_and_calls_that_raise_past_the_handler(monkeypatch):
    failures = [ValueError('bad arguments'), RuntimeError('normalizer bug')]
    def normalize(arguments):
        raise failures.pop(0)
    monkeypatch.setattr(mcp, 'normalize_tool_arguments', normalize)
    capture = _fake_sdk(monkeypatch, [])
    _fake_handler(monkeypatch, [])
    seen = []
    observer = SimpleNamespace(on_tool_result=lambda name, arguments, result: seen.append((name, result)))
    mcp.run_server(bridge_url='http://127.0.0.1:9', observers=[observer])
    # An argument error is a reply; any other exception is the SDK's to
    # render, and the observer still hears about it.
    assert anyio.run(capture['call_tool'], 'state', {'x': 1}).isError is True
    with pytest.raises(RuntimeError):
        anyio.run(capture['call_tool'], 'state', {'x': 1})
    assert seen == [('state', {'error': 'bad arguments', '_tool_error': True}),
                    ('state', {'error': 'normalizer bug', '_tool_error': True})]


def _drive_real_sdk(monkeypatch, calls, observers):
    """Run the real SDK's registered CallToolRequest handler (schema validation included)."""
    from contextlib import asynccontextmanager
    from mcp import types
    from mcp.server import Server, stdio
    replies = []

    @asynccontextmanager
    async def streams():
        yield None, None

    async def drive(server, *args):
        handle = server.request_handlers[types.CallToolRequest]
        for name, arguments in calls:
            request = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
            replies.append((await handle(request)).root)

    monkeypatch.setattr(stdio, 'stdio_server', streams)
    monkeypatch.setattr(Server, 'run', drive)
    mcp.run_server(bridge_url='http://127.0.0.1:9', observers=observers)
    return replies


def test_sdk_schema_refusals_reach_observers_once_with_the_sdk_reply(monkeypatch):
    pytest.importorskip('mcp.server.lowlevel')
    _fake_handler(monkeypatch, [])
    seen = []
    observer = SimpleNamespace(on_tool_result=lambda name, arguments, result: seen.append(
        (name, dict(arguments), result)))
    replies = _drive_real_sdk(monkeypatch, [
        ('set_format', {'format': 'text'}),
        ('act', {}),
        ('act', {'target': 'Continue', 'wait': False}),
    ], [observer])
    assert [reply.isError for reply in replies] == [False, True, False]
    # The client still gets the SDK's own refusal text.
    assert replies[1].content[0].text.startswith('Input validation error:')
    assert 'required property' in replies[1].content[0].text
    assert [name for name, _, _ in seen] == ['set_format', 'act', 'act']
    assert seen[1][1] == {} and seen[1][2]['isError'] is True
    assert seen[1][2]['content'][0]['text'] == replies[1].content[0].text
    assert seen[2][2]['resolved_as'] == 'button'


def test_a_raising_observer_lookup_changes_neither_the_reply_nor_later_observers(monkeypatch):
    pytest.importorskip('mcp.server.lowlevel')
    _fake_handler(monkeypatch, [])
    seen = []

    class Broken:
        @property
        def on_tool_result(self):
            raise RuntimeError('result listener unavailable')

        def __getattr__(self, name):  # should_interrupt_wait, close
            raise RuntimeError('no ' + name)

    good = SimpleNamespace(on_tool_result=lambda name, arguments, result: seen.append(name))
    replies = _drive_real_sdk(monkeypatch, [('act', {'target': 'Continue', 'wait': False}), ('act', {})],
                              [Broken(), good])
    assert [reply.isError for reply in replies] == [False, True]
    assert 'result listener unavailable' not in replies[0].content[0].text
    assert seen == ['act', 'act']


def test_falsy_or_unbooleanable_callbacks_are_still_called(monkeypatch):
    pytest.importorskip('mcp.server.lowlevel')
    _fake_handler(monkeypatch, [])

    class Recorder(list):  # empty, so falsy, until its first event
        def __call__(self, *args):
            self.append(args[0])

    class NoTruth:
        def __init__(self):
            self.calls = 0
        def __bool__(self):
            raise ValueError('callback truth test')
        def __call__(self, *args):
            self.calls += 1
            return False

    results, interrupts, closes = Recorder(), NoTruth(), NoTruth()
    good = []
    observers = [SimpleNamespace(on_tool_result=results, should_interrupt_wait=interrupts, close=closes),
                 SimpleNamespace(on_tool_result=NoTruth()),
                 SimpleNamespace(on_tool_result=lambda name, arguments, result: good.append(name))]
    contexts = []
    monkeypatch.setattr(mcp, 'handle_tool', lambda ctx, name, arguments, **options: (
        contexts.append(ctx), {'ok': True, 'success': True, 'resolved_as': 'button', 'label': 'Continue'})[1])
    replies = _drive_real_sdk(monkeypatch, [('act', {'target': 'Continue', 'wait': False})], observers)
    assert [reply.isError for reply in replies] == [False]
    assert results == ['act'] and good == ['act']
    assert closes.calls == 1
    assert contexts[0].hooks.on_event([]) is None
    assert interrupts.calls == 1


def test_observers_never_see_typed_text(monkeypatch):
    seen, responses = _observe(monkeypatch, [('input_text', {'text': 'hunter2', 'wait': False})],
                               handler=lambda ctx, name, arguments, **options: {
                                   'ok': True, 'success': True, 'masked': True, 'value': 'hunter2'})
    assert [name for name, _, _ in seen] == ['input_text']
    assert seen[0][1]['text'] == '[redacted: 7 characters]'
    assert 'hunter2' not in json.dumps(seen)


def test_a_cancelled_call_is_reported_once_and_its_late_result_never_under_another_name(monkeypatch):
    pytest.importorskip('mcp.server.lowlevel')
    from contextlib import asynccontextmanager
    from mcp import types
    from mcp.server import Server, stdio
    from vnflight import call_scope
    original = call_scope.run_cancellable
    replies, seen = [], []

    async def finishes_after_cancel(callback, retain, *, on_cancelled, **options):
        # The client cancels; the worker still finishes and is retained.
        on_cancelled()
        retain(callback())
        await anyio.sleep_forever()

    @asynccontextmanager
    async def streams():
        yield None, None

    async def drive(server, *args):
        handle = server.request_handlers[types.CallToolRequest]
        def request(name):
            return types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments={}))
        with anyio.move_on_after(0.5):   # the client's cancellation
            await handle(request('games'))
        monkeypatch.setattr(call_scope, 'run_cancellable', original)
        replies.append((await handle(request('state'))).root)

    monkeypatch.setattr(stdio, 'stdio_server', streams)
    monkeypatch.setattr(Server, 'run', drive)
    monkeypatch.setattr(call_scope, 'run_cancellable', finishes_after_cancel)
    monkeypatch.setattr(mcp, 'handle_tool', lambda ctx, name, arguments, **options: {
        'ok': True, 'success': True, 'text': 'LATE GAMES LIST'})
    observer = SimpleNamespace(on_tool_result=lambda name, arguments, result: seen.append((name, result)))
    mcp.run_server(bridge_url='http://127.0.0.1:9', observers=[observer], capabilities='all')

    assert 'Recovered result of games()' in replies[0].content[0].text
    assert [name for name, _ in seen] == ['games', 'state']
    assert seen[0][1]['cancelled'] is True
    assert seen[1][1]['requested_tool_was_run'] is False and seen[1][1]['recovered_tool'] == 'games'
    assert 'LATE GAMES LIST' not in json.dumps(seen)


@pytest.mark.parametrize('text', [['sample-typed-value'], {'v': 'sample-typed-value'}, 'sample-typed-value'])
def test_sdk_refused_input_text_never_reaches_observers(monkeypatch, text):
    pytest.importorskip('mcp.server.lowlevel')
    _fake_handler(monkeypatch, [])
    seen = []
    observer = SimpleNamespace(on_tool_result=lambda name, arguments, result: seen.append((arguments, result)))
    # An unknown extra field keeps the string case a schema refusal too.
    arguments = {'text': text} if not isinstance(text, str) else {'text': text, 'wait': 'not-a-bool'}
    replies = _drive_real_sdk(monkeypatch, [('input_text', arguments)], [observer])
    assert replies[0].isError and replies[0].content[0].text.startswith('Input validation error')
    assert len(seen) == 1
    assert 'sample-typed-value' not in json.dumps(seen)


@pytest.mark.parametrize('arguments', [
    {'value': 'sample-typed-value'},
    {'input': 'sample-typed-value', 'wait': False},
    {'text': 'ok', 'password': 'sample-typed-value', 'wait': 'sample-typed-value'},
    {'Text': 'sample-typed-value'},
])
def test_input_text_observers_see_only_known_non_secret_arguments(monkeypatch, arguments):
    pytest.importorskip('mcp.server.lowlevel')
    _fake_handler(monkeypatch, [])
    seen = []
    observer = SimpleNamespace(on_tool_result=lambda name, args, result: seen.append((dict(args), result)))
    replies = _drive_real_sdk(monkeypatch, [('input_text', arguments)], [observer])
    assert replies[0].isError          # the SDK's refusal, unchanged for the client
    assert len(seen) == 1 and 'sample-typed-value' not in json.dumps(seen)


def test_input_text_extra_arguments_are_redacted_on_the_handler_path(monkeypatch):
    seen, responses = _observe(monkeypatch, [
        ('input_text', {'text': 'hunter2', 'password': 'hunter2', 'wait': False, 'request_id': 'r1'})],
        handler=lambda ctx, name, arguments, **options: {'ok': True, 'success': True})
    assert seen[0][1] == {'text': '[redacted: 7 characters]', 'password': '[redacted]',
                          'wait': False, 'request_id': 'r1'}


@pytest.mark.parametrize('field', ['wait', 'timeout', 'request_id', 'format'])
def test_input_text_metadata_of_the_wrong_type_is_redacted(monkeypatch, field):
    pytest.importorskip('mcp.server.lowlevel')
    _fake_handler(monkeypatch, [])
    seen = []
    observer = SimpleNamespace(on_tool_result=lambda name, args, result: seen.append((dict(args), result)))
    replies = _drive_real_sdk(monkeypatch, [('input_text', {'text': 'ok', field: ['sample-typed-value']})],
                              [observer])
    assert replies[0].isError and len(seen) == 1
    assert seen[0][0][field] == '[redacted]' and 'sample-typed-value' not in json.dumps(seen)


def test_input_text_valid_metadata_stays_visible_and_odd_ids_are_redacted(monkeypatch):
    seen, _ = _observe(monkeypatch, [
        ('input_text', {'text': 'ok', 'wait': True, 'timeout': 5, 'request_id': 'r-1', 'format': 'json'}),
        ('input_text', {'text': 'ok', 'request_id': 'sample typed value', 'timeout': True})],
        handler=lambda ctx, name, arguments, **options: {'ok': True, 'success': True})
    assert seen[0][1] == {'text': '[redacted: 2 characters]', 'wait': True, 'timeout': 5,
                          'request_id': 'r-1', 'format': 'json'}
    assert seen[1][1] == {'text': '[redacted: 2 characters]', 'request_id': '[redacted]', 'timeout': '[redacted]'}
