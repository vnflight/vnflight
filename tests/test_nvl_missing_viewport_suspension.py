"""A missing render may suspend one existing scroll token, never acquire another."""
import ast

import pytest

from test_nvl_choice_scroll_ownership import arm, scroll
from test_nvl_unnamed_viewport_route import route_pipeline, native_rebuild
from test_nvl_scroll_origin import SDK, _MODULE


def fixture(version='7.5.2'):
    p = route_pipeline(version)
    p.fresh = [True]
    p.shown = [True]
    p.blocked = [False]
    p.ns['_vnf_focus_snapshot_is_current'] = lambda: p.fresh[0]
    p.ns['_vnf_screen_input_snapshot'] = lambda: (
        [('screens', 'nvl', p.screen, p.screen, True, False)] if p.shown[0] else [], set())
    p.ns['_vnf_screen_root_blocker'] = lambda root, snapshot: 'modal' if p.blocked[0] else None
    # The pending receipt publishes through the one receipt path.
    nodes = [n for n in _MODULE.body if isinstance(n, ast.FunctionDef)
             and n.name in ('_vnf_report_pending_choice', '_vnf_publish_command_result')]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<actual pending receipt>', 'exec'), p.ns)
    p.ns.setdefault('_vnf_remember_command_result', lambda nonce, event: None)
    arm(p); scroll(p)
    p.ns['_vnf_request'].action_nonce = 'original-act'
    p.claim = p.ns['_vnf_request'].scroll_claim
    p.focuses = p.ns['renpy'].display.focus.focus_list
    return p


def missing(p):
    p.ns['renpy'].display.focus.focus_list = []
    p.ns['_vnf_nvl_auto_scroll_tick']()


def restore(p):
    p.ns['renpy'].display.focus.focus_list = p.focuses
    native_rebuild(p)


@pytest.mark.parametrize('version', SDK)
def test_fresh_proved_return_resumes_same_claim_without_reading_delay(version):
    p = fixture(version)
    missing(p)
    until = p.claim['suspended_until']
    assert p.ns['_vnf_request'].scroll_claim is p.claim
    assert p.ns['_vnf_nvl_scroll_in_progress']()
    p.clock[0] += .2
    restore(p)
    assert p.vp.yadjustment is not p.claim['adj']  # Proven route may rebuild its adjustment.
    assert p.ns['_vnf_choice_scroll_guard']()
    assert p.ns['_vnf_request'].scroll_claim is p.claim
    assert 'suspended_until' not in p.claim
    assert until == pytest.approx(p.clock[0] + .45)
    assert not p.ns['_vnf_nvl_scroll_in_progress']()
    p.clock[0] += 1
    p.ns['_vnf_execute_observation']()
    assert p.results == ['selected-native-value']


@pytest.mark.parametrize('version', SDK)
def test_permanent_absence_refuses_once_under_original_nonce_at_fixed_deadline(version):
    p = fixture(version)
    missing(p)
    until = p.claim['suspended_until']
    for _ in range(3):
        p.clock[0] += .1
        p.ns['_vnf_execute_observation']()
        assert p.claim['suspended_until'] == until
        assert not p.results and not p.events
    p.clock[0] = until + .001
    p.ns['_vnf_execute_observation']()
    p.ns['_vnf_execute_observation']()
    assert not p.results and len(p.events) == 1
    assert p.events[0]['nonce'] == 'original-act'
    assert p.events[0]['success'] is False
    assert p.events[0]['reason'] == 'choice_viewport_unavailable'
    assert p.ns['_vnf_request'].state == p.ns['_VNFRequestState'].POLLING


@pytest.mark.parametrize('entry', ['deadline', 'direct_finish', 'exception_fallback'])
def test_no_observation_exit_bypasses_missing_evidence(entry):
    p = fixture()
    if entry == 'exception_fallback':
        def break_highlight(target):
            p.ns['renpy'].display.focus.focus_list = []
            raise RuntimeError('owned highlight failure after renderer loss')
        p.ns['_vnf_request'].focus_applied = False
        p.ns['_vnf_highlight_choice'] = break_highlight
        p.ns['_vnf_execute_observation']()
    else:
        p.ns['renpy'].display.focus.focus_list = []
        if entry == 'deadline':
            p.ns['_vnf_request'].obs_deadline = p.clock[0] - 1
            p.ns['_vnf_execute_observation']()
        else:
            p.ns['_vnf_finish_observation']()
    assert not p.results
    if not p.events:
        assert p.ns['_vnf_request'].scroll_claim is p.claim
        p.clock[0] += .66
        p.ns['_vnf_finish_observation']()
    assert len(p.events) == 1 and p.events[0]['reason'] == 'choice_viewport_unavailable'


def test_no_writes_or_auto_pacing_while_snapshot_is_absent_or_stale():
    p = fixture()
    missing(p)
    assert not p.ns['_vnf_change_choice_scroll'](p.vp.yadjustment, 700)
    assert p.vp.yadjustment.value == 400
    p.clock[0] += .2
    restore(p)
    p.fresh[0] = False
    p.ns['_vnf_nvl_auto_scroll_tick']()
    assert p.vp.yadjustment.value == 400
    assert not p.ns['_vnf_change_choice_scroll'](p.vp.yadjustment, 750)
    assert p.ns['_vnf_request'].scroll_claim is p.claim


