"""Located mod clicks complete their own command, never an unrelated act."""
import pytest

from test_target_hover_activation import setup
from test_shim_static import exec_shim_nodes, function_node, parse_shim_python


def command_world(version='7.5.2'):
    p = setup(version)
    ns = p.ns
    exec_shim_nodes([function_node(parse_shim_python(), name) for name in
                    ('_vnf_remember_command_result', '_vnf_execute_pending_command')], ns)
    ns['_vnf_command_result_cache'], ns['_vnf_command_result_order'] = {}, []
    ns['_vnf_pending_command_box'] = [None]
    ns['_vnf_command_causal_boundaries'] = {'after_input_text': True}
    ns['_vnf_command_refusal'] = lambda name: None
    ns['_vnf_reject_stale_polled_command'] = lambda command: False
    ns['_vnf_client'].has_pending_critical_events = lambda: False
    ns['_vnf_client'].push_event_sync = p.e.p.events.append
    def queue(name, args):
        locator = ns['_vnf_button_locator'](p.owner.child, 'owned', root=p.owner)
        return ns['_vnf_queue_command_click'](name, args, p.owner.child.action,
                                               'Sword', 'owned', locator)
    ns['_vnf_command_handlers'] = {'after_input_text': queue}
    def deliver():
        ns['_vnf_pending_command_box'][0] = dict(name='after_input_text', args={}, nonce='hook-one')
        ns['_vnf_execute_pending_command']()
    p.deliver = deliver
    return p


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
def test_owned_command_waits_through_hover_and_replays_only_its_terminal_receipt(version):
    p = command_world(version); p.deliver(); ns = p.ns
    scheduled = p.e.p.events[-1]
    assert scheduled['execution_pending'] is True and scheduled['nonce'] == 'hook-one'
    assert scheduled['command'] == 'after_input_text' and p.effects == []
    admission, queued = p.e.p.events
    assert admission['status'] == 'started' and admission['execution_pending'] is True
    assert admission['command'] == 'after_input_text' and admission['nonce'] == 'hook-one'
    assert admission['retry_safe'] is False and 'handled' not in admission
    assert queued is scheduled and queued['handled'] is True
    click = ns['_vnf_runtime']._vnf_pending_click
    assert 'nonce' not in click  # No invented act transaction.
    p.deliver()  # Lease replay while queued cannot enqueue again.
    assert ns['_vnf_runtime']._vnf_pending_click is click and len(p.e.p.events) == 2
    ns['_vnf_execute_native_action_once']()
    assert p.effects == [] and ns['_vnf_runtime'].native_command_pending['phase'] == 'queued'
    p.deliver()
    p.frame(); ns['_vnf_execute_native_action_once']()
    terminal = p.e.p.events[-1]
    assert terminal['command'] == 'after_input_text' and terminal['nonce'] == 'hook-one'
    assert terminal['success'] is True and terminal['execution_pending'] is False
    assert terminal['click_executed'] is True and terminal['execution_applied'] is True
    assert terminal['retry_safe'] is False
    assert len(p.e.p.events) == 3
    assert [row['execution_pending'] for row in p.e.p.events] == [True, True, False]
    assert p.effects == [('use', 'Sword')]
    p.deliver(); ns['_vnf_execute_native_action_once']()
    assert p.e.p.events[-1] == terminal and p.effects == [('use', 'Sword')]
    assert ns['_vnf_runtime'].native_command_pending is None
    assert not any(row['command'] == 'act' for row in p.e.p.events)


