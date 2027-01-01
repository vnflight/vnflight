"""Real wrapper/scope/resolver/publication contracts with controlled engine IO."""
import ast
import copy
import json
import threading
import traceback
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from autoskip_handover_oracle import ArmedMenu
from test_shim_static import load_shim_functions, shim_nodes
from test_visible_action_scrape import Button, ChoiceReturn, Container, Return, shim
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.format import build_state_data, format_state_text, format_wait_text


class EngineSignal(BaseException):
    pass


def pipeline():
    env = dict(now=10.0, modal=False, unknown=False, guard=False)
    events, ends, cancelled, highlights, walks = [], [], [], [], []
    screens = {}
    bridge = GameState()
    bridge.push_event(dict(type='context', context='in_game'))
    context = NS(current=('owned.rpy', 20))
    contexts = [context]
    ns = shim()
    player = NS(enabled=True, auto_skip_single_choice=True, auto_skip_predicate=None,
        allow_user_override=True, action_timeout=120.0, pacing='off', reading_cps=40, post_action_delay=2,
        bridge_url='http://127.0.0.1:9', shim_token='owned',
        choice_highlight_delay=0, auto_skip_event_filter=None, auto_skip_callback=None,
        scrape_visible_list=None, scrape_screens_delay=0, debug=False,
        pre_menu_callback=None, filter_hidden_choices=False, pre_resolve_enabled=False)
    ns['vnf_player'] = player
    ns['renpy'].game = NS(context=lambda: contexts[-1], contexts=contexts)
    ns['renpy'].config = NS(narrator_menu=False, screen_width=800, screen_height=600,
                            layers=['screens'], top_layers=[])
    ns['renpy'].store = NS(_last_say_what='Owned narration.')
    ns['renpy'].display = NS(focus=NS(old_max_default=0),
                            screen=NS(ScreenDisplayable=Container, OLD=4, HIDE=3,
                                get_screen_variant=lambda name: NS(tag=name, layer='screens')))
    from native_screen_context import install_native_screen_context
    install_native_screen_context(ns)
    ns['renpy'].context = lambda: contexts[-1]
    ns['renpy'].run = lambda action: action()
    ns['renpy'].exports.end_interaction = ends.append
    ns['renpy'].exports.get_screen = lambda tag, layer=None: screens.get(tag)
    def discovery():
        if env['unknown']:
            raise RuntimeError('owned unavailable discovery')
        shown = list(screens.items())
        if env['modal']:
            blocker = Container()
            blocker.modal = True
            shown.append(('owned_modal', blocker))
        entries = []
        for tag, scr in shown:
            scr.tag, scr.layer = tag, 'screens'
            if not hasattr(scr, 'screen'):
                scr.screen = NS()  # Feature-absent legacy Screen definition.
            if not hasattr(scr, 'modal'):
                scr.modal = False
            entries.append(NS(tag=tag, displayable=scr, zorder=0))
        return NS(layers={'screens': entries})
    ns['renpy'].exports.scene_lists = discovery
    def push(event, return_item=False):
        event = dict(event, _source_id='owned-source', _source_seq=len(events)+1)
        events.append(event)
        bridge.push_event(event)
        return event if return_item else None
    def request(kind, **kwargs):
        rid = 'request-%d' % (sum(e['type']=='choice_request' for e in events)+1)
        event = dict(type=kind, id=rid, **kwargs)
        events.append(event)
        bridge.set_pending_request(event)
        return rid
    ns.update(_vnf_client=NS(slot_id='owned', _cfg=player, push_event=push, push_event_sync=push,
            push_request=request, cancel_request_retry=cancelled.append,
            _get=lambda path: {'pending': bridge.pending_request}),
        last_say_text='Owned narration.', _vnf_time_monotonic=lambda: env['now'],
        _vnf_elapsed_time=lambda: env['now'],
        _vnf_time=NS(time=lambda: env['now'], sleep=lambda seconds: None),
        _vnf_move_mouse=lambda *a: None, _vnf_highlight_choice=lambda *a, **kw: highlights.append(a),
        _vnf_unblock_mouse=lambda: None, _vnf_block_mouse=lambda: None,
        _vnf_flush_pending_menu_caption=lambda: None, _vnf_scrape_visible_screens=lambda: None,
        _vnf_attach_pending_menu_caption=lambda choices: None, _vnf_commit_pending_menu_caption=lambda: None,
        _vnf_menu_augmenters=[], _vnf_menu_hooks=[], _vnf_raw_menu_items=[None],
        _vnf_action_transforms=[], _vnf_screen_transforms=[], _vnf_alias_providers=[],
        _vnf_button_categories={}, _vnf_modal_overlay_screens=set(),
        _vnf_mod_command_names=lambda: [], _vnf_publish_inventory_stats=lambda *a: None,
        _vnf_get_inventory_stats=lambda: ([], {}),
        _VNF_VISIBLE_SCRAPE_SKIP={'choice'}, _VNF_SCREEN_CATEGORIES={}, _VNF_NAV_ACTIONS=set(),
        _VNF_QUICK_FILE_ACTIONS=set(), _VNF_FILE_SLOT_SCREENS=set(),
        _vnf_normalize_quotes=lambda text: text, _vnf_is_renpy6=True,
        _VNF_STANDARD_CHOICE_KEYS=frozenset({'label', 'disabled', 'caption', 'index'}),
        _vnf_tb_module=traceback,
        _VNF_CONTROL_EXCEPTIONS=(EngineSignal,))
    ns = load_shim_functions('_vnf_make_menu_wrapper', '_vnf_push_game_state',
        '_vnf_current_autoskip_text', '_vnf_is_autoskip_loop', '_vnf_auto_skip_predicate_allows',
        '_vnf_get_showing_screens', '_vnf_has_modal_overlay', '_vnf_apply_screen_transforms',
        '_vnf_periodic_auto_resolve', '_vnf_choice_return_value', '_vnf_restore_raw_menu_captions',
        '_vnf_build_action_list', '_vnf_build_interactions', '_vnf_categorize_action',
        '_vnf_apply_action_transforms', '_vnf_action_transform_modal_filter',
        '_vnf_action_transform_dedup_choice_button', '_vnf_action_transform_unavailable_roll_forward',
        '_vnf_visible_modal_overlay_tags',
        '_vnf_set_active_choice_request', '_vnf_clear_active_request',
        '_vnf_report_menu_outcome_for_pending_choice', '_vnf_cmd_resync',
        '_vnf_finish_observation', namespace=ns)
    def bind_poll_scheduler():
        # Keep only process scheduling at the controlled-I/O boundary. The
        # arming helper still runs real ownership, deadlines and retirement.
        # Helper reloads copy globals, so bind in the current helper's scope.
        ns['_vnf_arm_request_poll'].__globals__['_vnf_start_poll_worker'] = (
            lambda kind: {'wake': threading.Event()})
    bind_poll_scheduler()
    exec(compile(ast.Module(body=shim_nodes(classes=('_VNFRequestState',)), type_ignores=[]),
                 '<real request state>', 'exec'), ns)
    ns['_vnf_request'] = ns['_VNFRequestState']()
    ns['_vnf_preresolve'] = NS(steps=[], final_target=None, final_value_map=None, reset=lambda: None)
    ns['_vnf_runtime'].rewind_hold = None
    ns['_vnf_runtime']._vnf_old_max_default = None
    def transform(rows):
        walks.append(env['now'])
        if env['guard']:
            ns['_vnf_autoskip'].pause_reasons.append('owned transform: manual is allowed')
        return rows
    ns['_vnf_screen_transforms'][:] = [(50, transform)]
    ns['_vnf_action_transforms'][:] = [(10, ns['_vnf_action_transform_modal_filter']),
        (20, ns['_vnf_action_transform_dedup_choice_button']),
        (25, ns['_vnf_action_transform_unavailable_roll_forward'])]
    action = ChoiceReturn(0)
    action.label, action.location = 'Continue', context.current
    def render(extra=None):
        # Re-observation is not show_screen: preserve the native root until
        # the test explicitly replaces it. Root replacement retires bindings.
        if 'nvl' not in screens:
            screens['nvl'] = Container(Button('Continue', action))
        screens['nvl'].modal = False
        if extra:
            screens['extra'] = Container(Button('Other', extra))
        data = dict(texts=[], choices=[], value_map={}, buttons=[])
        for tag, screen in screens.items():
            one = dict(texts=[], choices=[], value_map={}, buttons=[])
            ns['_vnf_walk_screen'](screen, one)
            for row in one['buttons']:
                row['screen'] = tag
            data['buttons'].extend(one['buttons'])
        ns['_vnf_push_game_state'](data, [], ['owned_modal'] if env['modal'] else [],
                                  inventory_stats=([], {}, env['now']))
        return build_state_data(bridge.get_state())
    def run(native, raw=False):
        # Consumers may load more real helpers after pipeline construction.
        bind_poll_scheduler()
        return ns['_vnf_make_menu_wrapper'](native)([('Continue', 0 if raw else action)])
    return NS(ns=ns, env=env, events=events, ends=ends, screens=screens, contexts=contexts,
              render=render, run=run, action=action, bridge=bridge, walks=walks, highlights=highlights)


