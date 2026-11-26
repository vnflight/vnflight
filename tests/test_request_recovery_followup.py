"""Owned receipt recovery through actual resync and polling boundaries."""
import ast

import pytest
from hypothesis import given, settings, strategies as st

from test_legacy_transport_workers import fixture
from test_shim_static import function_node, parse_shim_python
from vnflight.bridge import GameState


def install_resync(ns):
    ctx = ns['_vnf_current_menu_context'][0]
    ctx.update(value_map={1: False, 2: 0}, choices=['First', 'Second'],
               req_kwargs=dict(choices=['First', 'Second']))
    ns['_vnf_client']._get = lambda path: {'pending': None}
    ns['_vnf_client'].push_request = lambda kind, **kw: 'new'
    ns['_vnf_observe_rollback_resume'] = lambda: None
    ns['_vnf_pending_vis_check'] = [None]
    ns['_vnf_deferred_choice'] = [None]
    ns['_vnf_log'] = lambda *args: None
    names = ('_vnf_publish_request', '_vnf_cmd_resync', '_vnf_finish_resync_read', '_vnf_set_config_key')
    exec(compile(ast.Module(body=[function_node(parse_shim_python(), name)
        for name in names], type_ignores=[]), '<actual-recovery>', 'exec'), ns)
    ns['_vnf_validate_setting'] = lambda key, value, **kwargs: value
    for name in ('_vnf_restore_turbo', '_vnf_disable_fast_forward',
                 '_vnf_pref_restore_all', '_vnf_refresh_dialogue_advance_preferences'):
        ns[name] = lambda: None
    return ctx


def test_reissued_resync_keeps_live_scope_through_actual_disable_enable():
    ns, activate, clock, events, *rest = fixture()
    scope, old = activate('old')
    ctx = install_resync(ns)
    ns['_vnf_cmd_resync']('resync', {'nonce': 'reissue'})
    assert ctx['req_id'] == scope.request_id == 'new'
    assert ns['_vnf_live_request_poll_scope']() is scope
    ns['_vnf_set_config_key']('enabled', False)
    ns['_vnf_set_config_key']('enabled', True)
    current = ns['_vnf_runtime'].request_poll_owner
    assert ns['_vnf_request_poll_current'](current)
    assert not ns['_vnf_publish_polled_action'](old, {'index': 2}, clock[0])
    assert ns['_vnf_publish_polled_action'](current, {'index': 1}, clock[0])
    ns['_vnf_collect_request_poll']()
    assert ns['_vnf_request'].received_action['index'] == 1


@pytest.mark.parametrize('state', ['polling', 'observing', 'finished'])
def test_same_id_resync_repairs_only_live_wait_and_preserves_deadline(state):
    ns, activate, clock, events, *rest = fixture()
    scope, old = activate('old')
    install_resync(ns)
    ns['_vnf_client']._get = lambda path: {'pending': {'id': 'old'}}
    deadline = ns['_vnf_request'].poll_deadline
    if state == 'finished':
        scope.finished = True
    elif state == 'observing':
        ns['_vnf_begin_observation'](1)
    # Model owner loss without manufacturing a replacement request or deadline.
    ns['_vnf_runtime'].request_poll_owner = None
    ns['_vnf_cmd_resync']('resync', {})
    current = ns['_vnf_runtime'].request_poll_owner
    assert (current is not None) is (state == 'polling')
    if current is not None:
        assert ns['_vnf_request'].poll_deadline == deadline
        ns['_vnf_cmd_resync']('resync', {})
        assert ns['_vnf_runtime'].request_poll_owner is current
        assert ns['_vnf_request'].poll_deadline == deadline


def boundary(ns):
    saved = ns['_vnf_capture_request_poll_boundary']()
    ns['_vnf_runtime'].timeline_serial += 1
    ns['_vnf_runtime'].command_poll_epoch = object()
    ns['_vnf_current_menu_context'][0] = None
    return saved


