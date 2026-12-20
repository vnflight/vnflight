# A later read cannot revoke execution or reorder unread story.
import copy
import http.client
import threading
import time
from types import SimpleNamespace
import pytest
from credential_helpers import provision
from test_input_retirement_http import bridge
from vnflight import bridge as bridge_module, client as client_module, handlers
from vnflight.action_outcome import action_outcome, action_recovery
from vnflight import format as vnflight_format

def make_hub(bridge, name):
    client = provision(bridge, name)
    game = bridge.slots.get(client.credential.binding.slot_id)
    rows = [dict(id=label.lower(), source='button', type='shop', display_label=label, label=label, screen='hub', enabled=True) for label in ('Tavern', 'Market')]
    game.push_event(dict(type='context', context='in_game'))
    game.push_event(dict(type='game_state', interactions=rows, screen_buttons=rows, screen_texts=['Gold: 5']))
    return (client, game, rows, handlers.HandlerContext(client))

def peer_act(ctx, game, rows, *, successor=False):
    stopped = threading.Event()
    sent, failures = ([], [])

    def worker():
        try:
            end = time.monotonic() + 10
            while time.monotonic() < end and (not stopped.wait(0.01)):
                command = game.consume_command()
                if command is None:
                    continue
                sent.append(command)
                game.push_event(dict(type='command_result', command='act', nonce=command['nonce'], success=True, resolved_as='button', interaction_type='shop', screen='hub', label='Tavern'))
                game.push_event(dict(type='notification', text='NEW: The purchase is complete.'))
                after_rows = list(reversed(rows)) if successor else rows
                game.push_event(dict(type='game_state', interactions=after_rows, screen_buttons=after_rows, screen_texts=['Gold: 4']))
                return
        except BaseException as exc:
            failures.append(str(exc))
    thread = threading.Thread(target=worker)
    thread.start()
    try:
        result = handlers.handle_tool(ctx, 'act', dict(target='1', wait=True, timeout=3))
    finally:
        stopped.set()
        thread.join(3)
    assert not thread.is_alive() and (not failures)
    return (result, sent)

@pytest.mark.parametrize('receipt_state', ['applied', 'settled'])
def test_public_act_preserves_known_receipt_on_disconnect(bridge, monkeypatch, receipt_state):
    client, game, rows, ctx = make_hub(bridge, 'owned-review-disconnect')
    handlers.handle_tool(ctx, 'state', {})
    original = client._get
    known = []
    failed_reads = []
    connect = http.client.HTTPConnection.connect

    def connect_fault(connection):
        if known and connection.port == bridge.server_port:
            failed_reads.append([connection.host, connection.port])
            raise ConnectionRefusedError('owned connection refusal after receipt')
        return connect(connection)
    monkeypatch.setattr(http.client.HTTPConnection, 'connect', connect_fault)

    def get(path, *args, **kwargs):
        answer = original(path, *args, **kwargs)
        tx = (answer[1] or {}).get('transaction', {}) if isinstance(answer[1], dict) else {}
        if path == '/transaction' and answer[0] == 200 and (tx.get('transaction_state') == receipt_state):
            known.append(copy.deepcopy(tx))
        return answer
    monkeypatch.setattr(client, '_get', get)
    result, sent = peer_act(ctx, game, rows, successor=receipt_state == 'settled')
    assert known and failed_reads
    assert len(sent) == 1
    assert action_outcome(result) == 'applied', result

def test_pre_action_ambient_text_precedes_action_output(bridge):
    client, game, rows, ctx = make_hub(bridge, 'owned-review-text-order')
    handlers.handle_tool(ctx, 'wait', dict(timeout=1))
    game.push_event(dict(type='notification', text='OLD: A bell rings in town.'))
    game.push_event(dict(type='game_state', interactions=rows, screen_buttons=rows, screen_texts=['Gold: 5']))
    result, sent = peer_act(ctx, game, rows)
    after = handlers.handle_tool(ctx, 'wait', dict(timeout=0.1))
    texts = [handlers.render_tool_result_text(part) for part in (result, after)]
    assert len(sent) == 1, result
    combined = '\n'.join(texts)
    assert combined.count('OLD: A bell rings in town.') == 1
    assert combined.count('NEW: The purchase is complete.') == 1
    assert combined.index('OLD:') < combined.index('NEW:'), texts