@pytest.mark.parametrize('modal', [False, True])
@pytest.mark.parametrize('strict', [False, True])
def test_nested_native_action_list_follows_the_explicit_act_binding_policy(modal, strict):
    # Owner, Nov 2 2026: auto-skip of the sole option follows the same binding
    # policy as the agent's own pick. Default runs the whole native list once;
    # strict bindings hand it back for an explicit act, which runs it whole.
    p = pipeline()
    p.ns['vnf_player'].strict_action_bindings = strict
    calls = []
    def run(action):
        if isinstance(action, (list, tuple)):
            result = None
            for part in action:
                value = run(part)
                if value is not None:
                    result = value
            return result
        return action() if action is not None else None
    p.ns['renpy'].run = run
    def native(items):
        p.render()
        root = p.screens['nvl']
        root.modal = modal
        nested = [[lambda: calls.append('setup'), p.action]]
        root.children[0].action = nested
        menu = p.ns['_vnf_autoskip'].resolve_menu
        plan = p.ns['_vnf_plan_choice'](menu, 1)
        assert plan['kind'] == 'widget' and plan['action'] is nested
        p.env['now'] = 12
        p.ns['_vnf_periodic_auto_resolve']()
        if not strict:
            assert calls == ['setup'] and p.ends == [0]
            return 0
        assert p.ends == [] and calls == []
        rendered = format_state_text(p.render(), fmt='json')
        assert [row['label'] for row in rendered['controls']] == ['Continue']
        req = p.ns['_vnf_request']
        assert req.request_id is not None
        req.action_nonce, req.obs_target = 'nested-list', 1
        p.ns['_vnf_finish_observation']()
        assert calls == ['setup'] and p.ends == [0]
        return 0
    p.run(native)


def test_captured_choice_rechecks_native_sensitivity_before_execution():
    p = pipeline()
    p.ns['renpy'].exports.is_sensitive = lambda action: action.get_sensitive()
    def native(items):
        p.action.get_sensitive = lambda: False
        menu = p.ns['_vnf_autoskip'].resolve_menu
        assert p.ns['_vnf_plan_choice'](menu, 1)['error'] == 'The native choice control is disabled'
        p.env['now'] = 12
        p.ns['_vnf_periodic_auto_resolve']()
        assert p.ends == [] and p.ns['_vnf_request'].request_id is not None
        return 0
    p.ns['_vnf_original_display_menu'] = p.ns['_vnf_sdk_display_menu'] = native
    p.run(native)


def test_auto_skip_disabled_by_native_sensitivity_check_hands_over():
    p = pipeline()
    p.ns['renpy'].exports.is_sensitive = lambda action: action.get_sensitive()
    def native(items):
        def sensitive():
            p.ns['vnf_player'].auto_skip_single_choice = False
            return True
        p.action.get_sensitive = sensitive
        p.env['now'] = 12
        p.ns['_vnf_periodic_auto_resolve']()
        assert not p.ns['vnf_player'].auto_skip_single_choice
        assert not p.ends and p.ns['_vnf_request'].request_id == 'request-1'
        return 0
    p.ns['_vnf_original_display_menu'] = p.ns['_vnf_sdk_display_menu'] = native
    p.run(native)


