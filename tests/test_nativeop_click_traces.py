"""Queued-action experiment baseline, executing the shipped shim functions.

These are protocol-5 traces, including its late-failure and lifecycle limits.
Admission refusal is distinct from an internal queue replacement.
"""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from test_visible_action_scrape import NativeScreen, native_screen_roots


def pipeline():
    events, calls, cache = [], [], {}
    context = [object()]
    menu = [False]
    screens = {}

    class ShowMenu:
        screen = 'preferences'

    def run(action):
        calls.append(action)
        return action()

    ns = load_shim_functions(
        '_vnf_execute_native_action_once', '_vnf_queue_native_command',
        '_vnf_collect_button_actions',
        '_vnf_finish_native_command', '_vnf_cmd_advance', '_vnf_cmd_rewind',
        '_vnf_cmd_replay', '_vnf_start_callback', namespace={
            'vnf_player': NS(enabled=True, auto_advance=False),
            '_vnf_time': NS(time=lambda: 1), '_vnf_shim_resolved_flag': [False],
            '_vnf_client': NS(push_event=events.append, push_event_sync=events.append),
            '_vnf_remember_command_result': lambda nonce, event: cache.update({nonce: event}),
            '_vnf_focus_snapshot_is_current': lambda: True,
            '_vnf_button_label': lambda *args, **kwargs: 'Control',
            '_vnf_get_showing_screens': lambda: [('menu', object())] if menu[0] else [],
            '_vnf_story_advance_block_reason': lambda: None,
            '_vnf_is_load_success_exception': lambda exc: False,
            '_vnf_commit_pending_menu_caption': lambda: None,
            '_vnf_reset_nvl_capture_state': lambda: None,
            '_vnf_reset_overlay_instance_generations': lambda: None,
            '_vnf_nvl_prepublished_callbacks': [], '_vnf_label_history': [],
            'Return': lambda value: lambda: value,
            'Rollback': lambda force=False: lambda: None,
            'RollForward': lambda: lambda: None,
            'renpy': NS(run=run, end_interaction=lambda value: None,
                context=lambda: NS(_menu=menu[0]),
                game=NS(context=lambda: context[0],
                        JumpOutException=type('JumpOutException', (Exception,), {})),
                store=NS(main_menu=False, ShowMenu=ShowMenu),
                config=NS(name='fixture', version='1', rollback_enabled=True),
                exports=NS(get_screen=screens.get, can_rollback=lambda: True,
                           play=lambda sound: None,
                           is_sensitive=lambda action: True,
                           roll_forward_info=lambda: True)),
        })
    native_screen_roots(ns, lambda: list(screens.items()))
    return ns, events, calls, cache, context, menu, screens


def queue_click(ns, action, nonce='click', navigation=False):
    # Retain queue/receipt ownership and capture the real producer locator.
    runtime = ns['_vnf_runtime']
    runtime._vnf_native_action_queue = action
    runtime._vnf_pending_click_action = action
    ns['_vnf_pending_click'] = dict(nonce=nonce, label='Control', screen='panel',
        interaction_owner=ns['_vnf_context_token']())
    # A queued click comes from a live widget. Model that surface so the final
    # execution gate is exercised rather than bypassed by these trace tests.
    button_type = type('Button', (), {'is_sensitive': lambda self: True})
    button = button_type()
    button.style = NS(activate_sound=None, child=None, alt=None)
    button.action = action
    ns['renpy'].exports.get_screen.__self__['panel'] = NativeScreen(button)
    ns['_vnf_pending_click']['native_locator'] = ns['_vnf_button_locator'](button, 'panel')
    if navigation:
        ns['_vnf_pending_click']['navigation_nonce'] = nonce


def binding_metadata(executions):
    # These trace actions are ordinary Python callbacks, so compatibility mode
    # dispatches them as unverified. Counts snapshot actual dispatch, including
    # actions that later raise; nested frames retain their own dispatch count.
    return dict(binding_validation='unverified', binding_counts=dict(
        matched_executions=0, unverified_executions=executions,
        binding_changed_refusals=0, binding_unproven_refusals=0))


def result(nonce='click', success=True, error=None, executions=1, render=False, reason=None):
    event = dict(type='command_result', command='act', nonce=nonce,
                 success=success, execution_pending=False, error=error)
    if reason is not None:
        event['reason'] = reason
    if executions is not None:
        event.update(binding_metadata(executions))
        event['click_executed'] = True
    if render:
        event['click_render_pending'] = True
    return event


@pytest.mark.parametrize('navigation', [False, True])
def test_click_runs_once_and_navigation_follows_native_completion(navigation):
    ns, events, calls, *_ = pipeline()
    queue_click(ns, lambda: None, navigation=navigation)
    assert events == []
    ns['_vnf_execute_native_action_once']()
    ns['_vnf_execute_native_action_once']()
    expected = [result(render=not navigation)]
    if navigation:
        expected.append(dict(type='navigation_completed', nonce='click'))
    assert events == expected and len(calls) == 1


