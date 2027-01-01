"""Real scroll producers and lifecycle against the licensed SDK Adjustments."""
import ast
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_nvl_scroll_origin import SDK, environment, _MODULE

NAMES = {'_VNFRequestState', '_VNFPreResolveState', '_vnf_begin_observation',
    '_vnf_observation_max_duration', '_vnf_observation_ready',
    '_vnf_find_choice_scrollbar', '_vnf_prescroll_to_choice', '_vnf_ensure_choice_visible',
    '_vnf_execute_observation', '_vnf_finish_observation', '_vnf_checked_observation_preparation',
    '_vnf_prepare_observation', '_vnf_fail_pre_resolve',
    '_vnf_clear_active_request', '_vnf_set_active_choice_request', '_vnf_set_active_input_request',
    '_vnf_menu_is_current', '_vnf_suspend_foreign_menu',
    '_vnf_menu_pointer_verdict', '_vnf_menu_pointer_targets',
    '_vnf_plan_choice', '_vnf_menu_entry_action', '_vnf_label_words', '_vnf_text_names_label', '_vnf_label_named_by', '_vnf_choice_action_parts', '_vnf_choice_action_facts',
    '_vnf_prepare_menu_choice', '_vnf_run_menu_choice', '_vnf_pointer_snapshot',
    '_vnf_choice_setup_apply', '_vnf_finish_choice_attempt',
    '_vnf_resolve_promoted_choice', '_vnf_resolve_widget_choice',
    '_vnf_resolve_captured_choice', '_vnf_resolve_legacy_choice',
    '_vnf_record_menu_completion', '_vnf_choice_action_kinds',
    '_vnf_observe_legacy_menu', '_vnf_choice_return_value',
    '_vnf_action_is_sensitive', '_vnf_button_is_sensitive',
    '_vnf_external_action_urls', '_vnf_binding_type_name', '_VNFExternalLinkReturned',
    '_vnf_is_sequence', '_vnf_is_list', '_vnf_is_displayable', '_vnf_displayable_children',
    '_vnf_masked_form', '_vnf_visual_input_masked',
    '_vnf_collect_button_actions', '_vnf_is_action_widget', '_vnf_pointer_target_verdict',
    '_vnf_input_type', '_vnf_slider_number', '_vnf_complete_click', '_vnf_release_mouse_claim',
    '_vnf_same_return_value', '_vnf_is_plain_value'}
CODE = compile(ast.Module(body=[n for n in _MODULE.body
    if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in NAMES],
    type_ignores=[]), '<actual observation producers>', 'exec')


