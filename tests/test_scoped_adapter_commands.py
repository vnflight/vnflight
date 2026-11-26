"""An adapter's multi-frame operation owns its scope and each native step."""
from types import SimpleNamespace as NS

import pytest

from test_command_click_outcome import command_world
from test_shim_static import exec_shim_nodes, function_node, parse_shim_python


def world(version='7.5.2'):
    p = command_world(version)
    ns = p.ns
    exec_shim_nodes([function_node(parse_shim_python(), '_vnf_defer_command')], ns)
    p.completion = ns['_vnf_defer_command']('inventory_scan', {'nonce': 'scan'}, scoped=True)
    p.queue = lambda: p.completion.queue_click(p.owner.child.action, 'Sword', 'owned',
        ns['_vnf_button_locator'](p.owner.child, 'owned', root=p.owner))
    p.tick = ns['_vnf_execute_native_action_once']
    return p


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
def test_each_step_runs_natively_but_only_the_operation_publishes_a_final_receipt(version):
    p = world(version); ns = p.ns
    assert p.completion.is_current()
    for _ in range(2):
        p.queue()
        assert p.completion.step_result is None
        p.tick(); p.frame(); p.tick()
        assert p.completion.step_result['success'] is True
        assert p.completion.step_result['click_executed'] is True
        assert len(p.e.p.events) == 1  # Only the operation's initial acknowledgement.
    assert p.effects == [('use', 'Sword'), ('use', 'Sword')]
    p.completion.finish(success=True, items=['observed'])
    p.completion.finish(success=False, error='late duplicate')
    assert len(p.e.p.events) == 2
    assert p.e.p.events[-1]['nonce'] == 'scan'
    assert p.e.p.events[-1]['execution_pending'] is False
    assert p.e.p.events[-1]['execution_applied'] is True
    assert not p.completion.is_current()


@pytest.mark.parametrize('missing', ['action', 'locator'])
def test_missing_native_target_cannot_leave_a_phantom_pending_step(missing):
    p = world()
    action = p.owner.child.action
    locator = p.ns['_vnf_button_locator'](p.owner.child, 'owned', root=p.owner)
    with pytest.raises(ValueError, match='native action'):
        p.completion.queue_click(None if missing == 'action' else action, 'Sword', 'owned',
                                 None if missing == 'locator' else locator)
    assert p.ns['_vnf_runtime'].native_command_pending is None
    assert p.ns['_vnf_runtime']._vnf_native_action_queue is None
    p.queue()  # Invalid input did not consume the operation's next step.


@pytest.mark.parametrize('change', ['timeline', 'epoch', 'context', 'node', 'client', 'disabled'])
def test_scope_change_between_queue_and_execution_never_runs_the_old_step(change):
    p = world(); ns = p.ns; runtime = ns['_vnf_runtime']
    p.queue()
    if change == 'timeline': runtime.timeline_serial += 1
    elif change == 'epoch': runtime.command_poll_epoch = object()
    elif change == 'context': p.e.p.contexts.append(NS(current='new'))
    elif change == 'node': p.e.p.contexts[-1].current = 'new'
    elif change == 'client': ns['_vnf_client'] = NS(_closed=False)
    else: runtime.poll_enabled_token = object()
    assert not p.completion.is_current()
    p.tick()
    assert p.effects == [] and p.owner.scope['selection'] == 'Potion'
    assert p.completion.step_result['success'] is False
    assert p.completion.step_result['reason'] == 'adapter_scope_ended'
    assert runtime.native_command_pending is None and runtime._vnf_native_action_queue is None
    assert len(p.e.p.events) == 1


@pytest.mark.parametrize('after_hover', [False, True])
def test_cancel_prevents_a_queued_step_and_reports_already_applied_hover(after_hover):
    p = world(); p.queue()
    if after_hover:
        p.tick(); p.frame()
        assert p.owner.scope['selection'] == 'Sword'
    p.completion.finish(success=False, error='Cancelled')
    p.tick()
    assert not p.effects
    terminal = p.e.p.events[-1]
    assert terminal['success'] is False and terminal['execution_applied'] is after_hover
    assert len(p.e.p.events) == 2
    with pytest.raises(ValueError):
        p.queue()


@pytest.mark.parametrize('failure', ['binding', 'disabled', 'covered', 'root'])
def test_step_revalidates_native_permission_and_returns_failure_to_its_owner(failure):
    p = world(); p.queue()
    if failure == 'binding': p.owner.child.action.callable = lambda: p.effects.append('WRONG')
    elif failure == 'disabled': p.owner.child.sensitive = False
    elif failure == 'covered': p.e.add('cover', modal=True)
    else: p.e.layers['screens'].clear()
    p.tick()
    assert not p.effects
    assert p.completion.step_result['success'] is False
    assert p.completion.step_result['click_executed'] is False
    assert len(p.e.p.events) == 1
    p.completion.finish(success=False, error='Scan stopped', partial_results=[])
    assert len(p.e.p.events) == 2 and p.e.p.events[-1]['execution_applied'] is False


def test_native_error_reaches_engine_and_owner_knows_effects_may_have_run():
    p = world()
    def fail():
        p.effects.append('partial')
        raise ValueError('owned native failure')
    p.owner.child.action = p.sdk.Function(fail)
    p.queue(); p.tick(); p.frame()
    with pytest.raises(ValueError, match='owned native failure'):
        p.tick()
    assert p.completion.step_result['success'] is False
    assert p.completion.step_result['execution_applied'] is True
    p.completion.finish(success=False, error='Stopped')
    assert p.e.p.events[-1]['execution_applied'] is True
    assert p.effects == ['partial']


def test_unscoped_command_cannot_start_scoped_native_work():
    p = command_world(); ns = p.ns
    exec_shim_nodes([function_node(parse_shim_python(), '_vnf_defer_command')], ns)
    completion = ns['_vnf_defer_command']('legacy', {'nonce': 'old'})
    with pytest.raises(ValueError):
        completion.queue_click(p.owner.child.action, 'Sword', 'owned', object())
    assert ns['_vnf_runtime']._vnf_native_action_queue is None


def test_scope_refusal_is_returned_only_to_the_original_shim_connection():
    p = world(); p.queue()
    other = []
    p.ns['_vnf_client'] = NS(_closed=False, push_event_sync=other.append)
    p.tick()
    p.completion.finish(success=False, error='Connection replaced')
    assert other == []
    assert len(p.e.p.events) == 2 and p.e.p.events[-1]['success'] is False
    assert p.ns['_vnf_command_result_cache']['scan']['execution_pending'] is True


@pytest.mark.parametrize('cancel', ['executor', 'timeline_reset'])
def test_retiring_after_hover_preserves_its_effects_in_the_operation_result(cancel):
    p = world(); p.queue(); p.tick(); p.frame()
    assert p.owner.scope['selection'] == 'Sword'
    if cancel == 'executor':
        p.ns['_vnf_runtime'].timeline_serial += 1
        p.tick()
    else:
        p.ns['_vnf_cancel_unexecuted_native_actions']('load')
    assert p.completion.step_result['success'] is False
    p.completion.finish(success=False, error='Original timeline ended')
    assert p.e.p.events[-1]['execution_applied'] is True
    assert p.e.p.events[-1]['retry_safe'] is False
    assert not p.effects
