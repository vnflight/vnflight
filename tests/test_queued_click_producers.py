"""Published click producers retain identity; lost history refuses admission."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from test_visible_action_scrape import NativeScreen, native_screen_roots


def producer_trace(cached, pacing, interaction, nonce, elapsed_origin=10.0, wall_jump=0, delay=0):
    events, calls, clock = [], [], [10.0]
    elapsed = [elapsed_origin]
    action = lambda: calls.append('executed')
    widget = NS(is_sensitive=lambda: True, action=action)
    screen = NativeScreen(widget)
    raw = (widget, action, 'Control', 'panel')
    selected = dict(id='button', source='button', display_label='Control',
                    screen='panel', **interaction)
    player = NS(enabled=True, observation_delay_clicks=pacing != 'immediate',
                allow_user_override=True, click_delay_speed=0, click_delay_offset=delay,
                scrape_visible_list=[])
    ns = load_shim_functions('_vnf_cmd_act', '_vnf_execute_button_observation',
        '_vnf_execute_native_action_once', namespace={
        'vnf_player': player, 'time': NS(time=lambda: clock[0]),
        '_vnf_elapsed_time': lambda: elapsed[0],
        '_vnf_time': NS(time=lambda: clock[0]), '_vnf_shim_resolved_flag': [False],
        '_vnf_client': NS(push_event=events.append),
        '_vnf_resolve_act_interaction': lambda args: (selected, None),
        '_vnf_interaction_raw_refs': {'button': raw} if cached else {},
        '_vnf_already_selected_menu': lambda action: False,
        '_vnf_normalize_quotes': lambda value: value,
        '_vnf_get_showing_screens': lambda *args: [('panel', screen)],
        '_vnf_button_label': lambda *args, **kwargs:'Control',
        '_vnf_collect_button_actions': lambda screen, buttons, tag, **kwargs: buttons.append(raw),
        '_vnf_move_mouse': lambda *args: None, '_vnf_unblock_mouse': lambda: None,
        '_vnf_focus_snapshot_is_current': lambda: False,
        'renpy': NS(store=NS(main_menu=False), restart_interaction=lambda: None,
                    exports=NS(get_screen=lambda name:screen if name == 'panel' else None, is_sensitive=lambda action:True),
                    run=lambda action: action(), game=NS(context=lambda: None,
                        JumpOutException=type('JumpOutException', (Exception,), {}))),
    })
    native_screen_roots(ns, lambda: [('panel', screen)])
    # This receipt/queue test isolates visual rendering; real passive feedback
    # and its no-focus/no-pointer contract are tested separately.
    ns['_vnf_show_button_outline'] = lambda *args: True
    # Capture publication evidence with the production locator/revision owner.
    # The old four-field tuple manufactured this proof only during admission.
    raw = raw + (ns['_vnf_button_locator'](widget, 'panel'),)
    selected['_raw_ref'] = raw
    ns['_vnf_bind_interaction_revisions']([selected], True)
    selected.pop('_raw_ref')
    ns['_vnf_runtime']._vnf_interaction_raw_refs = {'button':raw} if cached else {}
    result = ns['_vnf_cmd_act']('act', dict(nonce=nonce))
    if not cached:
        assert result['success'] is False and result['reason'] == 'binding_unproven'
        assert ns['_vnf_runtime']._vnf_native_action_queue is None
        assert ns['_vnf_runtime']._vnf_button_observation_target is None
        ns['_vnf_execute_native_action_once']()
        assert calls == [] and events == []
        return dict(metadata=None, events=events, calls=calls, refusal=result)
    if pacing != 'immediate':
        assert ns['_vnf_runtime']._vnf_native_action_queue is None
        clock[0] += wall_jump
        if delay:
            elapsed[0] = elapsed_origin + delay - .001
            ns['_vnf_execute_button_observation']()
            assert ns['_vnf_runtime']._vnf_native_action_queue is None
            assert calls == []
        elapsed[0] = elapsed_origin + delay
        if pacing == 'fallback':
            ns['_vnf_button_observation_focus_applied'] = False
            def failed_highlight(*args):
                raise ValueError('highlight unavailable')
            ns['_vnf_highlight_button'] = failed_highlight
        ns['_vnf_execute_button_observation']()
    runtime = ns['_vnf_runtime']
    assert runtime._vnf_native_action_queue is action
    assert runtime._vnf_pending_click_action is action
    metadata = dict(ns['_vnf_pending_click'])
    locator = metadata.pop('native_locator')
    assert locator[:4] == ('panel', screen, (0,), widget)
    expected_nav = nonce if interaction.get('type') == 'nav' and not (
        interaction.get('wait_after_action') or interaction.get('story_entry')) else None
    assert metadata == dict(label='Control', screen='panel', nonce=nonce, masked_form=False,
                            navigation_nonce=expected_nav, interaction_owner=ns['_vnf_context_token']())
    # The queued action executes only after the fixture's next draw. Keep the
    # production pointer guard active instead of bypassing stale-frame proof.
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    ns['_vnf_execute_native_action_once']()
    assert calls == ['executed']
    for event in events:
        if event.get('note', '').startswith('Action queued natively'):
            assert event.get('nonce') == nonce
    assert ns['_vnf_pending_click'] is None
    assert runtime._vnf_native_action_queue is None
    assert runtime._vnf_pending_click_action is None
    completion = [event for event in events if event.get('execution_pending') is False]
    rendered = dict(click_render_pending=True) if nonce and not expected_nav else {}
    assert completion == ([dict(type='command_result', command='act', nonce=nonce,
                               success=True, execution_pending=False, error=None,
                               click_executed=True, **rendered,
                               binding_validation='unverified', binding_counts=dict(
                                   matched_executions=0, unverified_executions=1,
                                   binding_changed_refusals=0, binding_unproven_refusals=0))] if nonce else [])
    navigation = [event for event in events if event['type'] == 'navigation_completed']
    assert navigation == ([dict(type='navigation_completed', nonce=nonce)] if expected_nav else [])
    return dict(metadata=metadata, events=events, calls=calls)


@pytest.mark.parametrize('cached', [True, False])
@pytest.mark.parametrize('pacing', ['immediate', 'observed', 'fallback'])
@pytest.mark.parametrize('interaction', [dict(type='nav'), dict(type='nav', wait_after_action=True),
                                       dict(type='nav', story_entry=True), dict(type='other')])
@pytest.mark.parametrize('nonce', ['click-1', None])
def test_real_click_producers_preserve_identity_and_navigation(cached, pacing, interaction, nonce):
    producer_trace(cached, pacing, interaction, nonce)


def collect_producer_traces():
    return [dict(cached=cached, pacing=pacing, interaction=interaction, nonce=nonce,
                 **producer_trace(cached, pacing, interaction, nonce))
            for cached in (True, False) for pacing in ('immediate', 'observed', 'fallback')
            for interaction in (dict(type='nav'), dict(type='nav', wait_after_action=True),
                                dict(type='nav', story_entry=True), dict(type='other'))
            for nonce in ('click-1', None)]
