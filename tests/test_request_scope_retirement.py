"""Request lifetime follows its scope even when rollback replaces the context."""
import threading
from types import SimpleNamespace as NS

import pytest

from test_autoskip_handover import EngineSignal
from test_modal_reachability import engine
from test_shim_static import exec_shim_nodes, shim_nodes


def owned_engine():
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    exec_shim_nodes(shim_nodes(
        '_vnf_reset_timeline_state', '_vnf_title_showing', '_vnf_interaction_owner',
        '_vnf_story_advance_block_reason', '_vnf_set_active_input_request',
        '_vnf_cmd_resync'), ns)
    ns['_vnf_cancel_button_observation'] = lambda reason: None
    ns['_vnf_drag_retire'] = lambda *args, **kwargs: None
    ns['_vnf_flow_command_refusal'] = lambda *args: None
    ns['_vnf_presented_say'] = lambda: None
    ns['_vnf_current_pause'] = lambda: None
    ns['_vnf_start_poll_worker'] = lambda kind: {'wake': threading.Event()}
    # Unique transport IDs across menu and input publications.
    def publish(kind, **kwargs):
        rid = 'owned-request-%d' % (1 + sum(
            row['type'] in ('choice_request', 'input_request') for row in e.p.events))
        event = dict(type=kind, id=rid, **kwargs)
        e.p.events.append(event)
        e.p.bridge.set_pending_request(event)
        return rid
    ns['_vnf_client'].push_request = publish
    return e


def active_input(e):
    scope = e.ns['_VNFRequestScope']('input_request')
    rid = scope.publish(prompt='Owned input')
    e.ns['_vnf_set_active_input_request'](rid, scope=scope)
    return scope


@pytest.mark.parametrize('replace_context', [False, True])
def test_menu_unwind_retires_its_request_after_rollback_context_replacement(replace_context):
    e = owned_engine()
    observed = {}
    def native(items):
        request = e.ns['_vnf_request']
        observed.update(scope=request.poll_scope, request_id=request.request_id)
        assert any(row.get('id') == request.request_id
                   and row['type'] == 'choice_request' for row in e.p.events)
        if replace_context:
            # SDK Rollback.rollback installs a checkpoint context BEFORE
            # RollbackLog raises RestartContext/RestartTopContext to unwind.
            restored = NS(**vars(e.p.contexts[-1]))
            restored.current = ('owned.rpy', 'checkpoint narration')
            e.p.contexts.pop()
            e.p.contexts.append(restored)
        raise EngineSignal('rollback control exception')
    with pytest.raises(EngineSignal):
        e.ns['_vnf_make_menu_wrapper'](native)([('Continue', e.p.action)])
    assert observed['scope'].finished
    assert e.ns['_vnf_current_menu_context'][0] is None
    assert e.ns['_vnf_request'].request_id is None
    e.ns['_vnf_reset_timeline_state']('rollback')
    e.publish()
    state = next(row for row in reversed(e.p.events) if row['type'] == 'game_state')
    assert state['choice_request_id'] is None
    assert e.ns['_vnf_interaction_owner']()['request'] is None
    assert e.ns['_vnf_story_advance_block_reason']()['reason'] == 'nothing_to_advance'
    assert [row['request_id'] for row in e.p.events
            if row['type'] == 'choice_withdrawn'] == [observed['request_id']]


@pytest.mark.parametrize('kind', ['menu', 'input'])
@pytest.mark.parametrize('same_id', [False, True])
def test_late_old_scope_exit_preserves_newer_live_owner(kind, same_id):
    e = owned_engine()
    old = active_input(e)
    e.ns['_vnf_clear_active_request']('Replaced by a newer interaction.')
    if same_id:
        def reissue(event_kind, **kwargs):
            event = dict(type=event_kind, id=old.request_id, **kwargs)
            e.p.events.append(event)
            e.p.bridge.set_pending_request(event)
            return old.request_id
        e.ns['_vnf_client'].push_request = reissue
    def check_current(scope, expected):
        before = e.ns['_vnf_request'].request_id
        assert scope is not old
        assert (before == old.request_id) is same_id
        old.__exit__(None, None, None)
        assert e.ns['_vnf_request'].request_id == before
        assert e.ns['_vnf_request'].poll_scope is scope
        assert not scope.finished
        assert e.ns['_vnf_interaction_owner']()['request'] == expected
        assert e.ns['_vnf_story_advance_block_reason']()['reason'] == expected + '_active'
    if kind == 'input':
        current = active_input(e)
        check_current(current, 'input')
        current.__exit__(None, None, None)
    else:
        def native(items):
            check_current(e.ns['_vnf_request'].poll_scope, 'choice')
            return 0
        assert e.ns['_vnf_make_menu_wrapper'](native)([('New menu', e.p.action)]) == 0
    assert e.ns['_vnf_request'].request_id is None


