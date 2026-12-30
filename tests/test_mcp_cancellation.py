"""Real cancellation notifications preserve outcomes and release observation lanes."""
from format_helpers import patch_text_interface
import json
import threading
import time

import anyio
import pytest

from credential_helpers import provision
from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge
from test_mcp_stdio_outcomes import mcp_peer
from vnflight.call_scope import cancellation_requested, run_cancellable
from vnflight.client import BridgeClient
from vnflight import format as vnflight_format
from test_mcp_capabilities import provisioned_mcp_runtime  # noqa: F401 (fixture)


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.mark.anyio
@pytest.mark.parametrize('interrupt_observation', [False, True])
async def test_cancellation_before_worker_dispatch_never_calls_the_mutation(monkeypatch, interrupt_observation):
    ready = anyio.Event()
    queued, retained, notified = [], [], []
    async def delayed_worker(callback, *, abandon_on_cancel):
        assert abandon_on_cancel is True
        queued.append(callback)
        ready.set()
        await anyio.sleep_forever()
    monkeypatch.setattr(anyio.to_thread, 'run_sync', delayed_worker)
    def mutation():
        pytest.fail('A cancelled queued mutation executed')
    async def run():
        await run_cancellable(mutation, retained.append,
            interrupt_observation=interrupt_observation,
            on_cancelled=lambda: notified.append('cancelled'))
    with anyio.fail_after(3):
        async with anyio.create_task_group() as group:
            group.start_soon(run)
            await ready.wait()
            group.cancel_scope.cancel()
    assert notified == ['cancelled'] and len(retained) == 1 and not cancellation_requested()
    # Even if a scheduler starts a queued worker late, it cannot dispatch again.
    result = queued[0]()
    assert result['reason'] == 'call_cancelled_before_dispatch' and result['not_applied'] is True
    assert retained == [result]


@pytest.mark.anyio
async def test_actual_capacity_wait_cancellation_retires_without_a_worker():
    limiter = anyio.to_thread.current_default_thread_limiter()
    previous = limiter.total_tokens
    retained, notified, dispatched = [], [], []
    limiter.total_tokens = 1
    try:
        async with limiter:
            async def queued():
                await run_cancellable(lambda: dispatched.append(True), retained.append,
                                      on_cancelled=lambda: notified.append(True))
            async with anyio.create_task_group() as group:
                group.start_soon(queued)
                with anyio.fail_after(3):
                    while limiter.statistics().tasks_waiting != 1:
                        await anyio.sleep(0)
                group.cancel_scope.cancel()
        assert notified == [True] and not dispatched
        assert len(retained) == 1
        assert retained[0]['not_applied'] is True
        assert retained[0]['reason'] == 'call_cancelled_before_dispatch'
        assert limiter.statistics().tasks_waiting == 0
    finally:
        limiter.total_tokens = previous


@pytest.mark.anyio
async def test_cancelled_worker_retains_result_once_and_stops_further_transport(monkeypatch):
    client = BridgeClient()
    entered, finished = threading.Event(), threading.Event()
    retained, sent = [], []
    notified = []
    monkeypatch.setattr(client, '_request_once',
                        lambda *a: sent.append(a) or (200, {'accepted': True}))
    def work():
        assert client._request('POST', client.bridge_url, {})[0] == 200
        entered.set()
        while not cancellation_requested():
            time.sleep(.005)
        code, result = client._request('POST', client.bridge_url, {})
        assert code == 0 and result['error'] == 'call_cancelled'
        assert 'not_applied' not in result
        finished.set()
        return {'accepted': True, 'command_nonce': 'original', 'outcome_unconfirmed': True}
    async with anyio.create_task_group() as group:
        def retain(result):
            assert notified == ['cancelled']
            retained.append(result)
        async def run():
            await run_cancellable(work, retain,
                                  on_cancelled=lambda: notified.append('cancelled'))
        group.start_soon(run)
        with anyio.fail_after(3):
            while not entered.is_set():
                await anyio.sleep(.005)
        group.cancel_scope.cancel()
    with anyio.fail_after(3):
        while not retained:
            await anyio.sleep(.005)
    assert finished.is_set() and len(sent) == 1
    assert retained == [{'accepted': True, 'command_nonce': 'original', 'outcome_unconfirmed': True}]
    assert not cancellation_requested()


@pytest.mark.anyio
async def test_cancelled_lifecycle_finishes_owned_work_and_retains_result():
    entered, release = threading.Event(), threading.Event()
    retained = []
    def work():
        entered.set()
        assert release.wait(3)
        assert not cancellation_requested()
        return {'ok': True, 'cleanup': 'confirmed'}
    async def run():
        await run_cancellable(work, retained.append, interrupt_observation=False)
    async with anyio.create_task_group() as group:
        group.start_soon(run)
        with anyio.fail_after(3):
            while not entered.is_set():
                await anyio.sleep(.005)
        group.cancel_scope.cancel()
    release.set()
    with anyio.fail_after(3):
        while not retained:
            await anyio.sleep(.005)
    assert retained == [{'ok': True, 'cleanup': 'confirmed'}]