def test_native_failure_has_original_identity_and_no_navigation_completion():
    ns, events, calls, *_ = pipeline()
    def fail():
        raise ValueError('native failed')
    queue_click(ns, fail, navigation=True)
    with pytest.raises(ValueError, match='native failed'):
        ns['_vnf_execute_native_action_once']()
    assert events == [result(success=False, error='native failed', reason='native_exception')]
    assert len(calls) == 1 and ns['_vnf_native_menu_entries'] == []


def test_internal_queue_replacement_reports_old_click_without_crediting_new_action():
    ns, events, calls, *_ = pipeline()
    old, new = lambda: None, lambda: None
    queue_click(ns, old)
    ns['_vnf_runtime']._vnf_native_action_queue = new
    ns['_vnf_execute_native_action_once']()
    assert calls == [new]
    assert events == [dict(type='command_result', command='act', nonce='click',
        success=False, execution_pending=False, error='Queued action was replaced before execution.',
        reason='replaced_before_execution', execution_applied=False)]


@pytest.mark.parametrize('command', ['advance', 'rewind', 'replay'])
def test_native_command_refuses_to_replace_queued_click(command):
    ns, events, calls, *_ = pipeline()
    action = lambda: None
    queue_click(ns, action)
    refused = ns['_vnf_cmd_' + command](command, dict(nonce='inner'))
    assert refused == dict(success=False, reason='action_in_flight', execution_applied=False,
                           error='A native action is still pending; wait for its result.')
    assert events == [] and ns['_vnf_runtime']._vnf_native_action_queue is action
    ns['_vnf_execute_native_action_once']()
    assert events == [result(render=True)] and calls == [action]


@pytest.mark.parametrize('late_failure', [False, True])
def test_menu_opener_survives_inner_native_command_and_late_unwind(late_failure):
    ns, events, calls, cache, context, menu, screens = pipeline()
    def opener():
        context[0], menu[0] = object(), True
        ns['renpy'].game.contexts.append(context[0])
        screens['preferences'] = NativeScreen()
        ns['_vnf_observe_native_menu_entry']()
        ns['_vnf_observe_native_menu_entry']()
        assert ns['_vnf_queue_native_command']('advance', dict(nonce='inner'), lambda: None) is None
        ns['_vnf_execute_native_action_once']()
        assert [entry['nonce'] for entry in ns['_vnf_native_menu_entries']] == ['outer']
        if late_failure:
            raise ValueError('late opener failure')
    queue_click(ns, opener, nonce='outer', navigation=True)
    if late_failure:
        with pytest.raises(ValueError, match='late opener failure'):
            ns['_vnf_execute_native_action_once']()
    else:
        ns['_vnf_execute_native_action_once']()
    inner = dict(type='command_result', command='advance', nonce='inner', success=True,
                 error=None, causal_boundary=True)
    expected = [dict(type='command_result', command='act', nonce='outer', success=True,
                     execution_pending=False, navigation_entered=True,
                     **binding_metadata(1)), inner]
    if late_failure:
        expected.append(result('outer', False, 'late opener failure', reason='native_exception'))
    assert events == expected and cache == {'outer': expected[-1] if late_failure else expected[0], 'inner': inner} and len(calls) == 2
    assert ns['_vnf_native_menu_entries'] == []


def test_two_running_nonmenu_actions_need_two_menu_entry_owners():
    # Function(call_in_new_context(...)) can open a non-menu interaction.
    # A second action there can subsequently open a game menu. Both native
    # frames are still live; the existing observer tracks BOTH origins.
    ns, events, calls, _, context, menu, screens = pipeline()
    def inner():
        assert [entry['nonce'] for entry in ns['_vnf_native_menu_entries']] == ['outer', 'inner']
        context[0], menu[0] = object(), True
        ns['renpy'].game.contexts.append(context[0])
        ns['_vnf_observe_native_menu_entry']()
        ns['_vnf_observe_native_menu_entry']()
    def outer():
        context[0] = object()
        ns['renpy'].game.contexts.append(context[0])
        queue_click(ns, inner, nonce='inner')
        ns['_vnf_execute_native_action_once']()
        assert [entry['nonce'] for entry in ns['_vnf_native_menu_entries']] == ['outer']
    queue_click(ns, outer, nonce='outer')
    ns['_vnf_execute_native_action_once']()
    entries = [dict(type='command_result', command='act', nonce=nonce, success=True,
                    execution_pending=False, navigation_entered=True,
                    **binding_metadata(index))
               for index, nonce in enumerate(('outer', 'inner'), 1)]
    assert events == entries
    assert calls == [outer, inner] and ns['_vnf_native_menu_entries'] == []