@pytest.mark.parametrize('wrapper', ['single_list', 'native_audio', 'impostor_audio'])
@pytest.mark.parametrize('strict', [False, True])
def test_autoskip_classifies_wrapped_return_before_any_action_runs(wrapper, strict):
    p = pipeline()
    p.ns['vnf_player'].strict_action_bindings = strict
    calls = []
    class Stop:
        def __call__(self): calls.append('sound')
    if wrapper == 'native_audio':
        p.ns['_vnf_runtime'].action_binding_types[(False, id(Stop))] = (Stop, 'Stop')
    def run(action):
        if isinstance(action, (list, tuple)):
            result = None
            for part in action:
                value = run(part)
                if value is not None: result = value
            return result
        return action()
    p.ns['renpy'].run = run
    def native(items):
        p.render()
        p.screens['nvl'].children[0].action = ([p.action] if wrapper == 'single_list' else [Stop(), [p.action]])
        p.env['now'] = 12
        p.ns['_vnf_periodic_auto_resolve']()
        # An unregistered callable is a game callback: it runs with the return
        # under the default policy, and only strict bindings hand it back.
        held = wrapper == 'impostor_audio' and strict
        assert p.ends == ([] if held else [0])
        assert calls == (['sound'] if wrapper != 'single_list' and not held else [])
        return 0
    p.run(native)


@pytest.mark.parametrize('parts', ['callback_only', 'two_returns'])
def test_sole_option_without_exactly_one_native_return_is_never_auto_picked(parts):
    # Eligibility: the relaxed policy needs proof that the
    # sole option completes this menu with its own value.
    p = pipeline()
    calls = []
    def run(action):
        if isinstance(action, (list, tuple)):
            for part in action:
                run(part)
            return None
        return action()
    p.ns['renpy'].run = run
    def native(items):
        p.render()
        button = p.screens['nvl'].children[0]
        button.action = ([lambda: calls.append('callback')] if parts == 'callback_only'
                         else [p.action, type(p.action)(7)])
        p.env['now'] = 12
        p.ns['_vnf_periodic_auto_resolve']()
        # Held by readiness (no own return) or refused by the planner
        # (ambiguous returns); either way nothing ran and nothing ended.
        assert p.ends == [] and calls == []
        return 0
    p.run(native)


@pytest.mark.parametrize('blocker', ['modal', 'unknown', 'guard'])
def test_blocked_at_entry_publishes_real_request_without_arming(blocker):
    p = pipeline()
    p.env[blocker] = True
    if blocker == 'guard':
        p.screens['guard'] = Container()
    def native(items):
        assert p.ns['_vnf_autoskip'].resolve_value is None
        assert p.ns['_vnf_current_menu_context'][0]['scope'].request_id == 'request-1'
        assert p.ns['_vnf_request'].value_map == {1: 0}
        return 0
    assert p.run(native) == 0
    assert [e['type'] for e in p.events if e['type'] in ('choice_request','choice_resolved','choice_withdrawn','auto_skipped')] == ['choice_request','choice_resolved']


@pytest.mark.parametrize('outcome', ['user', 'agent', 'exception', 'rollback', 'resync'])
def test_late_handover_uses_one_native_call_and_real_scope_completion(outcome):
    p = pipeline()
    calls = []
    def native(items):
        calls.append(True)
        assert p.render()['pending']['auto_advancing'] is True
        p.env.update(now=11.5, modal=True)
        p.ns['_vnf_periodic_auto_resolve']()
        p.env['now'] = 12.4
        p.ns['_vnf_periodic_auto_resolve']()
        assert not any(e['type']=='choice_request' for e in p.events)
        p.env['now'] = 12.5
        p.ns['_vnf_periodic_auto_resolve']()
        assert p.ns['_vnf_request'].request_id == 'request-1'
        assert p.ns['_vnf_autoskip'].resolve_value is None
        p.env['modal'] = False
        p.env['now'] = 15
        p.ns['_vnf_periodic_auto_resolve']()
        assert not p.ends
        if outcome == 'exception':
            raise RuntimeError('native failure')
        if outcome == 'rollback':
            raise EngineSignal()
        if outcome == 'resync':
            p.bridge.pending_request = None
            p.ns['_vnf_cmd_resync']('resync', {})
            assert p.ns['_vnf_request'].request_id == 'request-2'
        if outcome == 'agent':
            p.ns['_vnf_request'].action_nonce = 'agent-act'
            p.ns['_vnf_request'].obs_target = 1
            p.ns['_vnf_shim_resolved_flag'][0] = True
        return 0
    if outcome in ('exception', 'rollback'):
        with pytest.raises(RuntimeError if outcome=='exception' else EngineSignal):
            p.run(native)
    else:
        assert p.run(native) == 0
    assert len(calls) == 1 and not p.ends
    final = [e for e in p.events if e['type'] in ('choice_resolved','choice_withdrawn')]
    assert len(final) == 1
    assert final[0]['type'] == ('choice_withdrawn' if outcome in ('exception','rollback') else 'choice_resolved')
    assert final[0]['request_id'] == ('request-2' if outcome=='resync' else 'request-1')
    assert not any(e['type']=='auto_skipped' for e in p.events)
    assert p.ns['_vnf_request'].request_id is None
    assert p.ns['_vnf_current_menu_context'][0] is None
    if outcome=='agent':
        assert [e['success'] for e in p.events if e.get('nonce')=='agent-act'] == [True]