def recovered(call, *, name='state', arguments=None):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        envelope, body = call(name, arguments or {})
        if 'recovered_cancelled_call' in body:
            assert body['requested_tool_was_run'] is False
            previous = body['recovered_cancelled_call']
            # The error flag is the recovered call's, in JSON as in text.
            assert body['requested_tool'] == name
            assert envelope['isError'] is previous['isError']
            # A JSON reply nests as its object, text as its string.
            return previous, previous['result']
        assert body.get('reason') in {'presentation_call_in_flight', 'cancelled_call_settling'}, body
        time.sleep(.01)
    raise AssertionError('Cancelled response was not retained\n' + ''.join(call.errors))


@pytest.mark.parametrize('failed_read_first', [False, True])
def test_stdio_unbound_state_reopens_admission_after_cancelled_observation(
        bridge, tmp_path, monkeypatch, failed_read_first):
    from vnflight.bridge import BridgeHandler
    peer = provision(bridge, 'owned-unbound-cancellation')
    entered, release = threading.Event(), threading.Event()
    original = BridgeHandler._authorized_GET
    mode = ['blocked']
    catalog = tmp_path / 'catalog'
    catalog.mkdir()
    (catalog / 'vnflight.json').write_text('{"games": {}}', encoding='utf-8')

    def observe(handler):
        if handler.server is bridge and handler._route == '/status':
            if mode[0] == 'blocked':
                entered.set()
                assert release.wait(6)
            elif mode[0] == 'unavailable':
                handler._respond_error(503, 'reservation_busy', 'Owned unavailable status')
                return
        return original(handler)

    with mcp_peer(peer, tmp_path / 'mcp', capabilities='play,lifecycle',
                  bound=False, games_dir=catalog) as call:
        call('set_format', {'format': 'json'})
        monkeypatch.setattr(BridgeHandler, '_authorized_GET', observe)
        identity = call.start('state', {})
        try:
            assert entered.wait(4)
            call.cancel(identity)
            assert 'cancel' in call.receive(identity)['error']['message'].lower()
            _, blocked = call('games', {})
            assert blocked['reason'] == 'cancelled_call_settling'
            assert blocked['requested_tool_was_run'] is False
        finally:
            release.set()
        previous, _ = recovered(call)
        assert previous['tool'] == 'state'
        if failed_read_first:
            mode[0] = 'unavailable'
            _, failed = call('state', {})
            assert failed.get('reason') != 'no_game_bound'
            # games only reads the catalog; a mutation stays refused.
            _, blocked = call('act', {'target': 'Go'})
            assert blocked['reason'] == 'cancelled_state_refresh_required'
        mode[0] = 'ready'
        _, state = call('state', {})
        assert state['reason'] == 'no_game_bound'
        _, games = call('games', {})
        assert games.get('reason') != 'cancelled_state_refresh_required'
        assert games.get('games') == [], games
        # An invalid configured game must reach ordinary launch validation,
        # without spawning a game or being trapped by the cancellation barrier.
        _, launch = call('launch', {'game_id': 'not-a-configured-game'})
        assert launch.get('reason') != 'cancelled_state_refresh_required'
        assert 'not-a-configured-game' in json.dumps(launch)


def test_stdio_cancelled_wait_preserves_story_before_next_act(bridge, tmp_path, monkeypatch):
    peer = provision(bridge, 'cancelled-owned-story')
    state = bridge.slots.get(peer.credential.binding.slot_id)
    state.push_event(dict(type='context', context='in_game'))
    with mcp_peer(peer, tmp_path / 'mcp') as call:
        call('set_format', {'format': 'json'})
        call('state', {})  # Bind before the new story is published.
        state.push_event(dict(type='narration', text='Owned story before cancellation.'))
        state.set_pending_request(dict(type='choice_request', id='owned-menu', choices=['Go', 'Stay']))
        entered, release = threading.Event(), threading.Event()
        original = state.get_state
        reads = []
        def blocked(*args, **kwargs):
            result = original(*args, **kwargs)
            reads.append(1)
            if len(reads) == 1:
                # A caller's wait first checks for a rewind hold to release
                # (a private read); cancel the wait's own read after it.
                return result
            entered.set()
            assert release.wait(6)
            return result
        monkeypatch.setattr(state, 'get_state', blocked)
        identity = call.start('wait', {'timeout': 30})
        assert entered.wait(4)
        call.cancel(identity)
        cancelled = call.receive(identity)
        assert 'cancel' in cancelled['error']['message'].lower()
        _, waiting = call('act', {'target': '2', 'wait': False})
        assert waiting['reason'] == 'cancelled_call_settling'
        assert waiting['requested_tool_was_run'] is False
        assert not state.pending_commands and not state._act_transactions
        release.set()
        previous, result = recovered(call, name='act', arguments={'target': '1', 'wait': False})
        assert previous['tool'] == 'wait'
        assert 'Owned story before cancellation.' in json.dumps(result)
        assert not state.pending_commands and not state._act_transactions
        # Plain wait can release a held game, so it needs the fresh read too.
        _, blocked_wait = call("wait", {"timeout": 1})
        assert blocked_wait["reason"] == "cancelled_state_refresh_required"
        assert blocked_wait["requested_tool_was_run"] is False
        # Retrieving a receipt is not a fresh state read. Several MCP requests
        # sent together must not let the second one act past the first reply.
        attempts = [call.start('act', {'target': str(i), 'wait': False}) for i in (1, 2)]
        for attempt in attempts:
            reply = call.receive(attempt)['result']
            body = json.loads(reply['content'][0]['text'])
            assert body['reason'] == 'cancelled_state_refresh_required'
            assert body['requested_tool_was_run'] is False
            assert body['action_outcome'] == 'refused'
        assert not state.pending_commands and not state._act_transactions
        monkeypatch.setattr(state, 'get_state', original)
        _, current = call('state', {})
        assert 'recovered_cancelled_call' not in current
        _, action = call('act', {'target': '1', 'wait': False})
        assert action.get('reason') != 'cancelled_state_refresh_required'
        assert len(state._act_transactions) == 1