def test_nested_menu_exit_allows_parent_to_republish_its_own_scope():
    e = owned_engine()
    scopes = {}
    def parent(items):
        scopes['parent'] = e.ns['_vnf_request'].poll_scope
        e.p.contexts.append(NS(current=('owned.rpy', 'nested menu')))
        def child(items):
            scopes['child'] = e.ns['_vnf_request'].poll_scope
            assert scopes['child'] is not scopes['parent']
            return 0
        try:
            assert e.ns['_vnf_make_menu_wrapper'](child)([('Child', e.p.action)]) == 0
        finally:
            e.p.contexts.pop()
        assert e.ns['_vnf_request'].request_id is None
        e.ns['_vnf_resume_parent_menu']()
        assert e.ns['_vnf_request'].poll_scope is scopes['parent']
        parent_id = e.ns['_vnf_request'].request_id
        assert parent_id is not None
        scopes['child'].__exit__(None, None, None)
        assert e.ns['_vnf_request'].request_id == parent_id
        assert e.ns['_vnf_request'].poll_scope is scopes['parent']
        assert e.ns['_vnf_story_advance_block_reason']()['reason'] == 'choice_active'
        return 0
    assert e.ns['_vnf_make_menu_wrapper'](parent)([('Parent', e.p.action)]) == 0
    assert e.ns['_vnf_request'].request_id is None


def test_successful_finish_then_exit_retires_owner_without_duplicate_terminal():
    e = owned_engine()
    scope = active_input(e)
    scope.finish(dict(type='input_resolved', success=True, text='Owned'))
    assert scope.finished
    assert e.ns['_vnf_request'].request_id == scope.request_id
    assert scope.__exit__(None, None, None) is False
    assert e.ns['_vnf_request'].request_id is None
    terminal = [row for row in e.p.events if row['type'] == 'input_resolved']
    assert len(terminal) == 1 and terminal[0]['success'] is True


def test_interrupted_resync_retires_prior_wire_owned_by_the_same_scope():
    e = owned_engine()
    observed = {}
    def native(items):
        request = e.ns['_vnf_request']
        scope = request.poll_scope
        old_id = request.request_id
        # Simulate the bridge reporting no pending request: the real resync
        # publishes a replacement before activating its wire ID locally.
        e.ns['_vnf_client']._get = lambda path: {'pending': None}
        original_report = e.ns['_vnf_report_pending_choice']
        def interrupt_activation(*args, **kwargs):
            e.ns['_vnf_report_pending_choice'] = original_report
            assert request.poll_scope is scope
            assert request.request_id == old_id
            assert scope.request_id != old_id
            observed.update(old_id=old_id, new_id=scope.request_id)
            assert any(row.get('id') == scope.request_id
                       and row['type'] == 'choice_request' for row in e.p.events)
            restored = NS(**vars(e.p.contexts[-1]))
            e.p.contexts.pop()
            e.p.contexts.append(restored)
            raise EngineSignal('rollback during reissue activation')
        e.ns['_vnf_report_pending_choice'] = interrupt_activation
        e.ns['_vnf_cmd_resync']('resync', {})
    with pytest.raises(EngineSignal):
        e.ns['_vnf_make_menu_wrapper'](native)([('Reissue', e.p.action)])
    assert observed['new_id'] != observed['old_id']
    assert e.ns['_vnf_request'].request_id is None
    assert e.ns['_vnf_current_menu_context'][0] is None
    assert e.ns['_vnf_interaction_owner']()['request'] is None


def test_finish_callback_new_owner_is_not_retired_by_old_scope_exit():
    e = owned_engine()
    old = active_input(e)
    original_finish = old.finish
    successor = []
    def finish(event):
        original_finish(event)
        successor.append(active_input(e))
    old.finish = finish
    old.__exit__(None, None, None)
    assert e.ns['_vnf_request'].poll_scope is successor[0]
    assert e.ns['_vnf_request'].request_id == successor[0].request_id
    assert e.ns['_vnf_story_advance_block_reason']()['reason'] == 'input_active'
    successor[0].__exit__(None, None, None)
    assert e.ns['_vnf_request'].request_id is None


@pytest.mark.parametrize('failure', ['finish', 'clear'])
def test_scope_exit_always_abandons_hold_after_cleanup_error(failure):
    e = owned_engine()
    scope = active_input(e)
    order = []
    actual_finish = scope.finish
    actual_clear = e.ns['_vnf_clear_active_request']
    actual_abandon = e.ns['_vnf_abandon_rewind_hold']
    def finish(event):
        order.append('finish')
        if failure == 'finish':
            raise RuntimeError('finish failed')
        return actual_finish(event)
    def clear():
        order.append('clear')
        if failure == 'clear':
            raise RuntimeError('clear failed')
        return actual_clear()
    def abandon(hold):
        assert hold is scope.rewind_hold
        order.append('abandon')
        return actual_abandon(hold)
    scope.finish = finish
    e.ns['_vnf_clear_active_request'] = clear
    e.ns['_vnf_abandon_rewind_hold'] = abandon
    with pytest.raises(RuntimeError, match=failure + ' failed'):
        scope.__exit__(None, None, None)
    assert order == ['finish', 'clear', 'abandon']
