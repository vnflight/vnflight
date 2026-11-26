"""Presentation stays stable under unrelated binding churn; selected proof does not."""
import copy
import re

import pytest
from hypothesis import given, settings, strategies as st

from vnflight import handlers
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.decision import DecisionRef, decision_still_valid, interaction_fingerprint
from test_action_binding_revision import surface
from test_modal_reachability import Function
from test_shim_static import load_shim_functions
from test_tooltip_widget_identity import composite_source


def public_client(e):
    client = BridgeClient('http://127.0.0.1:1')
    def get(path, **kwargs):
        state = e.p.bridge.get_state(since=int((kwargs.get('params') or {}).get('since', 0)))
        return 200, {'/state': state, '/status': dict(status=state['status'],
                                                     event_counter=state['event_counter']),
                     '/screen': {'screen': state['screen']},
                     '/pending': {'pending': state['pending_request']},
                     '/game-state': {'game_state': state['game_state']}}[path]
    client._get = get
    commands = []
    def post(path, command, **kwargs):
        commands.append(command)
        accepted, message, receipt = e.p.bridge.submit_command_with_ack(command)
        return (200 if accepted else 409), dict(receipt or {}, ok=accepted,
                                               success=accepted, message=message)
    client._post = post
    return handlers.HandlerContext(client), commands


def chosen_number(ctx, label):
    output = handlers.handle_state(ctx, {'brief': False})
    text = handlers.render_tool_result_text(output)
    matches = re.findall(r'^\s*(\d+): ' + re.escape(label) + r'$', text, re.M)
    assert len(matches) == 1, text
    return matches[0]


@pytest.mark.parametrize('stage', ['before_act', 'before_post', 'queued', 'shim_scrape'])
@pytest.mark.parametrize('selected_changes', [False, True])
def test_actual_public_selected_binding_and_unrelated_opaque_churn(stage, selected_changes):
    e, sdk, root, use, effects = surface()
    sibling = e.add('hud', label='Map')
    composite_source(sibling.child, ('owned-hud.rpy', 20))
    e.publish()
    ctx, commands = public_client(e)
    number = chosen_number(ctx, 'Use')
    before = copy.deepcopy(e.p.bridge.get_state()['game_state']['interactions'])
    def change():
        sibling.child.action = Function('Map', e.calls)  # fresh opaque instance
        if selected_changes:
            root.child.action = sdk.Function(use, 'Herb')
        e.publish()
    if stage == 'before_act':
        change()
    elif stage == 'before_post':
        ctx.hooks.before_action = lambda *args: change()
    result = handlers.handle_act(ctx, {'target': number, 'wait': False})
    if selected_changes and stage in ('before_act', 'before_post'):
        assert not result.get('ok'), result
        assert commands == [] and effects == []
        return
    assert result.get('ok') and len(commands) == 1, result
    selected = next(row for row in before if row['display_label'] == 'Use')
    assert commands[0]['args']['expected_interaction'] == interaction_fingerprint(selected)
    if stage == 'queued':
        change()
    command = e.p.bridge.consume_command()
    if selected_changes and stage == 'queued':
        assert command is None and effects == []
        assert e.p.bridge._act_transactions[commands[0]['nonce']]['transaction_state'] == 'failed'
        return
    assert command is not None
    if stage == 'shim_scrape':
        e.ns['_vnf_focus_snapshot_is_current'] = lambda: True
        e.ns['_vnf_scrape_visible_screens'] = lambda **kwargs: change()
        ns = load_shim_functions('_vnf_prepare_ui_command', '_vnf_signature_value', namespace=e.ns)
        assert ns['_vnf_prepare_ui_command'](command)
        assert command['_vnf_surface_changed'] is False
    outcome = e.ns['_vnf_cmd_act']('act', dict(command['args'], nonce=command['nonce']))
    if selected_changes:
        assert outcome['reason'] == 'stale_interaction'
        assert effects == []
    else:
        assert not outcome or outcome.get('success') is not False, outcome
        e.ns['_vnf_execute_native_action_once']()
        assert effects == ['Potion'] and e.calls == []


