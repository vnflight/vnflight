"""Command recovery cannot turn unavailable observations into proof of refusal."""
from concurrent.futures import ThreadPoolExecutor
import time

import pytest

from test_command_eviction_http import CounterPeer
from test_input_retirement_http import bridge, retire
from vnflight.handlers import HandlerContext, handle_tool, _run_after_input_text_hook


def test_expired_handler_budget_does_not_disprove_original_execution(bridge):
    peer = CounterPeer(bridge)
    peer.complete(peer.original)
    result = handle_tool(HandlerContext(client=peer.client), 'command', dict(
        name='owned_counter', args={'amount': 1}, command_nonce='original-counter',
        _transport_deadline=time.monotonic() - 1))
    assert peer.effects == [1] and not peer.state.pending_commands
    assert result['action_outcome'] == 'unconfirmed'
    assert result['mutation_may_have_applied'] is True


@pytest.mark.parametrize('retained', [True, False])
def test_retired_generic_retry_recovers_or_preserves_uncertainty(bridge, retained):
    peer = CounterPeer(bridge)
    peer.complete(peer.original)
    retire(peer.client)
    if not retained:
        bridge.slots._MAX_TRANSACTION_ARCHIVES = 0
        bridge.slots._prune_transaction_archives()
    result = handle_tool(HandlerContext(client=peer.client), 'command', dict(
        name='owned_counter', command_nonce='original-counter'))
    assert peer.effects == [1] and not peer.state.pending_commands
    assert result['action_outcome'] == ('applied' if retained else 'unconfirmed')
    if retained:
        assert result['success'] and result['owned_effect_count'] == 1
    else:
        assert result['mutation_may_have_applied'] is True


def test_after_input_hook_uses_a_first_submission_identity(bridge):
    peer = CounterPeer(bridge)
    calls = []

    def hook(name, args):
        calls.append(args['text'])
        return dict(success=True, auto_confirm_skipped='input_progressed')

    peer.namespace['_vnf_add_command_handler']('after_input_text', hook)
    result = dict(input_nonce='owned-input', success=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_run_after_input_text_hook,
            HandlerContext(client=peer.client), result, 'owned-text',
            deadline=time.monotonic() + 2)
        end = time.monotonic() + 3
        while not future.done() and time.monotonic() < end:
            peer.dispatch()
            time.sleep(.01)
        future.result(timeout=1)
    assert calls == ['owned-text']
    assert peer.dispatches == ['input-hook-owned-input-0']
    assert result['auto_confirm_skipped'] == 'input_progressed'
    assert not peer.state.pending_commands