@pytest.mark.parametrize('failure', ['binding', 'disabled', 'cancel_after_hover'])
def test_refused_or_cancelled_command_click_has_terminal_nonexecution_receipt(failure):
    p = command_world(); p.deliver(); ns = p.ns
    if failure == 'binding':
        p.owner.child.action.callable = lambda: p.effects.append('WRONG')
    elif failure == 'disabled':
        p.owner.child.sensitive = False
    else:
        ns['_vnf_execute_native_action_once']()
        ns['_vnf_cancel_unexecuted_native_actions']('load')
    ns['_vnf_execute_native_action_once']()
    terminal = p.e.p.events[-1]
    assert terminal['command'] == 'after_input_text' and terminal['nonce'] == 'hook-one'
    assert terminal['success'] is False and terminal['execution_pending'] is False
    assert terminal['click_executed'] is False and terminal['reason'] and terminal['error']
    if failure == 'cancel_after_hover':
        # The target's hover ran before the cancel: may have applied.
        assert terminal['execution_applied'] is True and terminal['mutation_may_have_applied'] is True
    else:
        assert terminal['execution_applied'] is False
    assert not p.effects
    p.deliver(); ns['_vnf_execute_native_action_once']()
    assert p.e.p.events[-1] == terminal and not p.effects


def test_native_action_error_reports_possible_applied_effect_without_confirmation():
    p = command_world(); ns = p.ns
    def fail():
        p.effects.append('partial')
        raise ValueError('owned action failed')
    p.owner.child.action = p.sdk.Function(fail)
    p.deliver(); ns['_vnf_execute_native_action_once'](); p.frame()
    with pytest.raises(ValueError, match='owned action failed'):
        ns['_vnf_execute_native_action_once']()
    terminal = p.e.p.events[-1]
    assert terminal['success'] is False and terminal['execution_applied'] is True
    assert terminal['retry_safe'] is False and p.effects == ['partial']
    assert 'owned action failed' in terminal['error']


@pytest.mark.parametrize('command,nonce', [('act', 'n'), ('', 'n'), ('after_input_text', None)])
def test_owner_validation_precedes_any_queue_mutation(command, nonce):
    p = command_world(); ns = p.ns
    with pytest.raises(ValueError, match='requires a non-act command'):
        ns['_vnf_queue_command_click'](command, {'nonce': nonce}, p.owner.child.action,
                                      'Sword', 'owned', object())
    assert ns['_vnf_runtime']._vnf_native_action_queue is None
    assert ns['_vnf_runtime'].native_command_pending is None


@pytest.mark.parametrize('hover_ends', [False, True])
def test_native_return_unwind_preserves_truth_of_whether_click_ran(hover_ends):
    p = command_world(); ns = p.ns
    if hover_ends:
        p.owner.child.hovered = [lambda: 'hover-ended', lambda: None]
    else:
        p.owner.child.hovered = None
        p.owner.child.action = p.sdk.Return('clicked')
    p.deliver()
    with pytest.raises(p.end):
        ns['_vnf_execute_native_action_once']()
    terminal = p.e.p.events[-1]
    assert terminal['success'] is (not hover_ends)
    assert terminal['click_executed'] is (not hover_ends)
    assert terminal['execution_applied'] is True
    assert terminal['execution_pending'] is False
    if hover_ends:
        assert terminal['reason'] == 'target_hover_ended_interaction'
        assert terminal['mutation_may_have_applied'] and not terminal['retry_safe']
    assert ns['_vnf_runtime'].native_command_pending is None


def test_bridge_retains_terminal_command_after_reordered_scheduling_ack(tmp_path, monkeypatch):
    from vnflight.bridge import GameState
    monkeypatch.chdir(tmp_path)
    state = GameState()
    scheduled = dict(type='command_result', command='after_input_text', nonce='hook-one',
                     success=True, execution_pending=True)
    terminal = dict(scheduled, success=False, execution_pending=False,
                    reason='binding_changed', click_executed=False, execution_applied=False)
    state.push_event(scheduled)
    state.push_event(terminal)
    state.push_event(scheduled)
    state.push_event(terminal)
    assert state._delivered_command_result_nonces['hook-one']['reason'] == 'binding_changed'
    assert state._delivered_command_result_nonces['hook-one']['execution_pending'] is False
    assert not state._act_transactions
    rows = [row for row in state.transcript if row.get('nonce') == 'hook-one']
    assert len(rows) == 2 and rows[-1]['success'] is False