@pytest.mark.parametrize('target', ['1', 'Stay'])
@pytest.mark.parametrize('stage', ['before_act', 'queued'])
def test_public_story_choice_survives_unrelated_revision_change(target, stage):
    # Actual public projection/client and bridge admission with a native-owned
    # choice request. Native menu execution is covered separately below.
    from test_decision_false_refusals import setup
    from types import SimpleNamespace
    bridge = GameState()
    setup(bridge)
    rows = copy.deepcopy(bridge.current_game_state['interactions'])
    hud = dict(id='hud:map', source='button', type='other', index=3,
               display_label='Map', screen='hud', binding_revision=1)
    def publish(revision):
        bridge.push_event(dict(type='game_state', interactions=rows + [dict(hud, binding_revision=revision)],
                               choices=['Stay', 'Leave']))
    publish(1)
    ctx, commands = public_client(SimpleNamespace(p=SimpleNamespace(bridge=bridge)))
    opening = handlers.handle_tool(ctx, 'wait', dict(timeout=1, _min_wait=0))
    assert 'Playing' in opening['text']
    chosen_number(ctx, 'Stay')
    if stage == 'before_act':
        publish(2)
    result = handlers.handle_act(ctx, {'target': target, 'wait': False})
    assert result.get('ok'), result
    if stage == 'queued':
        publish(2)
    command = bridge.consume_command()
    assert command and command['args']['id'] == '1'
    assert len(commands) == 1


@pytest.mark.parametrize('change', ['selected_revision', 'withdraw_return', 'request', 'order', 'disabled', 'timeline'])
def test_numbered_target_still_rejects_real_retirement(change):
    state = GameState()
    a = dict(id='a', display_label='A', source='button', type='other', index=1, binding_revision=1)
    b = dict(id='b', display_label='B', source='button', type='other', index=2, binding_revision=2)
    def publish(rows):
        state.push_event(dict(type='game_state', interactions=rows))
    publish([a, b])
    previous = state.get_state()['decision']
    ref = DecisionRef.from_binding(previous, target=interaction_fingerprint(a), numbered=True)
    if change == 'selected_revision': publish([dict(a, binding_revision=3), b])
    if change == 'withdraw_return': publish([b]); publish([a, b])
    if change == 'request': state.set_pending_request(dict(type='choice_request', id='new', choices=['Next']))
    if change == 'order': publish([b, a])
    if change == 'disabled': publish([dict(a, disabled=True), b])
    if change == 'timeline': state.push_event(dict(type='game_resumed', reason='rollback'))
    assert not decision_still_valid(ref, state.get_state()['decision'], interactions=(state.current_game_state or {}).get('interactions', []))


@settings(max_examples=30, deadline=None)
@given(st.lists(st.sampled_from(['neighbor', 'selected', 'withdraw', 'same']), min_size=1, max_size=12))
def test_occurrence_model_preserves_only_continuously_bound_selected_row(events):
    state = GameState()
    a = dict(id='a', source='button', type='other', display_label='A', index=1, binding_revision=1)
    b = dict(id='b', source='button', type='other', display_label='B', index=2, binding_revision=2)
    def publish(rows): state.push_event(dict(type='game_state', interactions=rows))
    publish([a, b])
    ref = DecisionRef.from_binding(state.get_state()['decision'], target=interaction_fingerprint(a), numbered=True)
    retired = False
    for event in events:
        if event == 'neighbor': b = dict(b, binding_revision=b['binding_revision'] + 1)
        if event == 'selected':
            a = dict(a, binding_revision=a['binding_revision'] + 1)
            retired = True
        if event == 'withdraw':
            publish([b])
            retired = True
        publish([a, b])
        assert decision_still_valid(ref, state.get_state()['decision'], interactions=[a, b]) is (not retired)


def test_missing_historical_binding_cannot_be_laundered_by_fresh_state():
    e, _, _, _, effects = surface()
    ctx, commands = public_client(e)
    number = chosen_number(ctx, 'Use')
    ctx.client.presented_decision.pop('interactions')
    result = handlers.handle_act(ctx, {'target': number, 'wait': False})
    assert result['reason'] == 'numbered_binding_not_presented'
    assert commands == [] and effects == []


def test_changed_selected_binding_stays_stale_until_explicit_new_presentation():
    e, sdk, root, use, effects = surface()
    ctx, commands = public_client(e)
    number = chosen_number(ctx, 'Use')
    original = copy.deepcopy(ctx.client.presented_decision)
    root.child.action = sdk.Function(use, 'Herb')
    e.publish()
    for _ in range(2):
        refused = handlers.handle_act(ctx, {'target': number, 'wait': False})
        assert not refused.get('ok'), refused
        assert ctx.client.presented_decision == original
    assert commands == [] and effects == []
    # An explicit label continues to mean fresh resolution, independently of
    # the older numbered presentation. It pins the current binding thereafter.
    accepted = handlers.handle_act(ctx, {'target': 'Use', 'wait': False})
    assert accepted.get('ok') and len(commands) == 1
    command = e.p.bridge.consume_command()
    e.ns['_vnf_cmd_act']('act', dict(command['args'], nonce=command['nonce']))
    e.ns['_vnf_execute_native_action_once']()
    assert effects == ['Herb']