def test_stdio_cancelled_command_can_observe_late_result_without_resubmitting(bridge, tmp_path):
    peer = CounterPeer(bridge)
    with mcp_peer(peer.client, tmp_path / 'mcp', capabilities='all') as call:
        call('set_format', {'format': 'json'})
        identity = call.start('command', {'name': 'owned_counter', 'args': {'amount': 1}})
        deadline = time.monotonic() + 4
        while not peer.state.pending_commands and time.monotonic() < deadline:
            time.sleep(.01)
        assert len(peer.state.pending_commands) == 1
        nonce = peer.state.pending_commands[0]['nonce']
        call.cancel(identity)
        assert 'cancel' in call.receive(identity)['error']['message'].lower()
        previous, result = recovered(call)
        assert previous['tool'] == 'command'
        assert result.get('command_nonce', result.get('nonce')) == nonce
        assert result['action_outcome'] in {'pending', 'unconfirmed'}
        assert result.get('mutation_may_have_applied') is not False
        assert peer.dispatch()
        _, final = call('command', {'name': 'owned_counter', 'command_nonce': nonce})
        assert final['owned_effect_count'] == 1
        assert peer.effects == [1] and not peer.state.pending_commands


@pytest.mark.parametrize('fmt', ['json', 'text', 'quiet'])
def test_stdio_cancelled_act_keeps_its_original_identity(bridge, tmp_path, fmt):
    peer = provision(bridge, 'cancelled-owned-act')
    state = bridge.slots.get(peer.credential.binding.slot_id)
    state.push_event(dict(type='context', context='in_game'))
    state.set_pending_request(dict(type='choice_request', id='owned-menu', choices=['Go', 'Stay']))
    with mcp_peer(peer, tmp_path / 'mcp') as call:
        call('set_format', {'format': 'json'})
        call('state', {})
        call.receive(call.start('set_format', {'format': fmt}))  # Text replies are not JSON.
        identity = call.start('act', {'target': '1'})
        deadline = time.monotonic() + 4
        while not state._act_transactions and time.monotonic() < deadline:
            time.sleep(.01)
        assert len(state._act_transactions) == 1
        nonce = next(iter(state._act_transactions))
        call.cancel(identity)
        assert 'cancel' in call.receive(identity)['error']['message'].lower()
        # The recovery envelope follows the session format; read it as JSON.
        # The recovered reply keeps the format it was rendered in.
        previous, result = recovered(call, name='act', arguments={'target': '2', 'format': 'json'})
        assert previous['tool'] == 'act'
        assert nonce in json.dumps(result)
        if fmt == 'json':
            assert result['action_outcome'] in {'pending', 'unconfirmed'}
            assert result.get('mutation_may_have_applied') is not False
            assert result['surface_current'] is False
            assert 'controls' not in result
        else:
            assert 'Recovered observation' in result
            # The recovery notice names the next step; the body only says it is old.
            assert 'state()' not in result
            assert 'CHOICE REQUIRED' not in result
            assert '1: Go' not in result and '2: Stay' not in result
        assert len(state._act_transactions) == 1


def test_stdio_cancelled_masked_input_retains_receipt_without_text(bridge, tmp_path):
    peer = provision(bridge, 'cancelled-owned-input')
    state = bridge.slots.get(peer.credential.binding.slot_id)
    state.set_pending_request(dict(type='input_request', id='owned-pin', prompt='PIN?', masked=True))
    secret = 'owned-secret-92041'
    with mcp_peer(peer, tmp_path / 'mcp') as call:
        call('set_format', {'format': 'json'})
        _, shown = call('state', {})
        assert shown['pending']['id'] == 'owned-pin'
        identity = call.start('input_text', {'text': secret, 'timeout': 30})
        deadline = time.monotonic() + 4
        while not state.pending_action and time.monotonic() < deadline:
            time.sleep(.01)
        assert state.pending_action
        call.cancel(identity)
        assert 'cancel' in call.receive(identity)['error']['message'].lower()
        previous, result = recovered(call)
        assert previous['tool'] == 'input_text'
        assert secret not in json.dumps(previous)
        assert result['request_id'] == 'owned-pin'
        assert result['action_outcome'] in {'pending', 'unconfirmed'}


