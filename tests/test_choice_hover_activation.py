"""Menu choices execute their validated click without extra hover staging."""
from types import SimpleNamespace as NS

import pytest

from test_autoskip_handover import EngineSignal
from test_shim_static import exec_shim_nodes, shim_nodes
from test_target_hover_activation import RECORDS, setup


def choice(version='7.5.2'):
    p = setup(version)
    ns, r, runtime = p.ns, p.ns['renpy'], p.ns['_vnf_runtime']
    exec_shim_nodes(shim_nodes('_vnf_begin_observation', '_vnf_execute_observation'), ns)
    p.sdk.renpy.exports = NS(in_fixed_rollback=lambda: False, roll_forward_info=lambda: None)
    action = p.sdk.ChoiceReturn('Sword', 2, location=r.game.context().current)
    p.owner.child.action = [p.owner.child.action, action]
    p.owner.child._location = ('owned-choice.rpy', 20)
    p.owner.widgets = {'selected': p.owner.child}
    p.owner.scope['items'] = [NS(action=action)]
    menu = dict(req_id='owned-menu-request', value_map={1: 2}, choices=[dict(index=1, label='Sword', _native_choice_ordinal=0)],
        frame=dict(items=[('Sword', action)], location=r.game.context().current),
        native_input=(runtime.active_menu_serial, runtime.timeline_serial,
                      r.game.context(), len(r.game.contexts), [action], dict(screen='owned', layer='screens')))
    ns['_vnf_current_menu_context'][0] = menu
    runtime._vnf_current_interactions = [dict(id='owned-choice', index=1, source='choice',
                                               choice_index=1, display_label='Sword')]
    runtime._vnf_choice_pre_sets = {}
    runtime._vnf_choice_pre_resolve_steps = {}
    req = ns['_vnf_request']
    req.request_id, req.value_map, req.external_mode = 'owned-menu-request', {1: 2}, True
    ns['vnf_player'].allow_user_override = False
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    ns['_vnf_choice_scroll_guard'] = lambda: True
    ns['_vnf_move_mouse'] = lambda *args: None  # Existing choice completion parks its pointer.
    ns['_vnf_client']._closed = False
    p.menu, p.action = menu, action
    p.arm = lambda: ns['_vnf_cmd_act']('act', dict(index=1, nonce='target-hover'))
    p.tick = ns['_vnf_execute_observation']
    p.finish = ns['_vnf_finish_observation']
    return p


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_external_choice_runs_only_click_once_in_own_scope(version):
    p = choice(version)
    hovers = []
    p.owner.child.hovered = p.sdk.Function(lambda: hovers.append('hover'))
    p.owner.child.unhovered = p.sdk.Function(lambda: hovers.append('unhover'))
    p.arm(); p.tick()
    assert p.effects == [('use', 'Potion')] and p.e.p.ends == [2]
    p.frame(); p.tick(); p.tick()
    assert p.effects == [('use', 'Potion')] and p.e.p.ends == [2]
    assert hovers == []
    assert len(p.ending()) == 1 and p.ending()[0]['success'] is True
    assert 'target_hovered' not in p.ending()[0]
    assert p.ns['renpy'].current_screen() is p.poller
    assert p.ns['renpy'].display.focus.get_focused() is p.previous


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_sdk_focused_choice_does_not_repeat_hover(version):
    p = choice(version); calls = []
    p.owner.child.hovered = [p.sdk.Function(lambda: calls.append('hover')),
                              p.owner.child.hovered]
    class Base(type(p.owner.child)):
        def focus(self, default=False):
            pass
    scope = dict(Base=Base, run=p.ns['renpy'].run)
    exec('class Button(Base):\n' + ''.join('    '+line+'\n' for line in RECORDS[version]['focus']['source'].splitlines()), scope)
    widget = p.owner.child
    widget.role, widget.set_transform_event = '', lambda event: None
    widget.child.set_transform_event = lambda event: None
    original_type = type(widget)
    widget.__class__ = scope['Button']
    try:
        p.ns['_vnf_run_button_action'](lambda: widget.focus(), p.owner)
    finally:
        widget.__class__ = original_type
    p.ns['renpy'].display.focus.get_focused = lambda: widget
    p.arm(); p.tick()
    assert calls == ['hover'] and p.effects == [('use', 'Sword')] and p.e.p.ends == [2]