def test_repeat_stale_numeric_refusal_cannot_publish_unread_surface(bridge):
    client, game, rows, ctx = make_hub(bridge, 'owned-review-stale-repeat')
    handlers.handle_tool(ctx, 'state', {})
    game.push_event(dict(type='narration', text='The old tavern is closed.'))
    reversed_rows = list(reversed(rows))
    game.push_event(dict(type='game_state', interactions=reversed_rows, screen_buttons=reversed_rows))
    results = [handlers.handle_tool(ctx, 'act', dict(target='1', wait=False)) for _ in range(2)]
    assert all((result.get('error') for result in results)), results
    assert game.consume_command() is None


@pytest.fixture
def receipt_clock(simulated_story_time, monkeypatch):
    # Only reader polling and transaction settlement share virtual elapsed
    # time. HTTP, background workers and thread shutdown keep real sleeps.
    clock = simulated_story_time
    monkeypatch.setattr(client_module, 'time', clock)
    monkeypatch.setattr(bridge_module, 'time', SimpleNamespace(
        monotonic=clock.monotonic, time=time.time, sleep=time.sleep))
    return clock


def wait_past_expiry(ctx, nonce, expected_state, monkeypatch):
    client = ctx.client
    get = client._get
    observed_states, expired_reads = [], []

    def expire_after_known(path, *args, **kwargs):
        if path == '/transaction' and observed_states:
            # An acknowledgement can also get 410. Only a subsequent
            # observation tells the reader that its receipt has expired.
            params = kwargs.get('params') or {}
            if 'ack' not in params:
                expired_reads.append(params.get('action_nonce'))
            client.last_http_status = 410
            client.last_http_error = 'result_unavailable'
            return 410, dict(error='result_unavailable')
        reply = get(path, *args, **kwargs)
        if path == '/transaction' and reply[0] == 200:
            observed_states.append(reply[1]['transaction']['transaction_state'])
        return reply

    monkeypatch.setattr(client, '_get', expire_after_known)
    result = handlers.handle_tool(ctx, 'wait', dict(action_nonce=nonce, timeout=5))
    assert observed_states == [expected_state], result
    assert nonce in expired_reads, result
    return result


def test_known_acceptance_does_not_prescribe_wait_after_result_expiry(bridge, monkeypatch, receipt_clock):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    client, game, rows, ctx = make_hub(bridge, 'owned-review-expired-receipt')
    handlers.handle_tool(ctx, 'state', {})
    accepted = handlers.handle_tool(ctx, 'act', dict(target='1', wait=False))
    result = wait_past_expiry(ctx, accepted['action_nonce'], 'accepted', monkeypatch)
    assert action_recovery(result) == 'state', result
    text = handlers.render_tool_result_text(result)
    assert 'state()' in text and 'still settling' not in text
    assert 'wait(action_nonce=' not in text


@pytest.mark.parametrize('state, verdict', [('applied', 'applied'), ('settled', 'applied'),
                                         ('failed', 'failed')])
def test_expired_observation_keeps_definitive_receipt_guidance(bridge, monkeypatch, receipt_clock, state, verdict):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    client, game, rows, ctx = make_hub(bridge, 'owned-known-expiry')
    handlers.handle_tool(ctx, 'state', {})
    accepted = handlers.handle_tool(ctx, 'act', dict(target='1', wait=False))
    nonce = accepted['action_nonce']
    command = game.consume_command()
    assert command and command['nonce'] == nonce
    receipt = dict(type='command_result', command='act', nonce=nonce,
        success=state != 'failed', resolved_as='button', interaction_type='shop',
        screen='hub', label='Tavern')
    if state == 'failed':
        receipt.update(error='owned native failure', reason='owned_native_failure')
    game.push_event(receipt)
    if state != 'failed':
        game.push_event(dict(type='notification', text='The native callback applied.'))
    if state == 'settled':
        after_rows = list(reversed(rows))
        game.push_event(dict(type='game_state', interactions=after_rows, screen_buttons=after_rows))
        receipt_clock.sleep(game._ACTION_SETTLE_GRACE)
    result = wait_past_expiry(ctx, nonce, state, monkeypatch)
    text = handlers.render_tool_result_text(result)
    assert result['transaction']['receipt_read_error']['reason'] == 'result_unavailable'
    assert action_outcome(result) == verdict
    assert action_recovery(result) == 'state'
    assert 'receipt is known' in text and 'state()' in text
    assert 'unconfirmed' not in text and 'still settling' not in text
    assert game.consume_command() is None