@pytest.mark.parametrize('change', ['range', 'page', 'definition', 'source', 'duplicate', 'screen', 'modal'])
def test_conflicting_return_never_reacquires_or_executes(change):
    p = fixture()
    missing(p)
    p.clock[0] += .2
    restore(p)
    if change in ('value', 'range', 'page'):
        setattr(p.vp.yadjustment, change, getattr(p.vp.yadjustment, change) + 1)
    elif change == 'definition': p.screen.screen = object()
    elif change == 'source': p.vp._location = ('other.rpy', 50)
    elif change == 'duplicate':
        peer = type(p.vp)(); peer._location = p.vp._location
        p.screen.child.children.append(peer)
    elif change == 'screen': p.shown[0] = False
    else: p.blocked[0] = True
    if change in ('source', 'duplicate'):
        # No matched viewport may be temporary; the fixed grace still bounds it.
        p.clock[0] += .5
    p.ns['_vnf_execute_observation']()
    assert p.ns['_vnf_request'].scroll_claim is None
    assert not p.results and len(p.events) == 1
    assert p.events[0]['nonce'] == 'original-act'


@pytest.mark.parametrize('change', ['context', 'poll', 'timeline', 'owner', 'new_act'])
def test_stale_suspension_cannot_refuse_a_successor_nonce(change):
    p = fixture()
    missing(p)
    if change == 'context': p.context[0] = object()
    elif change == 'poll': p.ns['_vnf_request'].poll_token = object()
    elif change == 'timeline': p.ns['_vnf_runtime'].timeline_serial += 1
    elif change == 'owner': p.ns['_vnf_request'].scroll_owner = object()
    else: p.ns['_vnf_begin_observation'](5)
    p.ns['_vnf_request'].action_nonce = 'successor-act'
    assert p.ns['_vnf_choice_scroll_guard']()
    assert p.ns['_vnf_request'].scroll_claim is None
    assert p.ns['_vnf_request'].action_nonce == 'successor-act' and not p.events


def test_discovery_exception_is_a_refusal_and_native_control_flow_is_preserved():
    for control in (False, True):
        p = fixture()
        error = p.ns['_VNF_CONTROL_EXCEPTIONS'][0]('native jump') if control else RuntimeError('discovery failed')
        p.ns['_vnf_screen_input_snapshot'] = lambda: (_ for _ in ()).throw(error)
        p.ns['renpy'].display.focus.focus_list = []
        if control:
            with pytest.raises(type(error)) as caught:
                p.ns['_vnf_finish_observation']()
            assert caught.value is error and not p.events
        else:
            p.ns['_vnf_finish_observation']()
            assert p.events[0]['reason'] == 'choice_viewport_unavailable'
        assert not p.results


def test_wall_clock_going_back_cannot_extend_the_missing_grace():
    p = fixture()
    clock = [1.0]
    p.ns['_vnf_time_monotonic'] = lambda: clock[0]
    missing(p)
    p.clock[0] -= 100
    clock[0] += .66
    assert not p.ns['_vnf_choice_scroll_guard']()
    assert p.events[0]['reason'] == 'choice_viewport_unavailable'
    assert not p.results


@pytest.mark.parametrize('change', ['context', 'poll', 'timeline', 'new_act', 'disabled', 'input', 'cancelled'])
def test_discovery_cannot_resume_or_commit_across_request_scope_change(change):
    p = fixture()
    missing(p)
    snapshot = p.ns['_vnf_screen_input_snapshot']
    def changing_snapshot():
        result = snapshot()
        if change == 'context': p.context[0] = object()
        elif change == 'poll': p.ns['_vnf_request'].poll_token = object()
        elif change == 'timeline': p.ns['_vnf_runtime'].timeline_serial += 1
        elif change == 'disabled': p.ns['vnf_player'].enabled = False
        elif change == 'input': p.ns['_vnf_request'].is_input = True
        elif change == 'cancelled': p.ns['_vnf_request'].obs_start = None
        else: p.ns['_vnf_begin_observation'](5)
        p.ns['_vnf_request'].action_nonce = 'successor-act'
        return result
    p.ns['_vnf_screen_input_snapshot'] = changing_snapshot
    p.ns['_vnf_finish_observation']()
    assert p.ns['_vnf_request'].scroll_claim is None
    assert p.ns['_vnf_request'].action_nonce == 'successor-act'
    assert not p.results and not p.events


@pytest.mark.parametrize('version', SDK)
def test_fresh_adjustment_restores_position_after_observed_absence(version):
    p = fixture(version)
    missing(p)
    p.clock[0] += .2
    restore(p)
    p.vp.yadjustment.change(p.vp.yadjustment.range)
    assert p.ns['_vnf_choice_scroll_guard']()
    assert p.vp.yadjustment.value == p.claim['last_value'] == 400
    assert p.claim['adj'] is p.vp.yadjustment
    p.clock[0] += 1
    p.ns['_vnf_execute_observation']()
    assert p.results == ['selected-native-value']


def test_retained_adjustment_edit_during_gap_is_not_overwritten():
    p = fixture()
    missing(p)
    p.ns['renpy'].display.focus.focus_list = p.focuses
    p.vp.yadjustment.change(500)
    assert not p.ns['_vnf_choice_scroll_guard']()
    assert p.vp.yadjustment.value == 500
    assert p.events[0]['reason'] == 'choice_viewport_unavailable'