def pipeline(version='7.5.2'):
    ns, vp, Adjustment, clock, restarts = environment(version, value=1000, limit=1000, speed=20)
    exec(CODE, ns)
    context = [object()]
    ns['renpy'].game = NS(context=lambda: context[0], contexts=context)
    ns['renpy'].store = NS()
    screen = ns['renpy'].display.focus.focus_list[0].screen
    screen.widgets = {'owned_nvl_viewport': vp}
    ns['renpy'].display.focus.focus_list[0].x = None
    bar = type('Bar', (), {})()
    bar.adjustment = vp.yadjustment
    ns['renpy'].display.focus.focus_list += [NS(screen=screen, widget=bar, x=0, y=0, w=20, h=500)]
    ns['renpy'].display.focus.get_focused = lambda: None
    ns['renpy'].display.focus.old_max_default = 0
    ns['renpy'].config = NS(screen_width=1280, screen_height=720)
    # This fixture uses legacy ui.menu, with no screen-owned choice widgets.
    # Exercise the real reachability policy on its drawn, unblocked render.
    from native_focus_model import Render
    ns['renpy'].display.render = NS(screen_render=Render())
    ns['_vnf_screen_input_snapshot'] = lambda: ([], set())
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    ns['_VNF_NATIVE_DICT_TYPE'], ns['_VNF_NATIVE_LIST_TYPE'] = dict, list
    ns['_VNF_NATIVE_SET_TYPE'] = set
    ns['_vnf_request'] = req = ns['_VNFRequestState']()
    req.request_id = 'owned-menu'
    req.value_map = {5: 'selected-native-value'}
    ns['_vnf_runtime'] = NS(timeline_serial=1, active_menu_serial=1, _vnf_old_max_default=None,
        choice_outline_widget=None,
        action_binding_types={},
        _vnf_choice_pre_resolve_steps={}, _vnf_choice_pre_sets={}, request_poll_owner=None)
    ns['_vnf_preresolve'] = ns['_VNFPreResolveState']()
    items = (('Selected choice', 'selected-native-value'),)
    location = ('owned-nvl.rpy', 100)
    ns['_vnf_current_menu_context'] = [dict(req_id='owned-menu', value_map=dict(req.value_map), layout='custom',
        native_input=(1, 1, context[0], 1, (), None),
        frame=dict(items=items, location=location, legacy_rendered=False, sdk_renderer=True,
                   resolved_by=None, index=None))]
    # Model the successful ui.menu construction callback, as the native wrapper
    # does. A missing choice screen alone is not evidence of a legacy menu.
    ns['_vnf_observe_legacy_menu'](items, location=location)
    assert ns['_vnf_current_menu_context'][0]['frame']['legacy_rendered']
    ns['_vnf_shim_resolved_flag'] = [False]
    ns['_VNF_CONTROL_EXCEPTIONS'] = (type('Jump', (Exception,), {}),)
    ns['_vnf_EndInteraction'] = type('End', (Exception,), {})
    ns['_vnf_log'] = lambda *a: None
    # Ownership tests control rendered geometry; the geometry contract has its
    # own native-layout tests. A600px target centers at400 on this500px page.
    ns['_vnf_choice_content_box'] = lambda adj, target: (600, 100)
    ns['_vnf_text'] = str
    ns['_vnf_receipt'] = lambda **kw: kw
    ns['_vnf_unblock_mouse'] = lambda: None
    ns['_vnf_move_mouse'] = lambda *a: None
    ns['_vnf_stop_request_acquisition'] = lambda: None
    ns['_vnf_retire_request_poll'] = lambda: None
    ns['_vnf_arm_request_poll'] = lambda: None
    ns['_vnf_request_poll_current'] = lambda owner: False
    ns['_vnf_block_mouse'] = lambda: None
    ns['_vnf_report_pending_choice'] = lambda *a, **kw: None
    ns['_vnf_autoskip_request_blocker'] = lambda: None
    ns['_vnf_has_modal_overlay'] = lambda *a: None
    ns['_vnf_hidden_menu_indices'] = lambda *a: set()
    ns['_vnf_highlight_choice'] = lambda *a: None
    ns['_vnf_unwrap_choice_value'] = lambda value: value
    results, events = [], []
    ns['renpy'].exports.end_interaction = results.append
    ns['_vnf_client'] = NS(push_event=events.append, cancel_request_retry=lambda *a: None)
    vars(ns['vnf_player']).update(debug=False, action_timeout=90, pre_resolve_enabled=False,
        allow_user_override=True, choice_delay_speed_scroll=0, choice_delay_offset_scroll=.3,
        choice_delay_speed_no_scroll=0, choice_delay_offset_no_scroll=.3)
    ns['_vnf_nvl_auto_scroll_tick']()
    ns['_vnf_nvl_scroll_in_progress']()  # Start the ordinary bottom grace.
    clock[0] += 80  # The native reproduction starts on an already read page.
    assert not ns['_vnf_nvl_scroll_in_progress']()
    return NS(ns=ns, vp=vp, Adjustment=Adjustment, clock=clock, context=context,
              screen=screen, bar=bar, results=results, events=events, restarts=restarts)


def arm(p):
    p.ns['_vnf_begin_observation'](5)
    p.ns['_vnf_request'].focus_applied = True


def scroll(p):
    assert p.ns['_vnf_prescroll_to_choice'](5, 11, [])
    assert p.vp.yadjustment.value == 400


def rebuild(p, *, named=True, same_screen=True):
    old = p.vp
    p.vp = type(old)()
    p.vp.yadjustment = p.Adjustment(range=1000.0, value=old.yadjustment.value, page=500.0)
    if not same_screen:
        p.screen = NS(screen_name=('nvl',), widgets={})
    if named:
        p.screen.widgets['owned_nvl_viewport'] = p.vp
    p.bar.adjustment = p.vp.yadjustment
    p.ns['renpy'].display.focus.focus_list = [NS(screen=p.screen, widget=p.vp, x=None),
        NS(screen=p.screen, widget=p.bar, x=0, y=0, w=20, h=500)]


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('replacement', [False, True])
def test_actual_prescroll_does_not_add_nvl_wait_and_finishes_native_value(version, replacement):
    p = pipeline(version)
    arm(p)
    scroll(p)
    claim = p.ns['_vnf_request'].scroll_claim
    assert claim is not None
    if replacement:
        rebuild(p)
    p.clock[0] += .2
    p.ns['_vnf_nvl_auto_scroll_tick']()
    p.ns['_vnf_execute_observation']()
    assert p.results == []  # Ordinary configured highlight delay still applies.
    assert p.vp.yadjustment.value == 400
    p.clock[0] += .2
    p.ns['_vnf_nvl_auto_scroll_tick']()
    p.ns['_vnf_execute_observation']()
    assert p.results == ['selected-native-value']
    assert p.ns['_vnf_request'].scroll_claim is None
    assert p.ns['_vnf_request'].obs_start is None
    p.clock[0] += 3.9
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.vp.yadjustment.value == 400
    p.clock[0] += .2
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.vp.yadjustment.value == pytest.approx(402)


