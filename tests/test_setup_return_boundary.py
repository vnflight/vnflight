"""A setup button may not silently resolve a later step or choice."""
from types import SimpleNamespace as NS

import pytest

from test_action_binding_revision import surface
from test_shim_static import load_shim_functions, exec_shim_nodes, parse_shim_python


@pytest.mark.parametrize('kind', ['Function', 'OpenURL', 'opaque'])
@pytest.mark.parametrize('receipt_fault', [False, True])
def test_setup_returns_url_policy_result_without_game_error_or_repeating_effects(monkeypatch, kind, receipt_fault):
    import json
    import webbrowser
    from pathlib import Path
    e, sdk, root, _, effects = surface()
    ns = load_shim_functions('_vnf_execute_pre_resolve_steps', '_vnf_match_step_button', namespace=e.ns)
    exec_shim_nodes([n for n in parse_shim_python().body
                    if getattr(n, 'name', None) == '_VNFPreResolveState'], ns)
    pre = ns['_vnf_preresolve'] = ns['_VNFPreResolveState']()
    ns['vnf_player'].strict_action_bindings = False
    ns['vnf_player'].external_links = 'return'
    ns['vnf_player'].pre_resolve_step_delay = 1
    ns['_vnf_highlight_button'] = lambda *args: True
    ns['_vnf_autoskip_request_blocker'] = lambda: None
    monkeypatch.setattr(webbrowser, 'open', lambda *a, **k: pytest.fail('Browser opened'))
    url = 'https://example.invalid/owned-setup'
    if kind == 'Function':
        root.child.action = sdk.Function(webbrowser.open, url)
    elif kind == 'OpenURL':
        record = json.loads((Path(__file__).parent/'fixtures/engine_external_actions.json').read_text())['8.5.2']
        native = dict(Action=sdk.Action, DictEquality=sdk.DictEquality, renpy=ns['renpy'])
        exec(compile(record['source'], record['path'], 'exec'), native)
        ns['renpy'].store.OpenURL = native['OpenURL']
        ns['_vnf_runtime'].action_binding_types = ns['_vnf_capture_sdk_action_types']()
        root.child.action = native['OpenURL'](url)
    else:
        def opaque():
            effects.append('debit')
            ns['_vnf_guard_external_url'](url)
        root.child.action = sdk.Function(opaque)
    pre.steps = [dict(type='click_button', label='Use', delay=1)]
    pre.button_only, pre.final_target, pre.final_value_map = False, 1, {1: 'requested'}
    ns['_vnf_request'].action_nonce = 'url-setup'
    ns['_vnf_execute_pre_resolve_steps']()
    e.p.env['now'] += 2
    if receipt_fault:
        def broken_receipt(**kwargs):
            raise RuntimeError('owned receipt fault')
        ns['_vnf_receipt'] = broken_receipt
    for _ in range(4):
        ns['_vnf_execute_pre_resolve_steps']()
    receipts = [r for r in e.p.events if r.get('nonce') == 'url-setup']
    assert effects == (['debit'] if kind == 'opaque' else [])
    assert not pre.in_flight and not pre.steps
    if receipt_fault:
        assert not receipts
        return
    assert len(receipts) == 1 and not pre.steps
    receipt = receipts[0]
    assert receipt['urls'] == [url] and receipt['opened'] is False
    assert receipt['success'] is False  # The requested choice never ran.
    assert receipt['reason'] == 'setup_external_link_returned'
    assert receipt['outcome_unconfirmed'] is (kind == 'opaque')
    assert receipt['execution_applied'] is (kind == 'opaque')


@pytest.mark.parametrize('result', [None, False, 0, '', 'returned'])
@pytest.mark.parametrize('button_only', [False, True])
def test_setup_return_stops_sequence_after_one_execution(result, button_only):
    e, sdk, root, use, effects = surface()
    ns = load_shim_functions('_vnf_execute_pre_resolve_steps', '_vnf_match_step_button',
                             namespace=e.ns)
    exec_shim_nodes([node for node in parse_shim_python().body
                     if getattr(node, 'name', None) == '_VNFPreResolveState'], ns)
    pre = ns['_vnf_preresolve'] = ns['_VNFPreResolveState']()
    ns['vnf_player'].strict_action_bindings = False
    ns['vnf_player'].pre_resolve_step_delay = 1
    ns['_vnf_time_module'] = NS(time=lambda: e.p.env['now'])
    ns['_vnf_autoskip_request_blocker'] = lambda: None
    class Setup:
        def __call__(self):
            effects.append('setup')
            return result
    root.child.action = Setup()
    pre.steps = [dict(type='click_button', label='Use', delay=1), dict(type='wait', duration=100)]
    pre.button_only, pre.final_target, pre.final_value_map = button_only, 1, {1: 'requested'}
    ns['_vnf_request'].action_nonce = 'owned-setup'
    ns['_vnf_highlight_button'] = lambda *args: True
    ns['_vnf_execute_pre_resolve_steps']()
    e.p.env['now'] += 2
    ns['_vnf_execute_pre_resolve_steps']()
    assert effects == ['setup']
    receipts = [row for row in e.p.events if row.get('nonce') == 'owned-setup']
    if result is None:
        assert pre.step_idx == 1 and pre.steps
        assert not receipts
    else:
        assert not pre.steps
        assert len(receipts) == 1
        assert receipts[0]['success'] is False
        assert receipts[0]['reason'] == 'setup_returned'
        assert 'remaining steps and the requested choice were not executed' in receipts[0]['error']
        for _ in range(3):
            ns['_vnf_execute_pre_resolve_steps']()
        assert effects == ['setup']


@pytest.mark.parametrize('button_only', [False, True])
def test_setup_game_error_propagates_once_and_cannot_be_automatically_retried(button_only):
    e, sdk, root, use, effects = surface()
    ns = load_shim_functions('_vnf_execute_pre_resolve_steps', '_vnf_match_step_button',
                             '_vnf_install_hook', '_vnf_guard_hook', namespace=e.ns)
    exec_shim_nodes([n for n in parse_shim_python().body
                    if getattr(n, 'name', None) == '_VNFPreResolveState'], ns)
    pre = ns['_vnf_preresolve'] = ns['_VNFPreResolveState']()
    ns['vnf_player'].strict_action_bindings = False
    ns['vnf_player'].pre_resolve_step_delay = 1
    ns['_vnf_highlight_button'] = lambda *args: True
    ns['_vnf_autoskip_request_blocker'] = lambda: None
    error = KeyError('game action failed after debit')
    class Setup:
        def __call__(self):
            effects.append('debit')
            callback()  # A nested native interaction ticks the same periodic hook.
            raise error
    root.child.action = Setup()
    pre.steps = [dict(type='click_button', label='Use', delay=1)]
    pre.button_only, pre.final_target, pre.final_value_map = button_only, 1, {1: 'requested'}
    ns['_vnf_request'].action_nonce = 'setup-interrupted'
    callback = ns['_vnf_install_hook'](ns['_vnf_execute_pre_resolve_steps'], kind='executor')
    callback()
    e.p.env['now'] += 2
    with pytest.raises(KeyError) as caught:
        callback()
    assert caught.value is error
    for _ in range(3):
        callback()
    assert effects == ['debit']
    assert not pre.steps
    receipts = [r for r in e.p.events if r.get('nonce') == 'setup-interrupted']
    assert len(receipts) == 1
    assert receipts[0]['retry_safe'] is False
    assert receipts[0]['execution_applied'] is True
    assert receipts[0]['outcome_unconfirmed'] is True