@pytest.mark.parametrize('change', ['disabled', 'covered', 'owner', 'context', 'timeline'])
def test_choice_still_refuses_unreachable_or_retired_owner_without_hover(change):
    p = choice(); ns, runtime = p.ns, p.ns['_vnf_runtime']; calls = []
    p.owner.child.hovered = p.sdk.Function(lambda: calls.append('hover'))
    p.arm()
    if change == 'disabled': p.owner.child.sensitive = False
    elif change == 'covered': p.e.add('cover', modal=True)
    elif change == 'owner': p.e.layers['screens'].clear(); p.e.add('owned', label='Sword')
    elif change == 'context': p.e.p.contexts.append(NS(current='child'))
    elif change == 'timeline': runtime.timeline_serial += 1
    p.frame(); p.tick()
    assert calls == [] and p.effects == [] and p.e.p.ends == []
    assert not any(row['success'] for row in p.ending())


@pytest.mark.parametrize('outcome', ['return', 'control', 'game_error'])
def test_hover_callback_never_becomes_choice_setup(outcome):
    p = choice(); calls = []
    def hover():
        calls.append('hover')
        if outcome == 'control': raise EngineSignal()
        if outcome == 'game_error': raise ValueError('Owned hover failure')
        return 'hover-result'
    p.owner.child.hovered = p.sdk.Function(hover)
    p.arm(); p.tick()
    p.frame(); p.tick()
    assert calls == [] and p.effects == [('use', 'Potion')]
    assert p.e.p.ends == [2]
    assert len(p.ending()) == 1 and p.ending()[0]['success'] is True


@pytest.mark.parametrize('outcome', ['return', 'control', 'game_error'])
def test_click_callback_keeps_native_result_and_error_semantics(outcome):
    p = choice(); calls = []
    def click():
        calls.append('click')
        if outcome == 'control': raise EngineSignal()
        if outcome == 'game_error': raise ValueError('Owned click failure')
        return 'callback-result'
    p.owner.child.action = [p.sdk.Function(click), p.action]
    p.arm()
    if outcome == 'control':
        with pytest.raises(EngineSignal): p.tick()
    elif outcome == 'game_error':
        with pytest.raises(ValueError, match='Owned click failure'): p.tick()
    else:
        p.tick()
    p.tick()
    assert calls == ['click']
    assert p.e.p.ends == ([2] if outcome == 'return' else [])
    assert len(p.ending()) == 1
    assert p.ending()[0]['success'] is (outcome != 'game_error')


@pytest.mark.parametrize('retire_request', [False, True])
def test_choice_click_does_not_claim_unhover_when_request_retires(retire_request):
    p = choice(); calls = []
    def use():
        calls.append('click-start')
        if retire_request:
            p.ns['_vnf_clear_active_request']()
        calls.append('click-end')
    p.owner.child.action[0].callable = use
    p.owner.child.unhovered = p.sdk.Function(lambda: calls.append('unhover'))
    p.arm(); p.tick(); p.frame(); p.tick()
    p.ns['_vnf_finish_choice_attempt'](p.ns['_vnf_request'].choice_attempt, False)
    assert calls == ['click-start', 'click-end']
    assert p.e.p.ends == [2] and len(p.ending()) == 1 and p.ending()[0]['success'] is True


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
@pytest.mark.parametrize('focus', ['unfocused', 'focused', 'no_hover'])
def test_autoskip_keeps_native_click_actions_without_extra_hover(version, focus):
    p = choice(version)
    ns, runtime = p.ns, p.ns['_vnf_runtime']
    runtime.active_menu_serial = 1
    p.menu['native_input'] = (1,) + p.menu['native_input'][1:]
    # These native click actions remain eligible for automatic resolution.
    p.owner.child.action = [p.sdk.SetScreenVariable('clicked', True), p.action]
    hovers = []
    p.owner.child.hovered = [p.sdk.Function(lambda: hovers.append(True)), p.owner.child.hovered]
    if focus == 'focused':
        ns['_vnf_run_button_action'](p.owner.child.hovered, p.owner)
        ns['renpy'].display.focus.get_focused = lambda: p.owner.child
    elif focus == 'no_hover':
        p.owner.child.hovered = None
    state = ns['_vnf_autoskip']
    state.resolve_value, state.resolve_after = 2, 0
    state.resolve_menu, state.resolve_choices = p.menu, p.menu['choices']
    state.resolve_value_map = {1: 2}
    state.resolve_owner, state.resolve_timeline = runtime.active_menu_serial, runtime.timeline_serial
    state.resolve_depth, state.resolve_context = len(ns['renpy'].game.contexts), ns['renpy'].game.context()
    handed = []
    state.handover = lambda: handed.append(True)
    ns['_vnf_periodic_auto_resolve']()
    ns['_vnf_periodic_auto_resolve']()
    assert handed == [] and hovers == ([True] if focus == 'focused' else [])
    assert p.owner.scope['selection'] == ('Sword' if focus == 'focused' else 'Potion')
    assert p.e.p.ends == [2] and p.owner.scope['clicked'] is True