@pytest.mark.parametrize('raw', [False, True])
@pytest.mark.parametrize('when', ['pacing', 'covered', 'due'])
def test_runtime_disable_hands_armed_menu_back_once(raw, when):
    p = pipeline()
    settings = load_shim_functions('_vnf_cmd_set', '_vnf_set_config_key',
        '_vnf_validate_setting', '_vnf_setting_schema', namespace=p.ns)
    def native(items):
        state = p.ns['_vnf_autoskip']
        if raw:
            state.resolve_menu['frame']['called_screen'] = dict(screen='nvl', layer=None)
        assert p.render()['pending']['auto_advancing']
        p.ns['vnf_player'].scrape_screens_delay = 1.0
        tick = p.ns['_vnf_periodic_auto_resolve']
        tick()
        p.env['now'] = 12 if when == 'due' else 10.1
        if when == 'covered':
            p.contexts.append(NS(current='history'))
        settings['_vnf_cmd_set']('set', dict(key='auto_skip_single_choice', value=False, nonce='off'))
        assert [e['success'] for e in p.events if e.get('nonce') == 'off'] == [True]
        if when == 'covered':
            tick()
            assert state.resolve_value == 0 and not p.ns['_vnf_request'].request_id
            p.contexts.pop()
        tick()
        request = p.ns['_vnf_request']
        assert request.request_id == 'request-1' and state.resolve_value is None
        assert not p.ends
        # Turning it back on applies to future menus, leaving this request manual.
        settings['_vnf_cmd_set']('set', dict(key='auto_skip_single_choice', value=True, nonce='on'))
        p.env['now'] = 15
        tick()
        assert not p.ends
        request.action_nonce, request.obs_target = 'explicit', 1
        p.ns['_vnf_finish_observation']()
        assert p.ends == [0]
        return 0
    assert p.run(native, raw=raw) == 0
    assert [e['type'] for e in p.events if e['type'] in (
        'choice_request', 'choice_resolved', 'auto_skipped')] == ['choice_request', 'choice_resolved']


@pytest.mark.parametrize('raw', [False, True])
def test_actual_wrapper_native_action_publication_then_auto_result_once(raw):
    p = pipeline()
    def native(items):
        if raw:
            p.ns['_vnf_autoskip'].resolve_menu['frame']['called_screen'] = dict(screen='nvl', layer=None)
        assert not any(e['type']=='auto_skipped' for e in p.events)
        state = p.render()
        assert state['pending']['auto_advancing'] is True
        assert p.ns['_vnf_current_menu_context'][0] is None
        p.env['now'] = 12
        p.ns['_vnf_periodic_auto_resolve']()
        p.ns['_vnf_periodic_auto_resolve']()
        assert p.ends == [0]
        return 0
    assert p.run(native, raw=raw) == 0
    assert len([e for e in p.events if e['type']=='auto_skipped']) == 1
    assert not any(e['type']=='choice_request' for e in p.events)


@pytest.mark.parametrize('blocker', ['modal', 'unknown', 'guard'])
def test_handed_over_manual_act_is_strict_but_transform_hold_allows_explicit_choice(blocker):
    p = pipeline()
    def native(items):
        p.render()
        p.env.update(now=12, **{blocker: True})
        p.ns['_vnf_periodic_auto_resolve']()
        p.env['now'] = 13
        p.ns['_vnf_periodic_auto_resolve']()
        request = p.ns['_vnf_request']
        request.action_nonce, request.obs_target = 'explicit', 1
        p.ns['_vnf_finish_observation']()
        assert p.ends == ([0] if blocker=='guard' else [])
        return 0
    p.run(native)
    assert not any(e['type']=='auto_skipped' for e in p.events)


@pytest.mark.parametrize('layout', ['foreign_return', 'legacy_clipped', 'ambiguous'])
def test_auto_choice_keeps_native_owner_and_bookkeeping(layout, monkeypatch):
    p = pipeline()
    chosen = []
    monkeypatch.setattr(ChoiceReturn, '__call__', lambda self: (chosen.append(self), self.value)[1])
    def native(items):
        if layout == 'foreign_return':
            p.render(Return(0))
        elif layout == 'ambiguous':
            p.render()
            p.screens['nvl'].children.append(Button('Also continue', p.action))
        else:
            p.ns['renpy'].display.focus.focus_list = []
        p.env['now'] = 12
        p.ns['_vnf_periodic_auto_resolve']()
        if layout == 'foreign_return':
            # A separate usable control is now a reason to hand the menu to
            # the agent, even when it happens to return the same value.
            assert p.ends == chosen == []
            p.env['now'] = 13
            p.ns['_vnf_periodic_auto_resolve']()
        if layout in ('ambiguous', 'foreign_return'):
            assert p.ns['_vnf_request'].request_id == 'request-1'
            assert p.ends == chosen == []
        else:
            assert p.ends == [0] and chosen == [p.action]
            assert p.ns['_vnf_request'].request_id is None
        assert p.ns['_vnf_autoskip'].resolve_value is None
        return 0
    p.ns['_vnf_original_display_menu'] = p.ns['_vnf_sdk_display_menu'] = native
    picks = []
    p.ns['_vnf_make_menu_wrapper'].__globals__['_vnf_note_story_choice'] = lambda: picks.append(layout)
    assert p.run(native) == 0
    # Every path that returns a picked option counts one choice made,
    # including the shim's own auto-skip pick.
    assert picks == [layout]


def test_auto_choice_blocked_link_reports_prior_effects_and_hands_over_once():
    from native_input_submission_helpers import load_shim

    p = pipeline()
    ns = p.ns
    load_shim(['_vnf_guard_external_url', '_vnf_wrap_browser_opener', '_VNFExternalLinkReturned',
               '_vnf_guard_hook', '_vnf_install_hook'], ns)
    ns['vnf_player'].strict_action_bindings = False
    ns['vnf_player'].external_links = 'return'
    opened, effects = [], []
    opener = ns['_vnf_wrap_browser_opener'](opened.append)
    def action():
        effects.append('start')
        opener('https://example.invalid/private-value')

    def native(items):
        p.render()
        p.screens['nvl'].children[0].action = [action, p.action]
        ns['renpy'].run = lambda actions: [a() for a in actions][-1]
        p.env['now'] = 12
        run = ns['_vnf_install_hook'](ns['_vnf_periodic_auto_resolve'], kind='executor')
        run()
        run()
        assert effects == ['start'] and opened == [] and p.ends == []
        assert ns['_vnf_request'].request_id == 'request-1'
        rows = [e for e in p.events if e['type'] in ('notification', 'choice_request')]
        assert [e['type'] for e in rows] == ['notification', 'choice_request']
        assert 'Earlier actions may have run' in rows[0]['text']
        assert 'private-value' not in repr(p.events)
        return 0
    p.run(native)
    assert not any(e['type'] == 'auto_skipped' for e in p.events)