def test_exception_screen_fails_pending_opener_once_even_if_it_later_returns():
    ns, events, calls, cache, context, menu, screens = pipeline()
    def opener():
        context[0], menu[0] = object(), True
        ns['renpy'].game.contexts.append(context[0])
        screens['_exception'] = NativeScreen()
        ns['_vnf_observe_native_menu_entry']()
        ns['_vnf_observe_native_menu_entry']()
    queue_click(ns, opener, nonce='outer', navigation=True)
    ns['_vnf_execute_native_action_once']()
    assert len(events) == 1
    assert events[0]['success'] is False
    assert events[0]['reason'] == 'native_exception'
    assert events[0]['nonce'] == 'outer'
    assert cache['outer'] == events[0]


def test_game_started_callback_invalidates_a_click_queued_on_the_prior_timeline():
    ns, events, calls, *_ = pipeline()
    action = lambda: None
    queue_click(ns, action)
    ns['_vnf_start_callback']()
    ns['_vnf_execute_native_action_once']()
    assert len(events) == 2
    assert events[0] == dict(type='game_started', game_name='fixture', version='1')
    assert events[1]['nonce'] == 'click' and events[1]['success'] is False
    assert events[1]['reason'] == 'interaction_not_current'
    assert calls == []


def test_suppressed_jump_reports_failure_on_its_own_nonce():
    ns, events, calls, *_ = pipeline()
    def jump():
        raise ns['renpy'].game.JumpOutException('target')
    queue_click(ns, jump, navigation=True)
    ns['_vnf_execute_native_action_once']()
    assert events == [result(success=False,
        error='Button requires context jump (target); not safe during gameplay', reason='context_jump_unsafe')]
    assert len(calls) == 1


@pytest.mark.parametrize('owner', [{}, {'nonce': None}])
@pytest.mark.parametrize('explicit', [False, True])
def test_legacy_absent_owner_nonce_does_not_invent_identity(owner, explicit):
    receipt = load_shim_functions('_vnf_receipt')['_vnf_receipt']
    fields = dict(nonce=None) if explicit else {}
    assert receipt('act', _owner=owner, success=False, **fields) == dict(
        type='command_result', command='act', success=False, **fields)


def collect_click_traces():
    """Run the assertions too when used by the cross-checkout differential."""
    global pipeline
    original = pipeline
    traces = []
    def recorded_pipeline():
        state = original()
        traces.append(dict(events=state[1], calls=state[2], cache=state[3]))
        return state
    cases = [
        (test_click_runs_once_and_navigation_follows_native_completion, (False,)),
        (test_click_runs_once_and_navigation_follows_native_completion, (True,)),
        (test_native_failure_has_original_identity_and_no_navigation_completion, ()),
        (test_internal_queue_replacement_reports_old_click_without_crediting_new_action, ()),
        *[(test_native_command_refuses_to_replace_queued_click, (name,))
          for name in ('advance', 'rewind', 'replay')],
        (test_menu_opener_survives_inner_native_command_and_late_unwind, (False,)),
        (test_menu_opener_survives_inner_native_command_and_late_unwind, (True,)),
        (test_two_running_nonmenu_actions_need_two_menu_entry_owners, ()),
        (test_game_started_callback_does_not_itself_cancel_a_queued_click, ()),
        (test_suppressed_jump_reports_failure_on_its_own_nonce, ()),
    ]
    pipeline = recorded_pipeline
    try:
        for test, args in cases:
            test(*args)
            traces[-1].update(case=test.__name__, args=args,
                              native_calls=len(traces[-1].pop('calls')))
    finally:
        pipeline = original
    return traces


@pytest.mark.parametrize('change', ['withdrawn', 'replaced', 'discovery_unknown', 'missing_locator'])
def test_queued_fixture_revalidates_native_owner_before_execution(change):
    ns, events, calls, _, _, _, screens = pipeline()
    action = lambda: None
    queue_click(ns, action, navigation=True)
    root = screens['panel']
    locator = ns['_vnf_pending_click']['native_locator']
    assert locator[:4] == ('panel', root, (0,), root.child)
    assert locator[10:12] == ('screens', 'panel')
    if change == 'withdrawn':
        screens.clear()
    elif change == 'replaced':
        screens['panel'] = NativeScreen(root.child)
    elif change == 'discovery_unknown':
        ns['renpy'].exports.scene_lists = lambda: NS(layers={})
    else:
        del ns['_vnf_pending_click']['native_locator']
    ns['_vnf_execute_native_action_once']()
    ns['_vnf_execute_native_action_once']()
    assert calls == []
    assert events == [dict(result(success=False, executions=None, error=(
        'The selected action was not executed: the control changed or is no longer visible and sensitive. '
        'Highlighting may have changed the screen. Re-read state and choose again.')),
        reason='control_unavailable', execution_applied=False)]
    assert ns['_vnf_runtime']._vnf_native_action_queue is None
    assert ns['_vnf_runtime'].action_binding_counts == dict(
        matched_executions=0, unverified_executions=0,
        binding_changed_refusals=0, binding_unproven_refusals=0)
