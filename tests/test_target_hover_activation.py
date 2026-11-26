"""Actual published target -> queue -> target-only SDK hover -> original binding gate."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from sdk_action_bindings import install
from test_modal_reachability import engine, controls

RECORDS = json.loads((Path(__file__).parent / 'fixtures/engine_target_hover.json').read_text())


def setup(version='7.5.2'):
    e = engine(); ns = e.ns; sdk = install(ns, version)
    scope = {}
    exec(RECORDS[version]['run']['source'], scope)
    ns['renpy'].run = scope['run']
    exec(RECORDS[version]['run_unhovered']['source'], scope)
    # Preserve the SDK Button/Input classes installed by the native type model.
    ns['renpy'].display.behavior.run = scope['run']
    ns['renpy'].display.behavior.run_unhovered = scope['run_unhovered']
    class EndInteraction(Exception): pass
    ns['_vnf_EndInteraction'] = EndInteraction
    ns['renpy'].display.core = NS(EndInteraction=EndInteraction)
    end_env = dict(renpy=ns['renpy'])
    exec(RECORDS[version]['end_interaction']['source'], end_env)
    ns['renpy'].end_interaction = end_env['end_interaction']
    ns['_vnf_client']._closed = False
    owner = e.add('owned', label='Sword')
    poller = NS(scope={}, copied_from=None)
    ns['renpy'].display.screen._current_screen = poller
    sdk.renpy.current_screen = ns['renpy'].current_screen
    owner.scope['selection'] = 'Potion'
    effects = []
    def use():
        effects.append(('use', ns['renpy'].current_screen().scope['selection']))
    owner.child.action = sdk.Function(use)
    owner.child.hovered = sdk.SetScreenVariable('selection', 'Sword')
    previous = NS(hovered=lambda: effects.append('wrong-hover'),
                  unfocus=lambda **kw: effects.append('wrong-unfocus'))
    focus = ns['renpy'].display.focus
    focus.get_focused = lambda: previous
    focus.change_focus = lambda *a, **kw: pytest.fail('No engine focus transition permitted')
    focus.set_focused = lambda *a, **kw: pytest.fail('No tooltip/TTS focus setter permitted')
    ns['_vnf_move_mouse'] = lambda *a: pytest.fail('No mouse warp permitted')
    def queue(nonce='target-hover'):
        iid = next(iid for label, iid in controls(e.publish()) if label == 'Sword')
        ns['_vnf_cmd_act']('act', dict(id=iid, nonce=nonce))
        assert ns['_vnf_runtime']._vnf_native_action_queue is not None
    def ending():
        return [row for row in e.p.events if row.get('nonce') == 'target-hover'
                and row.get('execution_pending') is False]
    def frame():
        ns['renpy'].display.focus.focus_list = []  # Actual take_focuses replaces this list.
        ns['_vnf_focus_snapshot_is_current'] = lambda: True
    return NS(e=e, ns=ns, sdk=sdk, owner=owner, poller=poller, effects=effects,
              previous=previous, queue=queue, ending=ending, frame=frame, end=EndInteraction)


@pytest.mark.parametrize('version', list(RECORDS))
def test_actual_public_target_uses_own_hover_in_native_scope_once(version):
    p = setup(version); p.queue()
    assert p.effects == [] and p.owner.scope['selection'] == 'Potion'
    p.ns['_vnf_execute_native_action_once']()
    assert p.effects == [] and p.owner.scope['selection'] == 'Sword'
    assert p.ending() == []
    p.frame()
    p.ns['_vnf_execute_native_action_once']()
    p.ns['_vnf_execute_native_action_once']()
    assert p.effects == [('use', 'Sword')]
    assert p.poller.scope == {} and p.ns['renpy'].current_screen() is p.poller
    assert p.ns['renpy'].display.focus.get_focused() is p.previous
    assert p.ending()[0]['success'] is True
    assert p.ending()[0]['target_hovered'] is True and p.ending()[0]['click_executed'] is True


@pytest.mark.parametrize('change', ['binding', 'label', 'disabled', 'covered', 'root',
                                  'timeline', 'epoch', 'context', 'node', 'disable', 'close', 'queue'])
def test_hover_mutation_never_launders_original_target(change):
    p = setup(); ns = p.ns; runtime = ns['_vnf_runtime']; original = p.owner.child.action
    newer = lambda: None
    def hover():
        p.effects.append('hover')
        if change == 'binding': original.callable = lambda: p.effects.append('wrong-target')
        elif change == 'label': p.owner.child.child.text = ['Other']
        elif change == 'disabled': p.owner.child.sensitive = False
        elif change == 'covered': p.e.add('cover', modal=True)
        elif change == 'root':
            p.e.layers['screens'].clear(); p.e.add('owned', label='Sword')
        elif change == 'timeline': runtime.timeline_serial += 1
        elif change == 'epoch': runtime.command_poll_epoch = object()
        elif change == 'context': p.e.p.contexts.append(NS(current='new-context'))
        elif change == 'node': p.e.p.contexts[-1].current = 'new-node'
        elif change == 'disable': ns['vnf_player'].enabled = False
        elif change == 'close': ns['_vnf_client']._closed = True
        else: ns['_vnf_queue_native_click'](newer, 'New', 'owned',
            native_locator=ns['_vnf_button_locator'](p.owner.child, 'owned'))
    p.owner.child.hovered = hover
    p.queue(); ns['_vnf_execute_native_action_once']()
    if change in ('binding', 'label', 'disabled', 'covered', 'root'):
        p.frame(); ns['_vnf_execute_native_action_once']()
    assert p.effects == ['hover']
    assert len(p.ending()) == 1 and p.ending()[0]['success'] is False
    assert p.ending()[0]['click_executed'] is False
    assert ns['renpy'].current_screen() is p.poller
    if change == 'queue': assert runtime._vnf_native_action_queue is newer


@pytest.mark.parametrize('value', [False, 0, 'hover-return'])
def test_sdk_run_non_none_hover_result_ends_without_click(value):
    p = setup(); p.owner.child.hovered = [lambda: value, lambda: None]
    p.queue()
    with pytest.raises(p.end) as raised: p.ns['_vnf_execute_native_action_once']()
    assert raised.value.args == (value,) and p.effects == []
    assert len(p.ending()) == 1
    assert p.ending()[0]['reason'] == 'target_hover_ended_interaction'
    assert p.ending()[0]['success'] is False and p.ending()[0]['click_executed'] is False


@pytest.mark.parametrize('base', [Exception, BaseException])
def test_hover_control_unwind_restores_scope_without_claiming_click(base):
    p = setup()
    class NativeUnwind(base): pass
    p.ns['_VNF_CONTROL_EXCEPTIONS'] = (NativeUnwind,)
    def hover(): raise NativeUnwind()
    p.owner.child.hovered = hover
    p.queue()
    with pytest.raises(NativeUnwind): p.ns['_vnf_execute_native_action_once']()
    assert p.effects == [] and p.ns['renpy'].current_screen() is p.poller
    assert p.ns['renpy'].display.screen.current_screen_stack == []
    assert p.ending()[0]['success'] is False and p.ending()[0]['click_executed'] is False


def test_deferred_sdk_restart_rebuild_cannot_use_old_computed_argument():
    p = setup(); ns = p.ns; effects = []
    def use(value): effects.append(value)
    old = p.sdk.Function(use, 'Potion')
    p.owner.child.action = old
    p.queue()
    original_locator = ns['_vnf_runtime']._vnf_pending_click['native_locator']
    ns['_vnf_execute_native_action_once']()
    # SetScreenVariable requested a restart; the old Function still contains Potion.
    assert old.args == ('Potion',) and p.owner.scope['selection'] == 'Sword'
    assert ns['_vnf_runtime']._vnf_pending_click['native_locator'] is original_locator
    for _ in range(3): ns['_vnf_execute_native_action_once']()
    assert effects == [] and p.ending() == []
    p.owner.child.action = p.sdk.Function(use, p.owner.scope['selection'])
    p.frame(); ns['_vnf_execute_native_action_once']()
    assert effects == [] and p.ending()[0]['reason'] == 'binding_changed'
    # A genuinely fresh publication/decision can select the now-Sword binding.
    p.queue(nonce='fresh-choice'); ns['_vnf_execute_native_action_once'](); p.frame()
    ns['_vnf_execute_native_action_once']()
    assert effects == ['Sword']


def test_stage_waits_for_rendered_snapshot_and_times_out_without_replaying_hover():
    p = setup(); ns = p.ns; hover_calls = []
    p.owner.child.hovered = lambda: hover_calls.append('own')
    p.queue(); ns['_vnf_execute_native_action_once']()
    ns['renpy'].display.focus.focus_list = []
    ns['_vnf_focus_snapshot_is_current'] = lambda: False
    for _ in range(3): ns['_vnf_execute_native_action_once']()
    assert hover_calls == ['own'] and p.effects == [] and p.ending() == []
    p.e.p.env['now'] += 5.01
    ns['_vnf_execute_native_action_once']()
    assert p.ending()[0]['reason'] == 'target_activation_frame_timeout'
    assert p.ending()[0]['click_executed'] is False
    assert ns['_vnf_runtime']._vnf_native_action_queue is None
    p.frame(); ns['_vnf_execute_native_action_once']()
    assert hover_calls == ['own'] and p.effects == []


def test_actual_timeline_cancellation_retires_staged_child_without_replaying_it():
    from test_shim_static import exec_shim_nodes, function_node, parse_shim_python
    p = setup(); ns = p.ns
    exec_shim_nodes([function_node(parse_shim_python(), '_vnf_cancel_unexecuted_native_actions')], ns)
    ns['_vnf_remember_command_result'] = lambda *a: None
    p.queue(); ns['_vnf_execute_native_action_once']()
    ns['_vnf_cancel_unexecuted_native_actions']('owned load')
    p.frame(); ns['_vnf_execute_native_action_once']()
    assert p.effects == [] and p.ending()[0]['reason'] == 'timeline_superseded'
    assert ns['_vnf_runtime']._vnf_pending_click is None


def test_native_queue_replacement_refuses_and_preserves_original_hover_and_click():
    p = setup(); ns = p.ns; calls = []
    p.owner.child.hovered = lambda: calls.append('old-hover')
    p.queue(); ns['_vnf_execute_native_action_once']()
    other = p.e.add('other', label='Other')
    other.child.action = lambda: calls.append('new-click')
    locator = ns['_vnf_button_locator'](other.child, 'other', root=other)
    with pytest.raises(ValueError, match='another native action'):
        ns['_vnf_queue_native_click'](other.child.action, 'Other', 'other', native_locator=locator)
    p.frame(); ns['_vnf_execute_native_action_once'](); ns['_vnf_execute_native_action_once']()
    assert calls == ['old-hover'] and p.effects == [('use', 'Potion')]
    assert len(p.ending()) == 1 and p.ending()[0]['success'] is True


def test_hover_entering_game_menu_never_confirms_original_click_navigation():
    p = setup(); ns = p.ns
    def hover():
        p.e.p.contexts.append(NS(current='owned-child', _menu=True))
        p.e.add('menu')
        ns['renpy'].context = lambda: p.e.p.contexts[-1]
        ns['_vnf_focus_snapshot_is_current'] = lambda: True
        ns['_vnf_observe_native_menu_entry']()
    p.owner.child.hovered = hover
    p.queue(); ns['_vnf_execute_native_action_once']()
    assert p.effects == []
    assert len(p.ending()) == 1 and p.ending()[0]['success'] is False
    assert p.ending()[0]['reason'] == 'target_activation_changed'
    assert not any(row.get('navigation_entered') for row in p.e.p.events)


def test_actual_disable_enable_setter_cannot_revive_staged_hover():
    from test_shim_static import exec_shim_nodes, function_node, parse_shim_python
    p = setup(); ns = p.ns
    exec_shim_nodes([function_node(parse_shim_python(), '_vnf_set_config_key')], ns)
    # Preference application is outside this test; retain the actual setter's
    # enabled assignment/token retirement and the actual staged consumer.
    ns['_vnf_validate_setting'] = lambda key, value, **kw: value
    for name in ('_vnf_retire_request_poll', '_vnf_release_choice_scroll',
                 '_vnf_restore_turbo', '_vnf_disable_fast_forward', '_vnf_pref_restore_all',
                 '_vnf_refresh_dialogue_advance_preferences'):
        ns[name] = lambda: None
    ns['_vnf_release_mouse_claim'] = lambda *a, **kw: None
    ns['_vnf_live_request_poll_scope'] = lambda: None
    ns['vnf_player'].fast_forward = ns['vnf_player'].turbo = False
    p.queue(); ns['_vnf_execute_native_action_once']()
    stage = ns['_vnf_runtime']._vnf_pending_click['_target_activation']
    assert type(stage) is dict
    ns['_vnf_set_config_key']('enabled', False)
    p.owner.scope['selection'] = 'Potion'  # Viewer state may change while disabled.
    ns['_vnf_set_config_key']('enabled', True)
    assert ns['_vnf_runtime'].poll_enabled_token is not stage['enabled_token']
    p.frame(); ns['_vnf_execute_native_action_once']()
    assert p.effects == [] and p.ending()[0]['reason'] == 'target_activation_changed'


@pytest.mark.parametrize('version', list(RECORDS))
def test_exact_sdk_focus_method_runs_target_hover_but_also_visual_side_effects(version):
    p = setup(version); marks = []
    # Execute the exact SDK method on an owned receiver, never an engine loop.
    class Base:
        def focus(self, default=False): marks.append('base-focus')
    body = RECORDS[version]['focus']['source']
    env = {'run': p.ns['renpy'].run, 'Base': Base}
    exec('class Button(Base):\n' + ''.join('    '+line+'\n' for line in body.splitlines()), env)
    b = env['Button'](); b.hovered = lambda: marks.append('target-hover')
    b.role = ''; b.child = None; b.set_transform_event = marks.append
    b.focus()
    assert marks == ['base-focus', 'target-hover', 'hover']


@settings(max_examples=20, deadline=None)
@given(st.lists(st.sampled_from(['same', 'change', 'disable', 'cover']), min_size=1, max_size=6))
def test_generated_hover_side_effects_preserve_selected_binding(operations):
    p = setup()
    def hover():
        p.effects.append('hover')
        p.owner.scope['selection'] = 'Sword'
        for op in operations:
            if op == 'change': p.owner.child.action.callable = lambda: p.effects.append('wrong')
            elif op == 'disable': p.owner.child.sensitive = False
            elif op == 'cover': p.e.add('cover', modal=True)
    p.owner.child.hovered = hover
    p.queue(); p.ns['_vnf_execute_native_action_once']()
    p.frame(); p.ns['_vnf_execute_native_action_once']()
    admitted = all(op == 'same' for op in operations)
    assert p.effects == ['hover'] + ([('use', 'Sword')] if admitted else [])
    assert p.ending()[0]['success'] is admitted