@pytest.mark.parametrize('failure', ['no_result', 'game_exception'])
def test_auto_choice_only_preexecution_refusals_hand_over(failure, monkeypatch):
    p = pipeline()
    effects = []
    def action(self):
        effects.append("charged")
        if failure == 'game_exception':
            raise RuntimeError('game action error')
    monkeypatch.setattr(ChoiceReturn, '__call__', action)
    from test_shim_static import load_shim_functions
    hooks = load_shim_functions('_vnf_install_hook', '_vnf_guard_hook', namespace=p.ns)
    callback = hooks['_vnf_install_hook'](p.ns['_vnf_periodic_auto_resolve'], kind='executor')
    def native(items):
        p.render()
        p.env['now'] = 12
        callback()
        assert p.ns['_vnf_request'].request_id == 'request-1'
        assert not p.ns['_vnf_autoskip'].resolved_flag and p.ends == []
        return 0
    if failure == 'game_exception':
        with pytest.raises(RuntimeError, match='game action error'):
            p.run(native)
        assert effects == ['charged']
        assert not any(row.get('type') == 'choice_request' for row in p.events)
        callback()
        assert effects == ['charged']
    else:
        assert p.run(native) == 0


def test_nested_native_menu_resumes_parent_with_new_continuous_hold():
    p = pipeline()
    def parent(items):
        p.render()
        owner = p.ns['_vnf_autoskip'].resolve_owner
        p.env.update(now=12, modal=True)
        p.ns['_vnf_periodic_auto_resolve']()
        p.contexts.append(NS(current=('owned.rpy', 30)))
        def child(items):
            assert p.ns['_vnf_request'].request_id == 'request-1'
            return 0
        p.run(child)
        p.contexts.pop()
        p.env['now'] = 20
        p.ns['_vnf_resume_parent_menu']()
        assert p.ns['_vnf_autoskip'].resolve_owner == owner
        assert p.ns['_vnf_autoskip'].blocked_since is None
        p.ns['_vnf_periodic_auto_resolve']()
        assert len([e for e in p.events if e['type']=='choice_request']) == 1
        p.env['now'] = 21
        p.ns['_vnf_periodic_auto_resolve']()
        assert p.ns['_vnf_request'].request_id == 'request-2'
        p.env['modal'] = False
        return 0
    p.run(parent)
    final = [e for e in p.events if e['type']=='choice_resolved']
    assert [e['request_id'] for e in final] == ['request-1','request-2']
    assert not p.ends and not any(e['type']=='choice_withdrawn' for e in p.events)


@pytest.mark.parametrize('during', ['transform', 'publish', 'entry_hook'])
def test_late_owner_replacement_cannot_publish_or_clear_newer_resolver(during):
    p = pipeline()
    def replace():
        state = p.ns['_vnf_autoskip']
        p.ns['_vnf_runtime'].active_menu_serial = 42
        state.resolve_owner, state.resolve_value = 42, 'new-value'
    def native(items):
        p.render()
        p.env.update(now=12, modal=True)
        p.ns['_vnf_periodic_auto_resolve']()
        p.env['now'] = 13
        if during=='transform':
            p.ns['_vnf_screen_transforms'].append((99, lambda rows: (replace(), rows)[1]))
        elif during=='publish':
            original = p.ns['_vnf_client'].push_request
            def push(kind, **kwargs):
                result = original(kind, **kwargs)
                replace()
                return result
            p.ns['_vnf_client'].push_request = push
        else:
            p.ns['_vnf_menu_hooks'].append((0, object()))
            p.ns['_vnf_fire_menu_hooks'] = lambda phase, data: replace()
        p.ns['_vnf_periodic_auto_resolve']()
        assert p.ns['_vnf_autoskip'].resolve_value == 'new-value'
        assert p.ns['_vnf_autoskip'].resolve_owner == 42
        return 0
    p.run(native)
    assert p.ns['_vnf_autoskip'].resolve_owner == 42
    assert p.ns['_vnf_autoskip'].resolve_value == 'new-value'
    assert not p.ends
    assert not any(e['type'] in ('choice_resolved','auto_skipped') for e in p.events)


@pytest.mark.parametrize('change', ['same_value_other_action','shared_action','owner','timeline','context'])
def test_public_hint_requires_current_unique_owned_native_action(change):
    p = pipeline()
    def native(items):
        assert p.render()['pending']['auto_advancing']
        extra = None
        if change=='same_value_other_action':
            extra = ChoiceReturn(0)
            extra.label, extra.location = 'Other', p.action.location
        elif change=='shared_action':
            extra = p.action
        elif change=='owner':
            p.ns['_vnf_runtime'].active_menu_serial += 1
        elif change=='timeline':
            p.ns['_vnf_runtime'].timeline_serial += 1
        else:
            p.contexts[:] = [NS(current=p.action.location)]
        state = p.render(extra)
        assert not (state.get('pending') or {}).get('auto_advancing')
        if change=='same_value_other_action':
            rows = p.bridge.get_state()['game_state']['interactions']
            assert not next(row for row in rows if row['display_label']=='Other').get('_auto_advancing')
        return 0
    p.run(native)


def test_true_blocked_resumed_projection_and_no_false_skipped_event_for_user():
    p = pipeline()
    def native(items):
        assert p.render()['pending']['auto_advancing']
        p.env.update(now=10.5, guard=True)
        p.ns['_vnf_periodic_auto_resolve']()
        assert not p.render()['pending'].get('auto_advancing')
        p.env.update(now=10.9, guard=False)
        p.ns['_vnf_periodic_auto_resolve']()
        assert p.render()['pending']['auto_advancing']
        return 0  # native user beat the timer
    p.run(native)
    assert not p.ends and not any(e['type']=='auto_skipped' for e in p.events)


