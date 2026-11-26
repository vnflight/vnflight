"""Exact SDK CaptureFocus/ToggleFocus under the real queued native executor."""
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_target_hover_activation import setup
from test_shim_static import exec_shim_nodes, shim_nodes


RECORDS = json.loads((Path(__file__).parent / 'fixtures/engine_capture_focus.json').read_text())
VERSIONS = ('7.5.2', '8.5.2')


def focus_setup(version='7.5.2', factory=setup):
    p = factory(version)
    exec_shim_nodes(shim_nodes('_vnf_is_load_success_exception'), p.ns)
    p.owner.child.hovered = None
    p.ns['renpy'].config.screen_width = 800
    p.ns['renpy'].config.screen_height = 600
    api = ModuleType('owned_sdk_focus')
    api.__dict__.update(vars(p.ns['renpy'].display.focus))
    api.__dict__.update(renpy=p.ns['renpy'], focus_storage={}, argument=object())
    actions = dict(renpy=p.sdk.renpy, Action=p.sdk.Action, DictEquality=p.sdk.DictEquality)
    for row in RECORDS[version]:
        target = actions if row['name'] in ('CaptureFocus', 'ToggleFocus') else api.__dict__
        exec(compile(row['source'], row['path'], 'exec'), target)
    p.ns['renpy'].display.focus = api
    for name in ('capture_focus', 'clear_capture_focus', 'get_focus_rect'):
        setattr(p.sdk.renpy, name, getattr(api, name))
    p.capture, p.toggle = actions['CaptureFocus'], actions['ToggleFocus']
    p.ns['renpy'].store.CaptureFocus = p.capture
    p.ns['renpy'].store.ToggleFocus = p.toggle
    p.ns['_vnf_runtime'].action_binding_types = p.ns['_vnf_capture_sdk_action_types']()
    p.scene = p.ns['renpy'].exports.scene_lists()
    p.ns['renpy'].game.context().scene_lists = p.scene
    p.scene.focused = p.previous
    p.argument = api.argument
    p.focus = api
    p.rect = (100, 150, 160, 40)
    p.entry = api.Focus(p.owner.child, object(), *p.rect, p.owner)
    api.focus_list = [p.entry]
    p.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    p.execute = p.ns['_vnf_execute_native_action_once']
    return p


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('family', ['capture', 'toggle'])
def test_choice_uses_same_selected_focus_action_plan(version, family):
    from test_choice_hover_activation import choice
    p = focus_setup(version, factory=choice)
    hovers = []
    p.owner.child.hovered = p.sdk.Function(lambda: hovers.append(True))
    p.owner.child.action = [getattr(p, family)('dropdown'), p.action]
    # The previously focused widget must not supply the choice's popup anchor.
    p.focus.focus_list.append(p.focus.Focus(p.previous, p.argument, 20, 30, 80, 25, p.poller))
    p.arm(); p.tick()
    assert p.focus.get_focus_rect('dropdown') == p.rect
    assert p.scene.focused is p.previous and p.focus.argument is p.argument
    assert p.e.p.ends == [2] and p.ending()[0]['success'] is True
    assert hovers == [] and p.effects == []


def test_choice_focus_plan_refuses_before_setup_or_other_actions_without_geometry():
    from test_choice_hover_activation import choice
    p = focus_setup(factory=choice)
    p.owner.child.action = [p.sdk.Function(lambda: p.effects.append('before')),
                            p.capture('dropdown'), p.action]
    p.menu['pre_sets'] = {1: [('owned_flag', 1)]}
    p.ns['renpy'].store.owned_flag = 0
    applied = []
    apply = p.ns['_vnf_choice_setup_apply']
    def track(*args):
        applied.append(True)
        return apply(*args)
    p.ns['_vnf_choice_setup_apply'] = track
    # Clipped rows remain actable normally; only the focus-dependent action
    # needs a proven rectangle before anything can execute.
    p.focus.focus_list = []
    p.arm(); p.tick()
    assert p.ns['renpy'].store.owned_flag == 0
    assert p.effects == [] and p.focus.focus_storage == {} and p.e.p.ends == []
    assert applied == []
    assert p.ending()[0]['success'] is False


def test_choice_focus_loss_during_action_list_does_not_run_return():
    from test_choice_hover_activation import choice
    p = focus_setup(factory=choice)
    def replace_screen():
        p.effects.append('earlier action')
        p.focus.focus_list = []
    p.owner.child.action = [p.sdk.Function(replace_screen), p.capture('dropdown'), p.action]
    p.arm(); p.tick()
    assert p.effects == ['earlier action'] and p.focus.focus_storage == {}
    assert p.e.p.ends == [] and p.ending()[0]['success'] is False
    assert 'earlier actions may have run' in p.ending()[0]['error']


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('family', ['capture', 'toggle'])
def test_actual_sdk_action_captures_selected_target_without_focusing_it(version, family):
    p = focus_setup(version)
    p.owner.child.action = getattr(p, family)('dropdown')
    p.queue(); p.execute()
    assert p.focus.get_focus_rect('dropdown') == p.rect
    assert p.scene.focused is p.previous and p.focus.argument is p.argument
    assert p.ending()[0]['success'] is True and p.effects == []
    assert p.ns['renpy'].current_screen() is p.poller