@pytest.mark.parametrize('version', SDK)
def test_visible_choice_no_motion_retains_normal_paging_and_human_delay(version):
    p = pipeline(version)
    arm(p)
    p.vp.yadjustment.change(400)  # Human, not a shim highlight.
    p.ns['_vnf_nvl_auto_scroll_tick']()
    # Same-position prescroll must not claim or waive reading.
    scroll(p)
    assert p.ns['_vnf_request'].scroll_claim is None
    p.clock[0] += 4
    p.ns['_vnf_execute_observation']()
    assert p.results == []
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.vp.yadjustment.value == 400
    p.clock[0] += 30
    p.ns['_vnf_nvl_auto_scroll_tick']()
    p.ns['_vnf_execute_observation']()
    assert p.results == []  # Bottom reading grace remains.
    p.clock[0] += 2.01
    p.ns['_vnf_execute_observation']()
    assert p.results == ['selected-native-value']


@pytest.mark.parametrize('direction', ['up', 'down'])
def test_actual_post_highlight_correction_claims_before_write(direction):
    p = pipeline()
    arm(p)
    p.vp.yadjustment.change(400)
    writes = []
    original = p.vp.yadjustment.change
    def changed(value):
        writes.append(p.ns['_vnf_request'].scroll_claim is not None)
        p.ns['_vnf_nvl_auto_scroll_tick']()  # Synchronous native callback cannot fight the act.
        original(value)
    p.vp.yadjustment.change = changed
    p.ns['_vnf_ensure_choice_visible'](NS(y=-50 if direction == 'up' else 520, h=40))
    assert writes == [True]
    assert p.vp.yadjustment.value == (310 if direction == 'up' else 500)
    assert not p.ns['_vnf_nvl_scroll_in_progress']()


@pytest.mark.parametrize('exit_kind', ['finish', 'fail', 'clear', 'choice_replaced', 'input_replaced',
    'new_observation', 'disabled', 'context', 'timeline', 'poll_token', 'disappeared', 'same_tag_new_root'])
def test_claim_retires_on_each_operation_exit_or_loss_of_owner(exit_kind):
    p = pipeline()
    arm(p); scroll(p)
    old = p.ns['_vnf_request'].scroll_claim
    p.clock[0] += 20
    if exit_kind == 'finish': p.ns['_vnf_finish_observation']()
    elif exit_kind == 'fail': p.ns['_vnf_fail_pre_resolve']('injected')
    elif exit_kind == 'clear': p.ns['_vnf_clear_active_request']()
    elif exit_kind == 'choice_replaced': p.ns['_vnf_set_active_choice_request']('new', {1: 'new'})
    elif exit_kind == 'input_replaced': p.ns['_vnf_set_active_input_request']('input')
    elif exit_kind == 'new_observation': arm(p)
    elif exit_kind == 'disabled':
        p.ns['vnf_player'].enabled = False
        p.ns['_vnf_execute_observation']()
    else:
        if exit_kind == 'context': p.context[0] = object()
        elif exit_kind == 'timeline': p.ns['_vnf_runtime'].timeline_serial += 1
        elif exit_kind == 'poll_token': p.ns['_vnf_request'].poll_token = object()
        elif exit_kind == 'disappeared': p.ns['renpy'].display.focus.focus_list = []
        elif exit_kind == 'same_tag_new_root': rebuild(p, same_screen=False)
        p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.ns['_vnf_request'].scroll_claim is None
    assert p.vp.yadjustment.value == 400
    assert old['owner'] is not None


