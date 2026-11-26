"""Live action budgets survive wall-clock corrections, including clock origin 0."""
import ast
from types import SimpleNamespace as NS

import pytest

from test_shim_static import exec_shim_nodes, load_shim_functions, parse_shim_python


def observation_fixture(origin):
    elapsed, wall, shown, finished = [origin], [1700000000.0], [], []
    ns = load_shim_functions('_vnf_begin_observation', '_vnf_execute_observation',
        '_vnf_execute_pre_resolve_steps', namespace={
            '_vnf_elapsed_time': lambda: elapsed[0],
            '_vnf_time': NS(time=lambda: wall[0]),
            '_vnf_time_module': NS(time=lambda: wall[0]),
            'vnf_player': NS(enabled=True, action_timeout=30, typing_speed=2,
                             post_typing_delay=0, pre_resolve_step_delay=2),
            '_vnf_release_choice_scroll': lambda: None,
            '_vnf_stop_request_acquisition': lambda: None,
            '_vnf_finish_choice_attempt': lambda *args: None,
            '_vnf_input_observation_current': lambda: True,
            '_vnf_input_blocked_by_modal': lambda: False,
            '_vnf_choice_scroll_guard': lambda: True,
            '_vnf_show_input_text': lambda text: shown.append(text) or True,
        })
    classes = {'_VNFRequestState', '_VNFPreResolveState'}
    exec_shim_nodes([node for node in parse_shim_python().body
        if isinstance(node, ast.ClassDef) and node.name in classes], ns)
    # This fixture isolates pacing from the native input ownership/Enter
    # contract, which runs against SDK code in test_native_input_submission.
    # Install boundaries after the loader has supplied its real helpers.
    ns['_vnf_input_observation_current'] = lambda: True
    ns['_vnf_input_blocked_by_modal'] = lambda: False
    ns['_vnf_choice_scroll_guard'] = lambda: True
    ns['_vnf_show_input_text'] = lambda text: shown.append(text) or True
    ns['_vnf_request'] = request = ns['_VNFRequestState']()
    ns['_vnf_preresolve'] = ns['_VNFPreResolveState']()
    request.is_input = True
    def finish():
        finished.append(elapsed[0])
        request.reset()
    ns['_vnf_finish_observation'] = finish
    ns['_vnf_complete_pre_resolve_sequence'] = lambda: finished.append(elapsed[0])
    ns['_vnf_fail_pre_resolve'] = lambda *args, **kw: pytest.fail(str(args))
    return NS(ns=ns, elapsed=elapsed, wall=wall, shown=shown, finished=finished,
              request=request, steps=ns['_vnf_preresolve'])


@pytest.mark.parametrize('origin', [0.0, 500.0])
@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_input_observation_uses_elapsed_typing_and_completes_once(origin, wall_jump):
    p = observation_fixture(origin)
    p.ns['_vnf_begin_observation']('abcd')
    p.ns['_vnf_execute_observation']()
    assert p.shown == [''] and not p.finished
    p.wall[0] += wall_jump
    p.elapsed[0] += .5
    p.ns['_vnf_execute_observation']()
    assert p.shown[-1] == 'a' and not p.finished
    p.elapsed[0] = origin + 2
    p.ns['_vnf_execute_observation']()
    p.ns['_vnf_execute_observation']()
    assert p.shown[-1] == 'abcd'
    assert p.finished == [origin + 2]


@pytest.mark.parametrize('origin', [0.0, 500.0])
@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_setup_wait_has_one_elapsed_start_per_step(origin, wall_jump):
    p = observation_fixture(origin)
    p.steps.button_only = True
    p.steps.steps = [dict(type='wait', duration=2), dict(type='wait', duration=2)]
    tick = p.ns['_vnf_execute_pre_resolve_steps']
    tick()
    p.wall[0] += wall_jump
    p.elapsed[0] += 1.99
    tick()
    assert p.steps.step_idx == 0 and not p.finished
    p.elapsed[0] = origin + 2
    tick()
    assert p.steps.step_idx == 1
    tick()  # A fresh timer for the next step, at the same elapsed instant.
    p.wall[0] -= 2 * wall_jump
    p.elapsed[0] = origin + 3.99
    tick()
    assert p.steps.step_idx == 1
    p.elapsed[0] = origin + 4
    tick()
    assert p.steps.step_idx == 2
    tick()
    assert p.finished == [origin + 4]


@pytest.mark.parametrize('origin', [0.0, 500.0])
@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_back_timeout_is_bounded_without_cancelling_early(origin, wall_jump):
    from test_shim_back_readiness import env, queue
    ns, events, cache, elapsed, _, _, _ = env()
    elapsed[0] = origin
    wall = [1700000000.0]
    ns['_vnf_elapsed_time'] = lambda: elapsed[0]
    ns['_vnf_time'] = NS(time=lambda: wall[0])
    queue(ns)
    wall[0] += wall_jump
    elapsed[0] = origin + 29.99
    ns['_vnf_back_watchdog']()
    assert not events and ns['_vnf_native_action_queue'] is not None
    elapsed[0] = origin + 30
    ns['_vnf_back_watchdog']()
    ns['_vnf_back_watchdog']()
    assert len(events) == 1 and events[0]['execution_applied'] is False
    assert cache['back-1'] == events[0]
    assert ns['_vnf_native_action_queue'] is None


@pytest.mark.parametrize('origin', [0.0, 500.0])
@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_button_admission_and_execution_share_the_elapsed_clock(origin, wall_jump):
    from test_queued_click_producers import producer_trace
    result = producer_trace(True, 'observation', {}, 'clock-owned',
                            elapsed_origin=origin, wall_jump=wall_jump, delay=2)
    assert result['calls'] == ['executed']


@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_stale_choice_expires_at_its_original_elapsed_deadline(wall_jump):
    from test_nvl_choice_scroll_ownership import pipeline, arm
    p = pipeline()
    wall = [1700000000.0]
    p.ns['_vnf_time'] = NS(time=lambda: wall[0])
    arm(p)
    deadline = p.ns['_vnf_request'].obs_deadline
    failures = []
    p.ns['_vnf_report_pending_choice'] = lambda *args, **kw: failures.append((args, kw))
    p.ns['_vnf_focus_snapshot_is_current'] = lambda: False
    wall[0] += wall_jump
    p.clock[0] = deadline - .01
    p.ns['_vnf_finish_observation']()
    assert not failures and not p.results
    p.clock[0] = deadline
    p.ns['_vnf_finish_observation']()
    p.ns['_vnf_execute_observation']()
    assert len(failures) == 1 and failures[0][1]['reason'] == 'control_unavailable'
    assert not p.results


@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_missing_viewport_grace_never_outlives_the_observation(wall_jump):
    from test_nvl_missing_viewport_suspension import fixture
    p = fixture()
    wall = [1700000000.0]
    p.ns['_vnf_time'] = NS(time=lambda: wall[0])
    p.ns['_vnf_request'].obs_deadline = p.clock[0] + .2
    p.ns['renpy'].display.focus.focus_list = []
    wall[0] += wall_jump
    assert not p.ns['_vnf_choice_scroll_guard']()
    assert p.claim['suspended_until'] == p.clock[0] + .2
    assert not p.events
    p.clock[0] += .2
    assert not p.ns['_vnf_choice_scroll_guard']()
    assert len(p.events) == 1 and p.events[0]['reason'] == 'choice_viewport_unavailable'