@pytest.mark.parametrize('version', VERSIONS)
def test_exact_type_name_contract_accepts_rebuild_and_refuses_changed_name(version):
    p = focus_setup(version)
    for cls in (p.capture, p.toggle):
        first = cls('dropdown')
        record = p.ns['_vnf_capture_action_binding'](first)
        assert p.ns['_vnf_assess_action_binding'](record, cls('dropdown')) == 'matched'
        assert p.ns['_vnf_assess_action_binding'](record, cls('other')) == 'changed'
        class Custom(cls): pass
        assert p.ns['_vnf_action_binding_fields'](Custom('dropdown')) is None
    p.owner.child.action = p.capture('dropdown')
    p.queue(); p.owner.child.action = p.capture('other'); p.execute()
    assert p.focus.focus_storage == {}
    assert p.ending()[0]['reason'] == 'binding_changed'


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'stale', 'offscreen', 'zero',
                                 'nan', 'wrong_owner', 'no_screen_field'])
def test_missing_target_geometry_refuses_before_any_mixed_list_effects(fault):
    p = focus_setup()
    p.owner.child.action = [p.sdk.Function(lambda:p.effects.append('before')), p.capture('dropdown')]
    p.queue()
    if fault == 'missing': p.focus.focus_list = []
    elif fault == 'duplicate': p.focus.focus_list.append(p.entry)
    elif fault == 'stale': p.ns['_vnf_focus_snapshot_is_current'] = lambda: False
    elif fault == 'offscreen': p.entry.x = 900
    elif fault == 'zero': p.entry.w = 0
    elif fault == 'nan': p.entry.x = float('nan')
    elif fault == 'wrong_owner': p.entry.screen = p.poller
    else: del p.entry.screen
    p.execute()
    assert p.effects == [] and p.focus.focus_storage == {}
    assert p.ending()[0]['success'] is False
    # A stale frame is now rejected by the shared control reachability guard,
    # before the action-specific CaptureFocus geometry check.
    assert p.ending()[0]['reason'] == ('control_unavailable' if fault == 'stale'
                                     else 'target_focus_unavailable')
    assert p.scene.focused is p.previous and p.focus.argument is p.argument


@pytest.mark.parametrize('version', VERSIONS)
def test_toggle_clear_needs_no_target_rectangle_but_second_toggle_does(version):
    p = focus_setup(version)
    p.focus.focus_storage['dropdown'] = (1, 2, 3, 4)
    p.owner.child.action = p.toggle('dropdown')
    p.queue(); p.focus.focus_list = []; p.execute()
    assert p.focus.get_focus_rect('dropdown') is None
    assert p.ending()[0]['success'] is True
    q = focus_setup(version)
    q.focus.focus_storage['dropdown'] = (1, 2, 3, 4)
    q.owner.child.action = [q.toggle('dropdown'), q.toggle('dropdown')]
    q.queue(); q.focus.focus_list = []; q.execute()
    assert q.focus.get_focus_rect('dropdown') == (1, 2, 3, 4)
    assert q.ending()[0]['reason'] == 'target_focus_unavailable'


@pytest.mark.parametrize('version', VERSIONS)
def test_mixed_list_order_last_non_none_and_siblings_outside_target_focus_scope(version):
    p = focus_setup(version); seen = []
    def sibling(value):
        seen.append((p.scene.focused, p.focus.argument, p.focus.get_focus_rect('dropdown')))
        return value
    p.owner.child.action = [p.sdk.Function(sibling, False), [p.capture('dropdown'),
        p.sdk.Function(sibling, None), p.toggle('dropdown'), p.capture('dropdown')]]
    p.queue()
    with pytest.raises(p.end) as raised: p.execute()
    assert raised.value.args == (False,)
    assert seen == [(p.previous, p.argument, None), (p.previous, p.argument, p.rect)]
    assert p.focus.get_focus_rect('dropdown') == p.rect
    assert p.scene.focused is p.previous and p.focus.argument is p.argument
    assert p.ending()[0]['success'] is True


@pytest.mark.parametrize('error_type', [RuntimeError, BaseException])
def test_exact_capture_child_restores_raw_native_fields_on_error(error_type):
    p = focus_setup(); native_capture = p.sdk.renpy.capture_focus
    def interrupted(name):
        native_capture(name)
        raise error_type('owned interruption')
    p.sdk.renpy.capture_focus = interrupted
    p.owner.child.action = p.capture('dropdown'); p.queue()
    with pytest.raises(error_type): p.execute()
    assert p.focus.get_focus_rect('dropdown') == p.rect
    assert p.scene.focused is p.previous and p.focus.argument is p.argument
    assert p.ns['renpy'].current_screen() is p.poller
    assert p.ending()[0]['success'] is False


