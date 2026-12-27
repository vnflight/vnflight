"""Post-input command receipts distinguish scheduling from actual execution."""
from vnflight import navigation_handlers
import copy

import pytest

from test_handlers import MockClient
from vnflight import handlers


@pytest.mark.parametrize('wait', [False, True])
def test_actual_input_handler_preserves_pending_nonce_without_confirming_child(monkeypatch, wait):
    client = MockClient(); ctx = handlers.HandlerContext(client)
    client._state = {'custom_commands': ['after_input_text']}
    receipt = dict(success=True, handled=True, execution_pending=True,
                   command_nonce='input-hook-owned', label='Confirm')
    client._command_results['after_input_text'] = receipt
    original = copy.deepcopy(receipt)
    observed = []
    monkeypatch.setattr(navigation_handlers, '_settle_after_input_text_hook_action',
                        lambda context, **kw: observed.append((context, kw)))
    result = handlers.handle_input_text(ctx, {'text': 'Owned', 'wait': wait})
    assert result['confirmed'] is True  # Existing native input outcome only.
    assert result['auto_confirm_unconfirmed'] is True
    assert result['auto_confirm_nonce'] == 'input-hook-owned'
    assert 'auto_confirmed' not in result and '_auto_confirmed' not in result
    assert observed == []  # No confirmed execution to settle yet.
    assert receipt == original
    public = handlers.strip_internal_result_fields(result)
    assert public['auto_confirm_unconfirmed'] is True and 'auto_confirmed' not in public
    assert 'auto_confirm_queued' not in public
    assert any(name == 'command' for name, _ in client.calls)


@pytest.mark.parametrize('receipt', [
    dict(success=False, click_executed=False, error='Confirm unavailable for Owned'),
    dict(success=True, click_executed='true'),
    dict(success=True, handled=False, auto_confirm_skipped='no_confirm_screen'),
])
def test_failed_or_unproven_hook_does_not_claim_execution(monkeypatch, receipt):
    client = MockClient(); ctx = handlers.HandlerContext(client)
    client._state = {'custom_commands': ['after_input_text']}
    client._command_results['after_input_text'] = receipt
    monkeypatch.setattr(navigation_handlers, '_settle_after_input_text_hook_action',
                        lambda *a, **kw: pytest.fail('No executed action was proven'))
    # Missing screen is a readiness retry only; exhaust its bounded budget.
    if receipt.get('auto_confirm_skipped'):
        client.poll = lambda **kw: (_ for _ in ()).throw(RuntimeError('stop probe'))
    result = handlers.handle_input_text(ctx, {'text': 'Owned', 'wait': False})
    assert 'auto_confirm_queued' not in result and '_auto_confirmed' not in result
    if receipt.get('error'):
        assert result['_after_input_text_error'] == receipt['error']
        public = handlers.strip_internal_result_fields(result)
        assert 'confirmation hook failed' in public['auto_confirm_error']
        assert 'Do not repeat the input' in public['auto_confirm_error']
        assert 'Owned' not in str(public)  # Hook errors may contain typed text.


def test_locator_rejection_is_visible_without_claiming_confirmation(monkeypatch):
    from test_shim_static import load_shim_functions
    shim = load_shim_functions('_vnf_queue_native_click')
    client = MockClient(); ctx = handlers.HandlerContext(client)
    client._state = {'custom_commands': ['after_input_text']}
    def hook(*args, **kwargs):
        try:
            shim['_vnf_queue_native_click'](object(), 'Confirm', 'confirm')
        except ValueError as exc:
            return dict(success=False, error=str(exc))
        pytest.fail('Locator-less mod click was admitted')
    client.command = hook
    monkeypatch.setattr(navigation_handlers, '_settle_after_input_text_hook_action',
                        lambda *a, **kw: pytest.fail('Rejected child must not settle'))
    result = handlers.handle_input_text(ctx, {'text': 'Owned', 'wait': False})
    assert 'native_locator is required' in result['_after_input_text_error']
    result = handlers.strip_internal_result_fields(result)
    assert result['confirmed'] is True  # Native input did run; child did not.
    assert 'confirmation hook failed' in result['auto_confirm_error']
    rendered = handlers.render_tool_result_text(result)
    assert 'Input was entered, but automatic confirmation failed:' in rendered
    assert 'native_locator is required' not in rendered
    assert 'Do not repeat the input' in rendered
    assert 'Read state before continuing.' in rendered
    assert 'auto_confirm_queued' not in result and 'auto_confirmed' not in result
    assert shim['_vnf_runtime']._vnf_native_action_queue is None


def test_unconfirmed_input_does_not_attempt_confirmation_hook(monkeypatch):
    client = MockClient(); ctx = handlers.HandlerContext(client)
    client._state = {'custom_commands': ['after_input_text']}
    client._input_result = dict(success=True, confirmed=False)
    client.command = lambda *a, **kw: pytest.fail('Input was not confirmed')
    result = handlers.handle_input_text(ctx, {'text': 'Owned', 'wait': False})
    assert result['confirmed'] is False and 'auto_confirm_queued' not in result