def test_stdio_cancelled_screenshot_recovers_as_image_content(bridge, tmp_path, monkeypatch):
    import base64
    import struct
    import zlib
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"\0\x80\x80\x80")) + chunk(b"IEND", b""))
    image = base64.b64encode(png).decode()
    peer = provision(bridge, "cancelled-owned-screenshot")
    state = bridge.slots.get(peer.credential.binding.slot_id)
    state.push_event(dict(type="context", context="in_game"))
    entered, release, stop = threading.Event(), threading.Event(), threading.Event()
    original = state.get_screenshot_snapshot
    def blocked(capture_id=None):
        result = original(capture_id)
        if result.get("screenshot") and not entered.is_set():
            entered.set()
            assert release.wait(6)
        return result
    monkeypatch.setattr(state, "get_screenshot_snapshot", blocked)
    def serve():
        while not stop.wait(.01):
            command = state.consume_command()
            if command:
                assert command["name"] == "screenshot"
                state.push_event(dict(type="command_result", command="screenshot",
                                     nonce=command["nonce"], success=True))
                state.push_event(dict(type="screenshot", image=image,
                                     capture_id=command["args"]["capture_id"],
                                     _source_lane="screenshot"))
    worker = threading.Thread(target=serve)
    worker.start()
    try:
        with mcp_peer(peer, tmp_path / "mcp") as call:
            call("set_format", {"format": "json"})
            call("state", {})
            identity = call.start("screenshot", {})
            assert entered.wait(5)
            call.cancel(identity)
            assert "cancel" in call.receive(identity)["error"]["message"].lower()
            release.set()
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                envelope, body = call("state", {})
                if "recovered_cancelled_call" in body:
                    break
                assert body.get("reason") == "cancelled_call_settling", body
                time.sleep(.01)
            else:
                pytest.fail("Screenshot result never recovered")
            assert body["requested_tool_was_run"] is False
            assert image not in envelope["content"][0]["text"]
            assert envelope["content"][1] == dict(type="image", data=image, mimeType="image/png")
            assert body["recovered_cancelled_call"]["tool"] == "screenshot"
    finally:
        release.set()
        stop.set()
        worker.join(3)
        assert not worker.is_alive()


def test_cancelled_receipt_preserves_observed_rows_but_not_a_fabricated_empty_surface():
    from vnflight.mcp import _cancelled_public_result, _mcp_result_text
    original = dict(transaction_state='accepted', controls=[], input_controls=[],
                    wait=dict(controls=[], story=[dict(type='narration', text='Seen before interruption.')]))
    result = _cancelled_public_result(original)
    public = json.loads(_mcp_result_text('act', {}, result, 'debug'))
    assert public['surface_current'] is False
    assert 'controls' not in public and 'input_controls' not in public
    assert 'controls' not in public['wait'] and public['wait']['surface_current'] is False
    assert public['wait']['story'] == original['wait']['story']
    assert original['controls'] == [] and 'surface_current' not in original
    prior = _cancelled_public_result(dict(controls=[dict(label='A historical button')]))
    assert prior['controls'] == [dict(label='A historical button')]
    assert prior['surface_current'] is False
    # A presentation marker cannot turn missing execution evidence into success.
    for metadata in ({}, {"command_nonce": "unobserved"}, {"warning": "Interrupted"}):
        public = json.loads(_mcp_result_text('act', {}, _cancelled_public_result(metadata), 'json'))
        assert public["action_outcome"] == "unconfirmed"