def test_cached_pending_updates_require_matching_request_and_ordered_sample():
    client = BridgeClient.__new__(BridgeClient)
    pending = dict(type='choice_request', id='owned', choices=['Continue'])
    def state(request='owned', marker='owned', seq=1, value=True):
        return dict(pending_request=dict(id=request), game_state=dict(
            _auto_advancing=value, _auto_advancing_request_id=marker,
            _source_id='shim', _source_seq=seq))
    current = client._enrich_pending_from_state(pending, state())
    assert current['_auto_advancing'] and '_auto_advancing' not in pending
    held = client._enrich_pending_from_state(current, state(seq=2, value=False))
    assert held['_auto_advancing'] is False and current['_auto_advancing'] is True
    resumed = client._enrich_pending_from_state(held, state(seq=3))
    assert resumed['_auto_advancing'] is True
    for stale in (state(seq=2,value=False), state(request='other',seq=4,value=False),
                  state(marker='other',seq=4,value=False), {'game_state': {}}):
        assert client._enrich_pending_from_state(resumed, stale) is resumed
    newer = dict(pending, id='newer')
    assert client._enrich_pending_from_state(newer, state(seq=99)) is newer

    reissued = dict(pending, id='reissued', logical_request_id='owned')
    assert client._enrich_pending_from_state(reissued, state(seq=99)) is reissued
    live = state(request='reissued', marker='reissued', seq=100, value=False)
    assert client._enrich_pending_from_state(reissued, live)['_auto_advancing'] is False


def test_auto_metadata_remains_private_and_rendering_does_not_mutate_owner_sample(capsys):
    from argparse import Namespace
    from vnflight import cli, handlers, mcp
    from test_handlers import MockClient
    raw = dict(status='running', pending_request=dict(id='owned', type='choice_request', choices=['Continue']),
        game_state=dict(_auto_advancing=True, _auto_advancing_request_id='owned',
                        _source_id='shim', _source_seq=5))
    enriched = BridgeClient.__new__(BridgeClient)._enrich_pending_from_state(raw['pending_request'], raw)
    raw['pending_request'] = enriched
    before = copy.deepcopy(raw)
    data = build_state_data(raw)
    client = MockClient()
    client._state, client._pending, client._game_state = raw, enriched, raw['game_state']
    result = handlers.handle_tool(handlers.HandlerContext(client, output_format='json'), 'state', {'format':'json'})
    before_result = copy.deepcopy(result)
    output = json.loads(mcp._mcp_result_text('state', {'format':'json'}, result, 'json'))
    assert cli._emit_cli_result(Namespace(json=True, quiet=False), result) == 0
    cli_output = json.loads(capsys.readouterr().out)
    # Envelope-only scrub must keep all ownership metadata internally, while
    # the actual public state and wait renderers expose just the useful hint.
    assert data['pending']['auto_advancing'] is True
    for public in (output, cli_output):
        encoded = json.dumps(public)
        assert '_auto_advancing_source' not in encoded
        assert '_auto_advancing_request_id' not in encoded
    assert raw == before and enriched['_auto_advancing_source'] == ('shim', 5)
    assert result == before_result


@pytest.mark.parametrize('outcome', ['return', 'exception', 'rollback'])
def test_disable_during_published_native_menu_still_cleans_owned_request(outcome):
    p = pipeline()
    p.env['modal'] = True
    def native(items):
        assert p.ns['_vnf_request'].request_id == 'request-1'
        p.ns['vnf_player'].enabled = False
        if outcome=='exception':
            raise RuntimeError('disabled menu exception')
        if outcome=='rollback':
            raise EngineSignal()
        return 0
    if outcome=='return':
        p.run(native)
    else:
        with pytest.raises(RuntimeError if outcome=='exception' else EngineSignal):
            p.run(native)
    assert p.ns['_vnf_request'].request_id is None
    assert p.ns['_vnf_deferred_choice'][0] is None
    assert p.ns['_vnf_pending_vis_check'][0] is None
    final = [e for e in p.events if e['type'] in ('choice_resolved','choice_withdrawn')]
    assert len(final)==1 and final[0]['type']==('choice_resolved' if outcome=='return' else 'choice_withdrawn')


def test_waiting_walks_use_scrape_cadence_but_dispatch_rechecks_fresh():
    p = pipeline()
    p.ns['vnf_player'].scrape_screens_delay = .5
    def native(items):
        p.render()
        p.env['now'] = 10.1
        p.ns['_vnf_periodic_auto_resolve']()
        count = len(p.walks)
        for tick in range(2, 6):
            p.env['now'] = 10 + tick / 10
            p.ns['_vnf_periodic_auto_resolve']()
        assert len(p.walks) == count
        # A cached clear sample must not authorize the deadline action.
        p.env.update(now=12, modal=True)
        p.ns['_vnf_periodic_auto_resolve']()
        assert not p.ends and not p.ns['_vnf_autoskip'].ready
        return 0
    p.run(native)


def test_hint_only_updates_preserve_decision_occurrences_number_binding_and_handler_projection():
    from vnflight import handlers
    from vnflight.action_surface import action_screen_signature
    from vnflight.presentation import presentation_value
    from test_handlers import MockClient, MockWaitResult
    p = pipeline()
    def native(items):
        samples = []
        for hint in (True, False, True):
            p.ns['_vnf_autoskip'].ready = hint
            data = p.render()
            raw = p.bridge.get_state()
            rendered = format_state_text(data, fmt='json')
            samples.append((raw['decision'], rendered['controls'], presentation_value(data),
                            action_screen_signature(raw['game_state'])))
            client = MockClient()
            client._state = raw
            client._game_state = raw['game_state']
            client._wait_result = MockWaitResult(screen=raw['game_state'])
            ctx = handlers.HandlerContext(client, output_format='json')
            for name in ('state', 'wait'):
                result = handlers.handle_tool(ctx, name, {'format':'json', 'timeout':0})
                assert bool((result.get('pending') or {}).get('auto_advancing')) == hint
            assert not any(call[0]=='act' for call in client.calls)
        assert samples[0] == samples[1] == samples[2]
        return 0
    p.run(native)


