"""A later producer cannot replace the nonce or action of a staged click."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


def pending_world():
    ns = load_shim_functions('_vnf_cmd_act', '_vnf_queue_native_click', '_vnf_native_pending')
    runtime = ns['_vnf_runtime']
    runtime._vnf_native_action_queue = None
    runtime._vnf_pending_click = None
    runtime._vnf_pending_click_action = None
    runtime.native_command_pending = None
    runtime._vnf_back_pending = None
    runtime._vnf_button_observation_target = None
    ns['_vnf_preresolve'] = NS(steps=[])
    return ns, runtime


@pytest.mark.parametrize('staged', [False, True])
def test_later_act_and_mod_queue_preserve_original_click(staged):
    ns, runtime = pending_world()
    action, locator = object(), object()
    ns['_vnf_queue_native_click'](action, 'Original', 'screen', nonce='old', native_locator=locator)
    if staged:
        runtime._vnf_pending_click['_target_activation'] = {'phase': 'hovered'}
    original = runtime._vnf_pending_click
    resolved = []
    ns['_vnf_resolve_act_interaction'] = lambda args: resolved.append(args)
    receipt = ns['_vnf_cmd_act']('act', {'nonce': 'new', 'label': 'Other'})
    assert receipt['success'] is False and receipt['reason'] == 'action_in_flight'
    assert not resolved
    with pytest.raises(ValueError, match='another native action'):
        ns['_vnf_queue_native_click'](object(), 'Other', 'screen', native_locator=object())
    assert runtime._vnf_pending_click is original
    assert original['nonce'] == 'old' and original['native_locator'] is locator
    assert runtime._vnf_native_action_queue is action
    assert runtime._vnf_pending_click_action is action


def test_non_click_queued_work_is_not_overwritten():
    ns, runtime = pending_world()
    original = runtime._vnf_native_action_queue = object()
    with pytest.raises(ValueError, match='another native action'):
        ns['_vnf_queue_native_click'](object(), 'Other', 'screen', native_locator=object())
    assert runtime._vnf_native_action_queue is original
    assert runtime._vnf_pending_click is None