def test_other_viewport_keeps_pacing_and_claim_cannot_migrate_by_tag_or_geometry():
    p = pipeline()
    arm(p); scroll(p)
    first = NS(screen=p.screen, widget=type(p.vp)())
    first.widget.yadjustment = p.Adjustment(range=1000.0, value=100, page=500.0)
    p.ns['renpy'].display.focus.focus_list.insert(0, first)
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.ns['_vnf_nvl_scroll_in_progress']()
    p.clock[0] += 5
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert first.widget.yadjustment.value == 120
    assert p.vp.yadjustment.value == 400
    p.ns['_vnf_release_choice_scroll']()
    assert p.ns['_vnf_scroll'].adj is first.widget.yadjustment
    p.clock[0] += 1
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert first.widget.yadjustment.value == 140


@pytest.mark.parametrize('new_owner', [False, True])
@pytest.mark.parametrize('error_type', [ValueError, KeyboardInterrupt])
def test_native_write_failure_releases_only_its_captured_claim(error_type, new_owner):
    p = pipeline()
    arm(p)
    retained = []
    def fail(value):
        if new_owner:
            arm(p)
            p.ns['_vnf_request'].scroll_claim = successor = dict(owner=object())
            retained.append(successor)
        raise error_type('native adjustment failed')
    p.vp.yadjustment.change = fail
    with pytest.raises(error_type):
        p.ns['_vnf_change_choice_scroll'](p.vp.yadjustment, 400)
    assert p.ns['_vnf_request'].scroll_claim is (retained[0] if new_owner else None)


TRANSITIONS = st.lists(st.tuples(st.sampled_from(['wait', 'act', 'release', 'viewer', 'rebuild']),
    st.integers(min_value=0, max_value=30)), min_size=1, max_size=50)

@given(TRANSITIONS)
@settings(max_examples=100, deadline=None)
def test_generated_claim_and_human_trajectory(events):
    p = pipeline()
    # Independent ownership schedule; never use implementation fields as oracle.
    value, owned = 1000.0, False
    start, origin = p.clock[0], value
    for event, n in events:
        if event == 'wait': p.clock[0] += n / 10.
        elif event == 'act':
            arm(p)
            if owned:
                start, origin = p.clock[0], value
            owned = False
            target = n * 1000. / 30
            if target != value:
                p.ns['_vnf_change_choice_scroll'](p.vp.yadjustment, target)
                value, owned = target, True
        elif event == 'release':
            if owned:
                start, origin = p.clock[0], value
            p.ns['_vnf_release_choice_scroll']()
            owned = False
        elif event == 'viewer':
            target = n * 1000. / 30
            if target != value:
                value = target
                owned = False
                start, origin = p.clock[0], value
                p.vp.yadjustment.change(value)
        elif event == 'rebuild': rebuild(p)
        if owned:
            start, origin = p.clock[0], value
        else:
            value = min(1000., origin + max(0., p.clock[0] - start - 4) * 20)
        p.ns['_vnf_nvl_auto_scroll_tick']()
        assert p.vp.yadjustment.value == pytest.approx(value)
        if owned:
            assert not p.ns['_vnf_nvl_scroll_in_progress']()

@pytest.mark.parametrize('version', SDK)
def test_viewer_movement_after_owned_write_retires_claim_and_restores_reading(version):
    p = pipeline(version)
    arm(p); scroll(p)
    p.vp.yadjustment.change(100)
    p.clock[0] += .4
    p.ns['_vnf_nvl_auto_scroll_tick']()
    p.ns['_vnf_execute_observation']()
    assert p.ns['_vnf_request'].scroll_claim is None
    assert p.results == []
    assert p.ns['_vnf_nvl_scroll_in_progress']()
    p.clock[0] += 3.9
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.vp.yadjustment.value == 100
    p.clock[0] += .2
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.vp.yadjustment.value == pytest.approx(102)


@pytest.mark.parametrize('visible_count', [0, 3])
def test_actual_highlight_offscreen_path_owns_scroll_then_executes_without_reading_wait(visible_count):
    p = pipeline()
    node = next(n for n in _MODULE.body if isinstance(n, ast.FunctionDef)
                and n.name == '_vnf_highlight_choice')
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<actual highlight>', 'exec'), p.ns)
    p.ns['_vnf_runtime']._vnf_active_choices = [dict(label='choice %d' % i) for i in range(1, 12)]
    p.ns['_vnf_current_menu_context'][0]['choices'] = [dict(index=i, label='choice %d' % i) for i in range(1, 12)]
    p.ns['_vnf_is_sequence'] = lambda value: isinstance(value, (tuple, list))
    for i in range(visible_count):
        widget = NS(action=NS(value=i))
        p.ns['renpy'].display.focus.focus_list.append(
            NS(screen=p.screen, widget=widget, x=100, y=100+i*100, w=200, h=50))
    p.ns['_vnf_begin_observation'](5)
    p.ns['_vnf_execute_observation']()  # Real highlight sees only other on-screen choices.
    assert p.vp.yadjustment.value == 400
    assert p.ns['_vnf_request'].scroll_claim is not None
    p.clock[0] += .4
    p.ns['_vnf_nvl_auto_scroll_tick']()
    p.ns['_vnf_execute_observation']()
    assert p.results == ['selected-native-value']
    assert p.ns['_vnf_request'].scroll_claim is None