def test_hint_pipeline_explicit_native_root_replacement_retires_selected_binding():
    from vnflight.decision import DecisionRef, decision_still_valid, interaction_fingerprint
    p = pipeline()
    def native(items):
        p.render()
        before = p.bridge.get_state()
        original_root = p.screens['nvl']
        original_row = next(row for row in before['game_state']['interactions']
                            if row['source'] == 'button')
        selected = DecisionRef.from_binding(before['decision'],
            target=interaction_fingerprint(original_row), numbered=True)
        p.render()
        repeated = p.bridge.get_state()
        assert p.screens['nvl'] is original_root
        assert decision_still_valid(selected, repeated['decision'],
                                    interactions=repeated['game_state']['interactions'])
        p.screens['nvl'] = Container(Button('Continue', p.action))
        p.render()
        after = p.bridge.get_state()
        replacement_row = next(row for row in after['game_state']['interactions']
                               if row['source'] == 'button')
        assert replacement_row['id'] == original_row['id']
        assert replacement_row['binding_revision'] != original_row['binding_revision']
        assert after['decision']['surface'] == before['decision']['surface']
        assert not decision_still_valid(selected, after['decision'],
                                        interactions=after['game_state']['interactions'])
        return 0
    p.run(native)


@settings(max_examples=20, deadline=None)
@given(st.lists(st.tuples(st.integers(0, 12), st.sampled_from((True, False, None))),
                min_size=1, max_size=25))
def test_real_wrapper_resolver_matches_independent_transition_oracle(samples):
    p = pipeline()
    def native(items):
        p.render()
        oracle = ArmedMenu(p.ns['_vnf_autoskip'].resolve_owner, 1, 12.0)
        expected = []
        for step, clear in samples:
            p.env['now'] += step / 10.0
            p.env.update(modal=clear is False, unknown=clear is None)
            oracle, effects = oracle.observe(p.env['now'], owner=oracle.owner, depth=1, clear=clear)
            expected.extend(kind for kind, owner in effects)
            p.ns['_vnf_periodic_auto_resolve']()
            actual = ['resolve'] * len(p.ends) + ['request'] * sum(e['type']=='choice_request' for e in p.events)
            assert actual == expected
        return 0
    p.run(native)


def test_resync_reissues_the_drawn_nonchoice_surface():
    p = pipeline()
    p.ns['vnf_player'].auto_skip_single_choice = False
    def native(items):
        p.render()
        # These are the scraper's current, filtered wire rows, absent from
        # the original request made before the screen was drawn.
        extra = dict(id='link:owned', source='input', type='hyperlink',
                     display_label='Owned glossary', index=2, enabled=True)
        p.ns['_vnf_runtime']._vnf_current_interactions.append(extra)
        p.bridge.pending_request = None
        p.ns['_vnf_cmd_resync']('resync', {})
        request = p.bridge.pending_request
        assert any(row['id'] == 'link:owned' for row in request['interactions'])
        assert any(row['id'] == 'link:owned' for row in request['screen_buttons'])
        return 0
    assert p.run(native) == 0


def test_menu_left_by_a_jump_forgets_its_spoken_prompt():
    """A Jump out of a menu ends that visit; the next visit's prompt is not a redisplay."""
    p = pipeline()
    p.ns['_vnf_last_dialogue_push'][:] = ['Eileen', 'Where will you go?', 1.0]
    def native(items):
        raise EngineSignal()  # e.g. a HUD or timer Jump out of display_menu
    with pytest.raises(EngineSignal):
        p.run(native)
    assert p.ns['_vnf_last_dialogue_push'] == [None, None, 0.0]


@pytest.mark.parametrize('leaves', [False, True])
def test_menu_with_nothing_to_offer_forgets_its_spoken_prompt(leaves):
    """The player alone can answer it; the next visit's prompt is told again all the same."""
    p = pipeline()
    p.ns['vnf_player'].auto_skip_single_choice = False
    p.ns['_vnf_make_menu_wrapper'].__globals__['_vnf_menu_offers_a_choice'] = lambda choices, menu=None: False
    p.ns['_vnf_last_dialogue_push'][:] = ['Eileen', 'Where will you go?', 1.0]

    def native(items):
        if leaves:
            raise EngineSignal()
        return 0
    p.ns['_vnf_original_display_menu'] = p.ns['_vnf_sdk_display_menu'] = native
    try:
        p.ns['_vnf_make_menu_wrapper'](native)([('Continue', p.action)])
    except EngineSignal:
        assert leaves
    assert not [e for e in p.events if e['type'] == 'choice_request']
    assert p.ns['_vnf_last_dialogue_push'] == [None, None, 0.0]


@pytest.mark.parametrize('blocked, override, native_value, counted', [
    (True, True, 0, 1),        # adapter keeps it manual; the pick still counts (FR-31)
    (True, True, 'hud', 0),    # a HUD/game-code value through the pass-through does not
    (True, False, 0, 1),       # external mode publishes it
    (False, True, 0, 1),       # ordinary auto-skip pick
])
def test_every_single_option_path_counts_a_picked_option(blocked, override, native_value, counted):
    p = pipeline()
    p.ns['vnf_player'].auto_skip_predicate = lambda label: not blocked
    p.ns['vnf_player'].allow_user_override = override
    picks = []
    p.ns['_vnf_make_menu_wrapper'].__globals__['_vnf_note_story_choice'] = lambda: picks.append(1)

    def native(items):
        if not blocked:
            p.render()
            p.env['now'] = 12
            p.ns['_vnf_periodic_auto_resolve']()
        return native_value
    p.ns['_vnf_original_display_menu'] = p.ns['_vnf_sdk_display_menu'] = native
    p.ns['_vnf_make_menu_wrapper'](native)([('Continue', p.action)])
    assert len(picks) == counted


