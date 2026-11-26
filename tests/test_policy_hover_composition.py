"""Cross-component dispatch boundaries, not inferred hover success."""
import copy

import pytest

from test_action_binding_policy import Opaque
from test_action_binding_revision import surface
from test_selected_binding_surface import public_client, chosen_number
from test_target_hover_activation import setup
from test_tooltip_widget_identity import composite_source
from vnflight import handlers


@pytest.mark.parametrize('kind', ['known', 'opaque'])
@pytest.mark.parametrize('strict', [False, True])
def test_hover_stage_does_not_count_or_claim_dispatch(kind, strict):
    p = setup()
    ns = p.ns
    ns['vnf_player'].strict_action_bindings = strict
    if kind == 'opaque':
        p.owner.child.action = Opaque(p.effects, 'opaque-click')
    p.queue()
    runtime = ns['_vnf_runtime']
    before = copy.deepcopy(runtime.action_binding_counts)
    ns['_vnf_execute_native_action_once']()
    if strict and kind == 'opaque':
        assert p.owner.scope['selection'] == 'Potion' and p.effects == []
        receipt = p.ending()[0]
        assert receipt['reason'] == 'binding_unproven'
        assert 'binding_validation' not in receipt and 'target_hovered' not in receipt
        assert runtime.action_binding_counts['binding_unproven_refusals'] == 1
        assert runtime.action_binding_counts['unverified_executions'] == 0
        return
    assert runtime.action_binding_counts == before
    assert runtime._vnf_native_menu_entries == [] and p.ending() == []
    assert p.effects == [] and p.owner.scope['selection'] == 'Sword'
    p.frame()
    ns['_vnf_execute_native_action_once']()
    receipt = p.ending()[0]
    assessment = 'unverified' if kind == 'opaque' else 'matched'
    assert receipt['binding_validation'] == assessment
    assert receipt['target_hovered'] is True and receipt['click_executed'] is True
    assert receipt['binding_counts'][assessment + '_executions'] == 1
    assert p.effects == (['opaque-click'] if kind == 'opaque' else [('use', 'Sword')])
    after = copy.deepcopy(runtime.action_binding_counts)
    ns['_vnf_execute_native_action_once']()
    assert len(p.ending()) == 1 and runtime.action_binding_counts == after


def test_changed_binding_after_hover_counts_only_refusal():
    p = setup()
    p.queue()
    p.ns['_vnf_execute_native_action_once']()
    p.owner.child.action.callable = lambda: p.effects.append('wrong')
    p.frame()
    p.ns['_vnf_execute_native_action_once']()
    receipt = p.ending()[0]
    assert receipt['reason'] == 'binding_changed'
    assert receipt['target_hovered'] is True and receipt['click_executed'] is False
    assert 'binding_validation' not in receipt and p.effects == []
    assert receipt['binding_counts'] == dict(matched_executions=0, unverified_executions=0,
        binding_changed_refusals=1, binding_unproven_refusals=0)


@pytest.mark.parametrize('selected_changes', [False, True])
def test_actual_public_number_ignores_known_neighbor_revision_not_selected_revision(selected_changes):
    e, sdk, root, use, effects = surface()
    neighbor = e.add('hud', label='Map')
    composite_source(neighbor.child, ('owned-hud.rpy', 20))
    neighbor.child.action = sdk.Function(use, 'neighbor-A')
    e.publish()
    ctx, commands = public_client(e)
    number = chosen_number(ctx, 'Use')
    old = {row['id']: row['binding_revision'] for row in
           e.p.bridge.get_state()['game_state']['interactions']}
    neighbor.child.action = sdk.Function(use, 'neighbor-B')
    if selected_changes:
        root.child.action = sdk.Function(use, 'selected-B')
    e.publish()
    current = {row['id']: row['binding_revision'] for row in
               e.p.bridge.get_state()['game_state']['interactions']}
    assert current['hud:Map'] != old['hud:Map']  # Genuine publication churn under the new policy.
    result = handlers.handle_act(ctx, {'target': number, 'wait': False})
    if selected_changes:
        assert not result.get('ok') and commands == [] and effects == []
        return
    assert result.get('ok') and len(commands) == 1
    command = e.p.bridge.consume_command()
    assert command is not None
    e.ns['_vnf_cmd_act']('act', dict(command['args'], nonce=command['nonce']))
    e.ns['_vnf_execute_native_action_once']()
    assert effects == ['Potion']


@pytest.mark.parametrize('phase', ['preflight', 'during_run', 'valid'])
def test_focus_geometry_failure_counts_only_started_invocation(phase):
    from test_native_focus_actions import focus_setup
    p = focus_setup()
    def preceding():
        p.effects.append('preceding')
        if phase == 'during_run':
            p.focus.focus_list = []
    p.owner.child.action = [p.sdk.Function(preceding), p.capture('selected-anchor')]
    p.queue()
    if phase == 'preflight':
        p.focus.focus_list = []
    p.execute()
    receipt = p.ending()[0]
    counts = p.ns['_vnf_runtime'].action_binding_counts
    if phase == 'preflight':
        assert p.effects == [] and p.focus.focus_storage == {}
        assert receipt['reason'] == 'target_focus_unavailable'
        assert 'binding_validation' not in receipt
        assert counts['matched_executions'] == counts['unverified_executions'] == 0
    else:
        assert p.effects == ['preceding']
        assert counts['matched_executions'] == 1 and counts['unverified_executions'] == 0
        assert receipt['binding_validation'] == 'matched'
        assert receipt['binding_counts']['matched_executions'] == 1
        if phase == 'during_run':
            assert receipt['success'] is False and 'earlier actions may have run' in receipt['error']
            assert p.focus.focus_storage == {}
        else:
            assert receipt['success'] is True and p.focus.focus_storage['selected-anchor'] == p.rect
    before = copy.deepcopy(counts)
    p.execute()
    assert p.ns['_vnf_runtime'].action_binding_counts == before and len(p.ending()) == 1


def test_focus_capture_hover_is_not_counted_as_selected_click():
    from test_native_focus_actions import focus_setup
    p = focus_setup()
    p.owner.child.hovered = p.capture('hover-anchor')
    p.queue()
    p.execute()
    assert p.focus.focus_storage['hover-anchor'] == p.rect
    assert p.effects == [] and p.ending() == []
    assert p.ns['_vnf_runtime'].action_binding_counts['matched_executions'] == 0
    assert p.ns['_vnf_runtime']._vnf_native_menu_entries == []
    p.focus.focus_list = [p.entry]
    p.execute()
    assert p.effects == [('use', 'Potion')]
    assert p.ending()[0]['target_hovered'] is True and p.ending()[0]['click_executed'] is True
    assert p.ending()[0]['binding_counts']['matched_executions'] == 1