@pytest.mark.parametrize('collected', [False, True])
@pytest.mark.parametrize('arrival', [101.9, 102.1])
def test_acquired_choice_mailbox_survives_only_same_live_boundary_once(collected, arrival):
    # Keep the scope primitive's defensive invariant independently of HTTP:
    # the bridge no longer produces destructive choice deliveries.
    ns, activate, clock, events, *rest = fixture()
    scope, owner = activate('owned')
    action = dict(type='act', request_id='owned', index=1)
    clock[0] = arrival
    assert ns['_vnf_publish_polled_action'](owner, action, arrival)
    if collected:
        ns['_vnf_collect_request_poll']()
    saved = boundary(ns)
    clock[0] = 104
    ns['_vnf_rearm_request_poll_boundary'](saved)
    current = ns['_vnf_runtime'].request_poll_owner
    assert current is not owner and current['acquired']
    assert not ns['_vnf_publish_polled_action'](owner, {'index': 2}, clock[0])
    assert not ns['_vnf_publish_polled_action'](current, {'index': 2}, clock[0])
    ns['_vnf_collect_request_poll']()
    result = ns['_vnf_request'].received_action
    assert result['index'] == 1 and result['_vnf_request_token'] is current['token']
    assert events == []  # An available action suppresses the obsolete waiting notice.
    ns['_vnf_request'].received_action = None
    ns['_vnf_collect_request_poll']()
    ns['_vnf_rearm_request_poll_boundary'](saved)  # consumed boundary cannot replay
    assert ns['_vnf_request'].received_action is None
    assert ns['_vnf_runtime'].request_poll_owner is current


@pytest.mark.parametrize('collected', [False, True])
def test_input_boundary_refetches_same_lease_with_a_new_owner(collected):
    ns, activate, clock, events, *rest = fixture('input')
    scope, owner = activate('owned')
    bridge = GameState()
    bridge.set_pending_request(dict(type='input_request', id='owned', prompt='Name?'))
    assert bridge.submit_action(dict(type='input', request_id='owned', text='Alex',
        instance_id=bridge.instance_id, reset_generation=bridge.reset_generation))[0]
    action = bridge.consume_action('owned')
    assert ns['_vnf_publish_polled_action'](owner, action, 101)
    if collected:
        ns['_vnf_collect_request_poll']()
    saved = boundary(ns)
    clock[0] = 101.5
    ns['_vnf_rearm_request_poll_boundary'](saved)
    current = ns['_vnf_runtime'].request_poll_owner
    assert current is not owner and not current['acquired']
    accepted = []
    ns['_vnf_accept_input_action'] = lambda value: accepted.append(value) or True
    # A previously collected payload still has its old token. The actual
    # consumer discards it instead of submitting input across the boundary.
    ns['_vnf_periodic_action_poll']()
    assert accepted == [] and ns['_vnf_request'].received_action is None
    assert ns['_vnf_request'].poll_deadline == saved['deadline']
    assert not ns['_vnf_publish_polled_action'](owner, action, clock[0])
    replay = bridge.consume_action('owned')
    assert replay == action  # Same nonce; the GET was never acknowledgement.
    assert ns['_vnf_publish_polled_action'](current, replay, clock[0])
    assert not ns['_vnf_publish_polled_action'](current, replay, clock[0])
    ns['_vnf_collect_request_poll']()
    result = ns['_vnf_request'].received_action
    assert result['text'] == 'Alex' and result['input_nonce'] == action['input_nonce']
    assert result['_vnf_request_token'] is current['token']
    assert bridge.get_input_result('owned')['status'] == 'pending'
    ns['_vnf_periodic_action_poll']()
    ns['_vnf_periodic_action_poll']()
    assert len(accepted) == 1 and accepted[0]['input_nonce'] == action['input_nonce']
    assert ns['_vnf_request'].received_action is None


@settings(max_examples=35, deadline=None)
@given(st.sampled_from(['finished', 'new_scope', 'new_request', 'clear', 'disable',
                       'context', 'location', 'serial', 'client', 'binding']),
       st.booleans())
def test_retired_or_replaced_invocation_never_inherits_mailbox(change, received):
    ns, activate, clock, events, *_, context = fixture()
    scope, owner = activate('owned')
    if received:
        assert ns['_vnf_publish_polled_action'](owner, {'index': 1}, clock[0])
    saved = boundary(ns)
    if change == 'finished': scope.finished = True
    elif change == 'new_scope': activate('owned')
    elif change == 'new_request': activate('new')
    elif change == 'clear': ns['_vnf_clear_active_request']()
    elif change == 'disable': ns['vnf_player'].enabled = False
    elif change == 'context': scope.poll_context = object()
    elif change == 'location': context.current = object()
    elif change == 'serial': ns['_vnf_runtime'].active_menu_serial += 1
    elif change == 'client': ns['_vnf_client']._closed = True
    elif change == 'binding': ns['_vnf_client']._cfg.shim_token = 'replacement'
    ns['_vnf_rearm_request_poll_boundary'](saved)
    assert not ns['_vnf_publish_polled_action'](owner, {'index': 2}, clock[0])
    ns['_vnf_collect_request_poll']()
    assert ns['_vnf_request'].received_action is None