def test_geometry_lost_after_prior_sibling_is_reported_as_partial_not_unexecuted():
    p = focus_setup()
    def lose_geometry():
        p.effects.append('before'); p.focus.focus_list = []
    p.owner.child.action = [p.sdk.Function(lose_geometry), p.capture('dropdown'),
                           p.sdk.Function(lambda:p.effects.append('after'))]
    p.queue(); p.execute()
    assert p.effects == ['before'] and p.focus.focus_storage == {}
    assert p.ending()[0]['reason'] == 'target_focus_unavailable'
    assert 'earlier actions may have run' in p.ending()[0]['error']


def test_target_capture_hover_stages_once_then_click_captures_fresh_rectangle():
    p = focus_setup()
    p.owner.child.hovered = p.capture('hover')
    p.owner.child.action = p.capture('click')
    p.queue(); p.execute()
    assert p.focus.get_focus_rect('hover') == p.rect
    assert p.focus.get_focus_rect('click') is None and p.ending() == []
    p.focus.focus_list = [p.entry]  # A distinct completed native frame.
    p.entry.y = 170
    p.execute()
    assert p.focus.get_focus_rect('hover') == p.rect
    assert p.focus.get_focus_rect('click') == (100, 170, 160, 40)
    assert p.ending()[0]['success'] is True


def test_arbitrary_sibling_intentional_focus_change_is_not_undone():
    p = focus_setup(); new_focus, new_arg = object(), object()
    def intentional_change():
        p.scene.focused, p.focus.argument = new_focus, new_arg
    p.owner.child.action = [p.sdk.Function(intentional_change), p.capture('dropdown')]
    p.queue(); p.execute()
    assert p.focus.get_focus_rect('dropdown') == p.rect
    assert p.scene.focused is new_focus and p.focus.argument is new_arg


def test_native_control_flow_restores_only_temporary_focus_fields():
    p = focus_setup(); native_capture = p.sdk.renpy.capture_focus
    def native_leave(name):
        native_capture(name)
        raise p.end('owned-capture-return')
    p.sdk.renpy.capture_focus = native_leave
    p.owner.child.action = [p.capture('dropdown'), p.sdk.Function(lambda:p.effects.append('after'))]
    p.queue()
    with pytest.raises(p.end): p.execute()
    assert p.focus.get_focus_rect('dropdown') == p.rect and p.effects == []
    assert p.scene.focused is p.previous and p.focus.argument is p.argument
    assert p.ns['renpy'].current_screen() is p.poller
    assert p.ending()[0]['success'] is True


def test_sdk6_feature_absence_does_not_change_ordinary_native_actions():
    p = setup('6.99.12'); p.owner.child.hovered = None
    assert RECORDS['6.99.12']['feature_absent'] is True
    assert all(not isinstance(entry, tuple) or entry[1] != 'CaptureFocus'
               for entry in p.ns['_vnf_runtime'].action_binding_types.values())
    p.queue(); p.execute = p.ns['_vnf_execute_native_action_once']; p.execute()
    assert p.effects == [('use', 'Potion')] and p.ending()[0]['success'] is True


def test_deep_non_focus_list_remains_native_passthrough():
    p = focus_setup()
    action = p.sdk.Function(lambda:p.effects.append('ordinary'))
    for _ in range(30): action = [action]
    plan, error = p.ns['_vnf_prepare_focus_actions'](action, p.owner.child, p.owner)
    assert plan is None and error is None
    p.ns['_vnf_run_button_action'](action, p.owner, plan)
    assert p.effects == ['ordinary']


def test_shared_sublist_is_counted_per_occurrence_for_toggle_preflight():
    p = focus_setup(); p.focus.focus_storage['dropdown'] = (1, 2, 3, 4)
    shared = [p.toggle('dropdown')]
    p.owner.child.action = [shared, shared]
    p.queue(); p.focus.focus_list = []; p.execute()
    assert p.focus.get_focus_rect('dropdown') == (1, 2, 3, 4)
    assert p.ending()[0]['reason'] == 'target_focus_unavailable'


@settings(max_examples=25, deadline=None)
@given(st.lists(st.sampled_from(['capture', 'toggle']), min_size=1, max_size=7), st.booleans())
def test_generated_capture_clear_order_preserves_native_storage(operations, initially_present):
    p = focus_setup(); expected = (1, 2, 3, 4) if initially_present else None
    if initially_present: p.focus.focus_storage['dropdown'] = expected
    p.owner.child.action = [getattr(p, op)('dropdown') for op in operations]
    for op in operations:
        expected = p.rect if op == 'capture' or expected is None else None
    p.queue(); p.execute()
    assert p.focus.get_focus_rect('dropdown') == expected
    assert p.scene.focused is p.previous and p.focus.argument is p.argument
    assert p.ending()[0]['success'] is True