@pytest.mark.parametrize('fmt', ['text', 'quiet'])
def test_cancelled_text_keeps_receipt_and_story_without_current_control_guidance(fmt, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from vnflight.mcp import _cancelled_public_result, _mcp_result_text
    original = dict(transaction_state='settled', success=True, resolved_as='choice',
        label='Go', presented_number=1, text='The gate opens.',
        pending='--- CHOICE REQUIRED ---\n1: Go\n2: Stay',
        buttons='3: Journal', brief='1: Go 2: Stay 3: Journal',
        status='Waiting for choice', _footer='Use act to choose.',
        pacing_guidance='Use advance()', input_guidance='Type your answer',
        screen_open=True, next_step='Press Confirm')
    result = _cancelled_public_result(original)
    shown = _mcp_result_text('act', {}, result, fmt)
    assert 'Selected 1: Go' in shown and shown.count('The gate opens.') == 1
    # The recovery notice carries the next step; the body only says it is old.
    assert 'Recovered observation' in shown and 'state()' not in shown
    for stale in ('CHOICE REQUIRED', '2: Stay', '3: Journal', 'Use act', 'Use advance',
                  'Type your answer', 'Press Confirm', 'Waiting for choice'):
        assert stale not in shown
    assert original['pending'].startswith('--- CHOICE')


@pytest.mark.parametrize("tool,arguments,allowed", [
    ("state", {}, True), ("wait", {"action_nonce": "known"}, True),
    ("wait", {}, False), ("wait", {"action_nonce": ""}, False),
    ("wait", {"action_nonce": " "}, False), ("wait", {"action_nonce": None}, False),
    ("transcript", {}, True), ("command", {"command_nonce": "known"}, True),
    ("act", {"action_nonce": "known"}, False),  # act may still submit it
    ("command", {}, False), ("command", {"command_nonce": None}, False),
    ("command", {"name": "act", "command_nonce": "known"}, False),
    ("command", {"command_nonce": ""}, False), ("load", {"slot": "checkpoint"}, False),
    ("launch", {"game_id": "owned"}, False), ("input_text", {"text": "new"}, False),
])
def test_cancelled_recovery_never_borrows_a_mutating_path(tool, arguments, allowed):
    from vnflight.mcp import _cancelled_recovery_observation
    assert _cancelled_recovery_observation(tool, arguments) is allowed


def test_lost_command_post_requires_fresh_state_before_a_possible_resubmit():
    from vnflight.mcp import _cancelled_recovery_observation
    arguments = dict(name="owned_counter", command_nonce="lost")
    assert not _cancelled_recovery_observation(
        "command", arguments, uncertain_commands={"lost": {"name": "owned_counter"}})
    assert _cancelled_recovery_observation(
        "command", dict(arguments, command_nonce="accepted"),
        uncertain_commands={"lost": {"name": "owned_counter"}})


def test_frontend_rechecks_admission_inside_the_presentation_lane(monkeypatch):
    from vnflight import handlers, presentation_lane
    ctx = handlers.HandlerContext(client=BridgeClient())
    called = []
    def guard():
        assert ctx._presentation_call_lock.locked()
        return dict(ok=False, execution_applied=False,
                    reason="cancelled_state_refresh_required", requested_tool_was_run=False)
    monkeypatch.setitem(handlers._HANDLERS, "act",
                        lambda *_: called.append(True) or dict(ok=True))
    monkeypatch.setattr(presentation_lane, "_flush_public_presentation_rows",
                        lambda *_: called.append("consumed-story"))
    result = handlers.handle_tool(ctx, "act", {"target": "1"}, admission_check=guard)
    assert result["requested_tool_was_run"] is False
    assert result["action_outcome"] == "refused"
    assert not called and not ctx._presentation_call_lock.locked()


def test_a_recovered_observation_keeps_its_consumed_status_lines():
    # The replay once dropped "status" whole, losing the
    # stat/inventory/[chose] lines it had consumed; only a bare state word
    # is live-surface noise.
    from vnflight.handlers import render_tool_result_text
    delivered = render_tool_result_text({"surface_current": False, "text": "She smiles.",
                                         "status": "(stats updated: coins: 5 (+1))",
                                         "_data": {"status": {"stats": [{"name": "coins", "delta": 1}]}}})
    assert "coins: 5 (+1)" in delivered and "Recovered observation" in delivered
    live = render_tool_result_text({"surface_current": False, "text": "She smiles.", "status": "Waiting for choice"})
    assert "Waiting for choice" not in live


@pytest.mark.parametrize('recover_format', ['text', 'quiet'])
def test_a_recovered_text_reply_keeps_each_picture_next_to_its_lines(
        monkeypatch, provisioned_mcp_runtime, recover_format):
    from contextlib import asynccontextmanager
    from mcp import types
    from mcp.server import Server, stdio
    from vnflight import call_scope, mcp
    original = types.CallToolResult(content=[
        types.TextContent(type='text', text='A: the lantern lights.'),
        types.ImageContent(type='image', data='YQ==', mimeType='image/png'),
        types.TextContent(type='text', text='B: the lantern breaks.'),
        types.ImageContent(type='image', data='Yg==', mimeType='image/png')])
    prepared = original.model_dump(mode='json', by_alias=True, exclude_none=True)
    result = {'ok': True, '_visual_observations': {'_prepared_reply': prepared}}
    replies = []

    @asynccontextmanager
    async def streams():
        yield None, None

    async def dispatch(server, *args):
        handler = server.request_handlers[types.CallToolRequest]
        for name, arguments in (('wait', {}), ('state', {'format': recover_format})):
            request = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
            replies.append((await handler(request)).root)

    async def completes_during_cancel(callback, retain, *, on_cancelled, **options):
        value = callback()
        on_cancelled()
        retain(value)
        return value

    monkeypatch.setattr(call_scope, 'run_cancellable', completes_during_cancel)
    monkeypatch.setattr(mcp, 'handle_tool', lambda *args, **kwargs: result)
    monkeypatch.setattr(mcp.BridgeClient, '_get', lambda *args, **kwargs: (503, {}))
    monkeypatch.setattr(stdio, 'stdio_server', streams)
    monkeypatch.setattr(Server, 'run', dispatch)
    mcp.run_server(bridge_url='http://127.0.0.1:9')

    ordinary, recovered = replies
    assert [block.type for block in ordinary.content] == ['text', 'image', 'text', 'image']
    # The notice (and the historical-result line) lead; then the recovered
    # blocks in their own order, each picture after its own lines.
    blocks = [(block.type, getattr(block, 'text', None) or getattr(block, 'data', None))
              for block in recovered.content]
    assert blocks[-4:] == [('text', 'A: the lantern lights.'), ('image', 'YQ=='),
                           ('text', 'B: the lantern breaks.'), ('image', 'Yg==')]
    assert all(kind == 'text' for kind, _ in blocks[:-4])
    assert 'Recovered result of wait():' in recovered.content[0].text



def _scripted_server(monkeypatch, calls, results, *, cancelled=(0,), capabilities=None, tools=None,
                     finish_before=None):
    """Run the stdio server over a call script; the calls at the given indexes
    are cancelled after their work finished (their reply is retained).
    With finish_before (a call position), the cancelled workers are still
    finishing until just before that call. results may take (ctx, name)."""
    from contextlib import asynccontextmanager
    from mcp import types
    from mcp.server import Server, stdio
    from vnflight import call_scope, mcp
    import inspect as _inspect
    replies, counter, unfinished = [], [0], []

    @asynccontextmanager
    async def streams():
        yield None, None

    async def dispatch(server, *args):
        handler = server.request_handlers[types.CallToolRequest]
        for position, (name, arguments) in enumerate(calls):
            if position == finish_before:
                while unfinished:
                    unfinished.pop(0)()
            request = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
            replies.append((await handler(request)).root)

    async def scripted(callback, retain, *, on_cancelled, **options):
        index = counter[0]
        counter[0] += 1
        value = callback()
        if index in cancelled:
            on_cancelled()
            if finish_before is None:
                retain(value)
            else:
                unfinished.append(lambda: retain(value))
        return value

    monkeypatch.setattr(call_scope, 'run_cancellable', scripted)
    takes_ctx = len(_inspect.signature(results).parameters) == 2

    def handle_tool(ctx, name, *a, admission_check=None, **k):
        # As the real handler: the in-worker admission check runs first.
        refused = admission_check() if admission_check is not None else None
        if refused is not None:
            return refused
        return results(ctx, name) if takes_ctx else results(name)
    monkeypatch.setattr(mcp, 'handle_tool', handle_tool)
    monkeypatch.setattr(mcp.BridgeClient, '_get', lambda *args, **kwargs: (503, {}))
    monkeypatch.setattr(stdio, 'stdio_server', streams)
    monkeypatch.setattr(Server, 'run', dispatch)
    mcp.run_server(bridge_url='http://127.0.0.1:9', capabilities=capabilities, tools=tools)
    return [json.loads(reply.content[0].text) for reply in replies]


def _stop_names_the_bound_game(ctx, name):
    receipt = {'game_launch_id': ctx.client.credential.binding.game_launch_id} if name == 'stop' else {}
    return {'ok': True, 'success': True, 'tool': name, **receipt}


def test_stop_after_a_cancelled_call_owes_no_further_state_read(monkeypatch, provisioned_mcp_runtime):
    calls = [('set_format', {'format': 'json'}), ('wait', {}), ('stop', {}),
             ('act', {'target': '1'}), ('act', {'target': '1'})]
    replies = _scripted_server(monkeypatch, calls, _stop_names_the_bound_game,
                               cancelled=(1,), capabilities='play,lifecycle')
    # The recovered reply is still delivered, once; the stop already replaced
    # what it described, so the next call runs.
    assert replies[3]['reason'] == 'cancelled_call_recovered'
    assert replies[4].get('reason') is None and replies[4]['tool'] == 'act', replies[4]


def test_recovered_reply_names_the_refresh_step_this_server_offers(monkeypatch, provisioned_mcp_runtime):
    calls = [('launch', {'game_id': 'owned', 'format': 'json'}),
             ('launch', {'game_id': 'owned', 'format': 'json'})]
    replies = _scripted_server(monkeypatch, calls, lambda name: {'ok': True, 'tool': name},
                               capabilities='lifecycle')
    recovered = replies[1]
    assert recovered['reason'] == 'cancelled_call_recovered'
    assert 'state' not in recovered['message'] and 'stop() the game' in recovered['message'], recovered


def test_recovered_reply_after_stop_owes_no_refresh(monkeypatch, provisioned_mcp_runtime):
    calls = [('set_format', {'format': 'json'}), ('wait', {}), ('stop', {}), ('act', {'target': '1'})]
    replies = _scripted_server(monkeypatch, calls, _stop_names_the_bound_game,
                               cancelled=(1,), capabilities='play,lifecycle')
    recovered = replies[3]
    assert recovered['reason'] == 'cancelled_call_recovered'
    assert recovered['message'].endswith('The new request was not run.'), recovered['message']


def test_lifecycle_only_refusal_names_a_tool_it_offers(monkeypatch, provisioned_mcp_runtime):
    calls = [('launch', {'game_id': 'owned', 'format': 'json'}),
             ('launch', {'game_id': 'owned', 'format': 'json'}),
             ('launch', {'game_id': 'owned', 'format': 'json'})]
    replies = _scripted_server(monkeypatch, calls, lambda name: {'ok': True, 'tool': name},
                               capabilities='lifecycle')
    assert replies[1]['reason'] == 'cancelled_call_recovered'
    refused = replies[2]
    assert refused['reason'] == 'cancelled_state_refresh_required'
    assert 'state()' not in json.dumps(refused) and 'stop()' in json.dumps(refused)


def test_recovered_pictured_json_reply_nests_its_object(monkeypatch, provisioned_mcp_runtime):
    from mcp import types
    original = types.CallToolResult(content=[
        types.TextContent(type='text', text=json.dumps({'surface_current': True, 'text': 'The gate opens.'})),
        types.ImageContent(type='image', data='YQ==', mimeType='image/png')])
    prepared = original.model_dump(mode='json', by_alias=True, exclude_none=True)
    calls = [('set_format', {'format': 'json'}), ('wait', {}), ('state', {})]
    replies = _scripted_server(
        monkeypatch, calls,
        lambda name: {'ok': True, '_visual_observations': {'_prepared_reply': prepared}}, cancelled=(1,))
    nested = replies[2]['recovered_cancelled_call']['result']
    assert isinstance(nested, dict), nested
    assert nested['surface_current'] is False and nested['text'] == 'The gate opens.'
    assert nested['recovered_notes'] == ['Historical result; its controls are not current.']


@pytest.mark.parametrize('fmt', ['text', 'quiet', 'json'])
def test_an_empty_brief_state_still_carries_its_controls(fmt):
    from test_handlers import MockClient
    from vnflight.handlers import HandlerContext, handle_state
    client = MockClient()
    client._state = {'context': {'context': 'in_game'}, 'status': 'playing', 'gameplay_seen': True,
                     'game_state': {'stats': {'_suppress_brief': True, 'hp': 3}}}
    ctx = HandlerContext(client=client)
    ctx.output_format = fmt
    assert 'controls' in handle_state(ctx, {})



def test_stop_while_a_cancelled_call_is_finishing_owes_no_state_read(monkeypatch, provisioned_mcp_runtime):
    calls = [('set_format', {'format': 'json'}), ('wait', {}), ('stop', {}),
             ('act', {'target': '1'}), ('act', {'target': '1'})]
    replies = _scripted_server(monkeypatch, calls, _stop_names_the_bound_game,
                               cancelled=(1,), capabilities='play,lifecycle', finish_before=3)
    assert replies[3]['reason'] == 'cancelled_call_recovered'
    assert replies[4].get('reason') is None and replies[4]['tool'] == 'act', replies[4]


def test_launch_runs_once_no_game_is_bound(monkeypatch, provisioned_mcp_runtime):
    def results(ctx, name):
        ctx.client.slot_prefix = ''  # The cancelled stop detached the game.
        return {'ok': True, 'success': True, 'tool': name}
    calls = [('stop', {'format': 'json'}), ('launch', {'game_id': 'owned', 'format': 'json'}),
             ('launch', {'game_id': 'owned', 'format': 'json'})]
    replies = _scripted_server(monkeypatch, calls, results, cancelled=(0,), capabilities='lifecycle', tools='games,launch,stop')
    assert replies[1]['reason'] == 'cancelled_call_recovered'
    assert replies[2].get('reason') is None and replies[2]['tool'] == 'launch', replies[2]


def test_refresh_advice_never_suggests_leaving_the_configured_bridge(monkeypatch, provisioned_mcp_runtime):
    calls = [('launch', {'game_id': 'owned', 'format': 'json'})] * 3
    replies = _scripted_server(monkeypatch, calls, lambda name: {'ok': True, 'tool': name},
                               capabilities='lifecycle', tools='games,launch,stop')
    assert replies[2]['reason'] == 'cancelled_state_refresh_required'
    assert 'bridge_connect' not in json.dumps(replies[2]) and 'stop()' in json.dumps(replies[2])


def test_a_relaunched_game_does_not_inherit_the_old_games_barrier(monkeypatch, provisioned_mcp_runtime):
    def results(ctx, name):
        ctx.client.slot_prefix = '' if name == 'stop' else '/slots/2'
        return {'ok': True, 'success': True, 'tool': name}
    calls = [('stop', {'format': 'json'}), ('launch', {'game_id': 'owned', 'format': 'json'}),
             ('launch', {'game_id': 'owned', 'format': 'json'}), ('act', {'target': 'Start', 'format': 'json'})]
    replies = _scripted_server(monkeypatch, calls, results, cancelled=(0,), capabilities='play,lifecycle')
    assert replies[1]['reason'] == 'cancelled_call_recovered'
    assert replies[2].get('reason') is None and replies[2]['tool'] == 'launch', replies[2]
    assert replies[3].get('reason') is None and replies[3]['tool'] == 'act', replies[3]


def test_launch_runs_after_the_bound_game_ended_on_its_own(monkeypatch, provisioned_mcp_runtime):
    def results(ctx, name):
        if name == 'wait':
            ctx.client.slot_prefix = '/slots/1'
            ctx.client.reservation_ended = True  # The game quit by itself.
        return {'ok': True, 'success': True, 'tool': name}
    calls = [('set_format', {'format': 'json'}), ('wait', {}),
             ('launch', {'game_id': 'owned'}), ('launch', {'game_id': 'owned'})]
    replies = _scripted_server(monkeypatch, calls, results, cancelled=(1,), capabilities='play,lifecycle')
    assert replies[2]['reason'] == 'cancelled_call_recovered'
    assert replies[3].get('reason') is None and replies[3]['tool'] == 'launch', replies[3]


def test_a_recovered_pictured_text_reply_shows_no_current_menu(monkeypatch, provisioned_mcp_runtime):
    from vnflight import call_scope
    from test_mcp_format_window import _mcp_calls
    from test_visual_history import PNG

    def handler(ctx, name, params, **kwargs):
        if name != 'wait':
            return {'ok': True}
        result = {'ok': True, 'text': 'The gate opens.',
                  'pending': '--- CHOICE REQUIRED ---\n1: Go\n2: Stay\nUse act to choose.'}
        page = {'visual_frames': [{'seq': 7, 'image': PNG, 'view_anchor': 'gate'}]}
        page['_prepared_reply'] = ctx.visual_reply_prepare(name, params, result, page)
        page['visual_frames'] = [{k: v for k, v in f.items() if k != 'image'} for f in page['visual_frames']]
        return dict(result, _visual_observations=page)

    async def completes_during_cancel(callback, retain, *, on_cancelled, **options):
        value = callback()
        on_cancelled()
        retain(value)
        return value

    monkeypatch.setattr(call_scope, 'run_cancellable', completes_during_cancel)
    ordinary, recovered = _mcp_calls(monkeypatch, [('wait', {}), ('state', {})], handler)
    live = '\n'.join(p.text for p in ordinary.content if p.type == 'text')
    assert '1: Go' in live  # the reply as prepared, before cancellation
    text = '\n'.join(p.text for p in recovered.content if p.type == 'text')
    assert 'The gate opens.' in text and 'not the current screen' in text, text
    assert '1: Go' not in text and 'CHOICE REQUIRED' not in text, text
    assert [p.data for p in recovered.content if p.type == 'image'] == [PNG]


@pytest.mark.parametrize("check", ["pictures", "next_step"])
def test_a_recovered_picture_reply_keeps_its_pictures_and_names_only_offered_tools(
        monkeypatch, provisioned_mcp_runtime, check):
    from vnflight import call_scope, mcp
    from test_mcp_format_window import _mcp_calls
    from test_visual_history import PNG
    server = mcp.run_server
    monkeypatch.setattr(mcp, "run_server",
                        lambda **kw: server(capabilities="play,lifecycle", tools="wait,stop", **kw))

    def handler(ctx, name, params, **kwargs):
        result = {"ok": True, "text": "The lights come on."}

        def prepare(budget):
            page = {"next_cursor": "e:2", "reply_bytes": budget, "visual_frames": [
                {"seq": n, "image": PNG, "before_story": True} for n in (1, 2)]}
            page["_prepared_reply"] = ctx.visual_reply_prepare(name, params, result, page)
            for frame in page["visual_frames"]:
                frame.pop("image", None)
            return page

        # The smallest reply budget that still carries both pictures.
        low, high = 1, 16000
        while low < high:
            middle = (low + high) // 2
            if len(prepare(middle)["visual_frames"]) == 2:
                high = middle
            else:
                low = middle + 1
        page = prepare(low)
        assert page["next_cursor"] == "e:2" and not page.get("deferred_frames")
        return dict(result, _visual_observations=page)

    async def cancel(callback, retain, *, on_cancelled, **options):
        value = callback()
        on_cancelled()
        retain(value)
        return value

    monkeypatch.setattr(call_scope, "run_cancellable", cancel)
    ordinary, recovered = _mcp_calls(monkeypatch, [("wait", {}), ("wait", {})], handler)

    def pictures(reply):
        return [part.data for part in reply.content if part.type == "image"]

    assert pictures(ordinary) == [PNG, PNG]
    if check == "pictures":
        # The reader's cursor moved past both: recovery must not drop one.
        assert pictures(recovered) == [PNG, PNG]
    else:
        text = "\n".join(part.text for part in recovered.content if part.type == "text")
        assert "state()" not in text and "stop()" in text, text


def test_cancelled_recovery_cannot_resubmit_a_lost_act_through_wait():
    from vnflight.mcp import _cancelled_recovery_observation
    lost = {"lost": {"name": "act"}}
    assert not _cancelled_recovery_observation(
        "wait", {"action_nonce": "lost"}, uncertain_actions=lost)
    assert _cancelled_recovery_observation(
        "wait", {"action_nonce": "observed"}, uncertain_actions=lost)


def test_retained_load_outside_command_cache_requires_refresh_before_redelivery():
    from vnflight.mcp import _cancelled_recovery_observation
    args = {"name": "load", "command_nonce": "lost"}
    pending = dict(nonce="lost", submission=dict(name="load", nonce="lost"), submission_unknown=True)
    assert not _cancelled_recovery_observation("command", args, pending_load=pending)
    pending.update(start_seq=2, submission_unknown=False)
    assert _cancelled_recovery_observation("command", args, pending_load=pending)