@pytest.mark.parametrize('new_owner', [False, True])
def test_control_unwind_after_highlight_releases_only_same_observation(new_owner):
    p = pipeline()
    arm(p)
    p.ns['_vnf_request'].focus_applied = False
    error = p.ns['_VNF_CONTROL_EXCEPTIONS'][0]
    retained = []
    def highlight(target):
        scroll(p)
        if new_owner:
            arm(p)
            p.ns['_vnf_change_choice_scroll'](p.vp.yadjustment, 300)
            retained.append(p.ns['_vnf_request'].scroll_claim)
        raise error('native control flow')
    p.ns['_vnf_highlight_choice'] = highlight
    with pytest.raises(error):
        p.ns['_vnf_execute_observation']()
    assert p.ns['_vnf_request'].scroll_claim is (retained[0] if new_owner else None)


@pytest.mark.parametrize('named', [False, True])
def test_replaced_widget_requires_native_id_not_only_screen_or_equal_geometry(named):
    p = pipeline()
    if not named: p.screen.widgets.clear()
    arm(p); scroll(p)
    rebuild(p, named=named)
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert (p.ns['_vnf_request'].scroll_claim is not None) is named
    assert p.ns['_vnf_nvl_scroll_in_progress']() is (not named)


def test_non_act_prescroll_does_not_claim_or_waive_pacing():
    p = pipeline()
    scroll(p)
    assert p.ns['_vnf_request'].scroll_claim is None
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.ns['_vnf_nvl_scroll_in_progress']()


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('detect_first', [True, False])
def test_viewer_scroll_wins_over_repeated_highlight_and_correction(version, detect_first):
    p = pipeline(version)
    arm(p)
    scroll(p)
    p.vp.yadjustment.change(250)  # Native wheel/bar change after the act's write.
    if detect_first:
        p.ns['_vnf_nvl_auto_scroll_tick']()
    for _ in range(4):
        assert not p.ns['_vnf_prescroll_to_choice'](5, 11, [])
        p.ns['_vnf_ensure_choice_visible'](NS(y=520, h=40))
        p.ns['_vnf_nvl_auto_scroll_tick']()
        p.clock[0] += .05
    assert p.vp.yadjustment.value == 250
    assert p.ns['_vnf_request'].scroll_claim is None
    assert p.ns['_vnf_nvl_scroll_in_progress']()
    # Yielding belongs to this observation; a subsequent deliberate act may scroll.
    arm(p)
    scroll(p)
    assert p.ns['_vnf_request'].scroll_claim is not None


def test_replacing_the_choice_cancels_its_running_setup_steps():
    """A resync during an act's setup steps once sent
    "not selected", then the steps finished and selected the choice anyway."""
    p = pipeline()
    reports = []
    p.ns['_vnf_report_pending_choice'] = lambda ok, error=None, **kw: reports.append((ok, error))
    p.ns['_vnf_preresolve'].steps = ['owned setup step']
    p.ns['_vnf_request'].action_nonce = 'owned-act'
    p.ns['_vnf_set_active_choice_request']('new', {1: 'new'})
    assert not p.ns['_vnf_preresolve'].steps
    assert len(reports) == 1 and reports[0][0] is False
    assert reports[0][1].startswith('Choice setup failed')


def test_choice_setup_resumes_same_attempt_but_new_act_starts_fresh():
    p = pipeline()
    arm(p)
    first = p.ns['_vnf_request'].choice_attempt
    first['setup_applied'] = True
    p.clock[0] += 1
    p.ns['_vnf_begin_observation'](5, resume=True)
    assert p.ns['_vnf_request'].choice_attempt is first
    assert p.ns['_vnf_request'].obs_deadline == first['deadline']
    p.ns['_vnf_begin_observation'](5)
    assert p.ns['_vnf_request'].choice_attempt is not first
    assert p.ns['_vnf_request'].choice_attempt['setup_applied'] is False