def test_actual_menu_wrapper_shim_refresh_and_completion_ignore_opaque_hud_churn():
    from test_autoskip_handover import Button, ChoiceReturn
    from test_modal_reachability import engine
    from test_own_modal_choice_publication import install_scraper
    e = engine()
    scrape = install_scraper(e)
    hud = e.add('hud', layer='overlay', label='Map')
    composite_source(hud.child, ('owned-hud.rpy', 20))
    actions = [ChoiceReturn(i) for i in (10, 20)]
    for action, label in zip(actions, ('First', 'Second')):
        action.label, action.location = label, e.p.contexts[-1].current
    observed = []
    def begin(index):
        observed.append(index)
        e.ns['_vnf_request'].obs_target = index
        return 0
    e.ns['_vnf_begin_observation'] = begin  # controlled observation clock only
    def native(items):
        root = e.add('owned_choice')
        root.children = [Button(label, action) for label, action in items]
        root.child = root.children[-1]
        scrape()
        ctx, commands = public_client(e)
        number = chosen_number(ctx, 'Second')
        accepted = handlers.handle_act(ctx, {'target': number, 'wait': False})
        assert accepted.get('ok'), accepted
        command = e.p.bridge.consume_command()
        assert command is not None
        def changed_scrape(**kwargs):
            hud.child.action = Function('Map', e.calls)
            scrape()
        ns = load_shim_functions('_vnf_prepare_ui_command', '_vnf_signature_value', namespace=dict(
            e.ns, _vnf_scrape_visible_screens=changed_scrape))
        assert ns['_vnf_prepare_ui_command'](command)
        assert command['_vnf_surface_changed'] is False
        result = e.ns['_vnf_cmd_act']('act', dict(command['args'], nonce=command['nonce']))
        assert not result or result.get('success') is not False, result
        assert observed == [2]
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == [20] and e.calls == []
        return 20
    assert e.ns['_vnf_make_menu_wrapper'](native)(list(zip(('First', 'Second'), actions))) == 20


def test_stable_sdk_return_survives_opaque_neighbor_before_and_after_admission():
    e, sdk, root, _, _ = surface()
    root.child.action = sdk.Return('A')
    hud = e.add('hud', label='Map')
    composite_source(hud.child, ('owned-hud.rpy', 20))
    e.publish()
    ctx, commands = public_client(e)
    number = chosen_number(ctx, 'Use')
    def churn(**kwargs):
        hud.child.action = Function('Map', e.calls)
        e.publish()
    churn()
    accepted = handlers.handle_act(ctx, {'target': number, 'wait': False})
    assert accepted.get('ok'), accepted
    churn()
    command = e.p.bridge.consume_command()
    assert command is not None and len(commands) == 1
    ns = load_shim_functions('_vnf_prepare_ui_command', '_vnf_signature_value', namespace=dict(
        e.ns, _vnf_focus_snapshot_is_current=lambda: True, _vnf_scrape_visible_screens=churn))
    assert ns['_vnf_prepare_ui_command'](command)
    assert command['_vnf_surface_changed'] is False
    results = []
    def native_run(action):
        result = action()
        results.append(result)
        return result
    e.ns['renpy'].run = native_run
    e.ns['renpy'].end_interaction = e.p.ends.append
    e.ns['_vnf_cmd_act']('act', dict(command['args'], nonce=command['nonce']))
    e.ns['_vnf_execute_native_action_once']()
    e.ns['_vnf_execute_native_action_once']()
    assert results == ['A'] and e.p.ends == ['A'] and e.calls == []


def test_decision_change_names_a_withdrawn_and_returned_button():
    # A label act was refused as "decision changed" on an identical screen;
    # the refusal now records which check failed.
    from vnflight.decision import decision_change
    state = GameState()
    travel = dict(id='t', source='button', type='nav', display_label='Travel', index=1, binding_revision=1)
    stay = dict(id='s', source='button', type='other', display_label='Stay', index=2, binding_revision=2)
    def publish(rows): state.push_event(dict(type='game_state', interactions=rows))
    publish([travel, stay])
    shown = state.get_state()['decision']
    ref = DecisionRef.from_binding(shown, target=interaction_fingerprint(travel))
    assert decision_change(ref, shown, interactions=[travel, stay]) is None
    publish([stay])
    publish([travel, stay])
    live = state.get_state()['decision']
    change = decision_change(ref, live, interactions=[travel, stay])
    assert change.startswith('target_occurrence ') and not decision_still_valid(ref, live, interactions=[travel, stay])
    assert decision_change(ref, shown, interactions=[travel, travel]) == 'target_matches 2'