@pytest.mark.parametrize("variant,block", [
    ("plain", False), ("disabled", False), ("quick_menu", False), ("navigation", False),
    ("other", True), ("modal", True), ("alternate", True), ("filtered", True),
])
def test_native_choice_controls_count_even_when_omitted_from_scrape(variant, block):
    p = pipeline()

    def native(items):
        p.render()
        screen = p.screens["choice"] = p.screens.pop("nvl")
        if variant == "alternate":
            screen.children[0].alternate = Return(1)
        elif variant == "quick_menu":
            p.screens["quick_menu"] = Container(Button("Help", type("Help", (), {})()))
        elif variant == "navigation":
            screen.children.append(Button("Skip", type("Skip", (), {})()))
        elif variant != "plain":
            screen.modal = variant == "modal"
            screen.children.append(Button("Other", Return(1), sensitive=variant != "disabled"))
            if variant == "filtered":
                p.ns["vnf_player"].scrape_visible_list = ["nvl"]
        for now in (12.1, 13.2):
            p.env["now"] = now
            p.ns["_vnf_periodic_auto_resolve"]()
        assert p.ends == ([] if block else [0])
        assert sum(e["type"] == "choice_request" for e in p.events) == int(block)
        return 0

    p.run(native)


@pytest.mark.parametrize("kind", ["drag", "editable", "readonly"])
def test_screen_rebuild_preserves_native_input_veto(kind):
    from test_input_discovery import Drag
    p = pipeline()
    p.ns["_vnf_runtime"].input_discovery_types = {id(Drag): (Drag, "Drag")}

    def rebuild(screens):
        return [{k: s[k] for k in ("_tag", "texts", "choices", "buttons", "value_map")}
                for s in screens]

    p.ns["_vnf_screen_transforms"].append((75, rebuild))

    def native(items):
        p.render()
        field = type("Input", (), {"editable": kind == "editable"})()
        p.screens["nvl"].children.append(Drag() if kind == "drag" else field)
        for now in (12.1, 13.2):
            p.env["now"] = now
            p.ns["_vnf_periodic_auto_resolve"]()
        assert p.ends == ([0] if kind == "readonly" else [])
        assert sum(e["type"] == "choice_request" for e in p.events) == int(kind != "readonly")
        return 0

    p.run(native)


@pytest.mark.parametrize("recovers", [False, True])
def test_incomplete_choice_walk_recovers_or_hands_over_once(recovers):
    from shim_spec_helpers import Text

    class CustomText(Text):
        @property
        def mask(self):
            raise ValueError("unavailable custom property")

    p = pipeline()

    def native(items):
        p.render(extra=Return(1))
        p.screens["extra"].children.append(CustomText("Another option"))
        for now in (12.1, 12.9):
            p.env["now"] = now
            p.ns["_vnf_periodic_auto_resolve"]()
            assert "incomplete_screen_walk" in p.ns["_vnf_autoskip"].pause_reasons
            assert not p.ends and not any(e["type"] == "choice_request" for e in p.events)
        if recovers:
            del p.screens["extra"]
        for now in (13.2, 15.0):
            p.env["now"] = now
            p.ns["_vnf_periodic_auto_resolve"]()
        assert p.ends == ([0] if recovers else [])
        assert sum(e["type"] == "choice_request" for e in p.events) == int(not recovers)
        assert p.ns["_vnf_autoskip"].resolve_value is None
        return 0

    p.run(native)


@pytest.mark.parametrize('where', ['interact', 'menu', 'publish'])
def test_observers_propagate_native_control_transfers(where):
    class Transfer(Exception):
        pass

    def transfer(*args, **kwargs):
        raise Transfer()

    p = pipeline()
    if where == 'interact':
        ns = load_shim_functions('_vnf_visible_scrape_interact_callback', namespace=p.ns)
        ns.update(_vnf_observe_rollback_resume=lambda: None, _vnf_resume_parent_menu=lambda: None,
                  _vnf_scrape_visible_screens=transfer, _VNF_CONTROL_EXCEPTIONS=(Transfer,))
        with pytest.raises(Transfer):
            ns['_vnf_visible_scrape_interact_callback']()
    elif where == 'menu':
        ns = p.ns['_vnf_make_menu_wrapper'].__globals__
        ns.update(_vnf_scrape_visible_screens=transfer, _VNF_CONTROL_EXCEPTIONS=(Transfer,))
        with pytest.raises(Transfer):
            p.run(lambda items: pytest.fail('menu resumed after control transfer'))
    else:
        ns = p.ns['_vnf_push_game_state'].__globals__
        ns.update(_vnf_timed_metadata=transfer, _VNF_CONTROL_EXCEPTIONS=(Transfer,))
        with pytest.raises(Transfer):
            p.render()


@pytest.mark.parametrize("outcome", ["decline", "allow", "no_target", "auto"])
def test_choice_cannot_bypass_custom_button_event(outcome):
    from test_shim_static import exec_shim_nodes
    p = pipeline()
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = outcome == "auto"
    exec_shim_nodes(shim_nodes("_vnf_button_event_overridden", "_vnf_begin_observation",
        "_vnf_observation_max_duration", "_vnf_resolve_act_interaction", "_vnf_cmd_act",
        "_vnf_act_decision_is_current"), ns)
    ns["renpy"].display.behavior = NS(Button=Button)
    ns["_vnf_runtime"].native_button_event = ns["_vnf_key_function"](lambda self, *args: None)
    events = []

    class ConfirmButton(Button):
        def event(self, *args):
            events.append("click")
            return 0 if outcome == "allow" else None

    ns["_vnf_click_root_target"] = lambda w, owner: None if outcome == "no_target" else (w, None)
    ns["_vnf_click_through_root"] = lambda w, target: (True, True, w.event())

    def native(items):
        p.render()
        p.screens["nvl"].children[0].__class__ = ConfirmButton
        p.render()
        p.env["now"] = 12
        if outcome == "auto":
            ns["_vnf_periodic_auto_resolve"]()
        else:
            ns["_vnf_cmd_act"]("act", dict(id="1", nonce="select"))
            ns["_vnf_finish_observation"]()
        return 0

    try:
        p.run(native)
        assert events == (["click"] if outcome in ("allow", "decline") else [])
        assert p.ends == ([0] if outcome == "allow" else [])
    finally:
        p.bridge._durability.close()
