import types

import pytest
from test_shim_static import load_shim_functions


def env():
    events, cache, clock = [], {}, [0.0]
    context = object()
    focus = types.SimpleNamespace(focus_list=[])
    screens = {}
    accepted = [True]
    def post(event, **kw):
        if not accepted[0]:
            return None
        events.append(dict(event))
        return object()
    ns = load_shim_functions(
        '_vnf_queue_back_action', '_vnf_publish_back_result',
        '_vnf_back_watchdog', '_vnf_begin_back_capture', '_vnf_finish_back_capture',
        namespace={
            '_vnf_native_action_queue': None,
            # Back pushes an event; a restored frame queues its post directly.
            '_vnf_client': types.SimpleNamespace(
                push_event=post, _queue_post=lambda path, event, **kw: post(event, **kw)),
            '_vnf_remember_command_result': lambda nonce, event: cache.update({nonce: event}),
            '_vnf_time': types.SimpleNamespace(time=lambda: clock[0]),
            '_vnf_elapsed_time': lambda: clock[0],
            'renpy': types.SimpleNamespace(game=types.SimpleNamespace(context=lambda: context),
                display=types.SimpleNamespace(focus=focus), store=types.SimpleNamespace(main_menu=False),
                exports=types.SimpleNamespace(get_screen=screens.get)),
            '_vnf_deferred_choice': [None],
            '_vnf_request': types.SimpleNamespace(request_id=None),
            '_vnf_is_generic_game_menu_showing': lambda **kw: False,
            '_vnf_detect_context': lambda **kw: {'context': 'in_game'},
        })
    return ns, events, cache, clock, focus, screens, accepted


def queue(ns, **kw):
    action = object()
    ns['_vnf_queue_back_action'](action, {'nonce': 'back-1', 'instance_id': 'game', 'reset_generation': 2}, **kw)
    return action


def render(ns, focus, interactions=()):
    focus.focus_list = []
    assert ns['_vnf_begin_back_capture']()
    state = ns['_vnf_back_pending']
    state['capture']['game_state'] = {'type': 'game_state', 'interactions': list(interactions)}
    ns['_vnf_finish_back_capture']()


def test_back_requires_execution_fresh_frame_and_coherent_pending_owner():
    ns, events, cache, _, focus, _, _ = env()
    action = queue(ns)
    ns['_vnf_queue_back_action'](object(), {'nonce': 'back-1'})
    assert ns['_vnf_native_action_queue'] is action
    assert not ns['_vnf_begin_back_capture']()
    state = ns['_vnf_back_pending']
    state['phase'] = 'executed'
    assert not ns['_vnf_begin_back_capture']()
    ns['_vnf_request'].request_id = 'parent'
    render(ns, focus, [{'type': 'choice', 'label': 'Continue'}])
    assert events == []
    ns['_vnf_request_snapshots']['parent'] = {'type': 'choice_request', 'id': 'parent', 'choices': ['Continue']}
    render(ns, focus, [{'type': 'choice', 'label': 'Continue'}])
    assert len(events) == 1
    result = events[0]
    assert result['success'] and result['presentation_ready']
    assert result['pending_request']['id'] == 'parent'
    assert result['context'] == {'context': 'in_game'}
    assert result['instance_id'] == 'game' and result['reset_generation'] == 2
    assert cache['back-1'] == result
    assert ns['_vnf_back_pending'] is None


def test_back_waits_for_hidden_target_and_paced_choice_activation():
    ns, events, _, _, focus, screens, _ = env()
    queue(ns, target='equipment')
    ns['_vnf_back_pending']['phase'] = 'executed'
    focus.focus_list = []
    screens['equipment'] = object()
    assert not ns['_vnf_begin_back_capture']()
    screens.clear()
    ns['_vnf_deferred_choice'][0] = object()
    assert not ns['_vnf_begin_back_capture']()
    ns['_vnf_deferred_choice'][0] = None
    render(ns, focus)
    assert events[0]['success']


def test_back_outbox_pressure_retains_exact_final_result_without_reexecution():
    ns, events, cache, clock, focus, _, accepted = env()
    queue(ns)
    state = ns['_vnf_back_pending']
    state['phase'] = 'executed'
    ns['_vnf_native_action_queue'] = None
    accepted[0] = False
    render(ns, focus)
    final = state['final_event']
    assert events == [] and cache == {}
    clock[0] = 40
    ns['_vnf_back_watchdog']()
    assert state['final_event'] is final and final['success']
    accepted[0] = True
    ns['_vnf_back_watchdog']()
    assert events == [final] and ns['_vnf_native_action_queue'] is None


def test_back_timeout_cancels_unexecuted_action_and_never_claims_application():
    ns, events, _, clock, _, _, _ = env()
    queue(ns)
    clock[0] = 31
    ns['_vnf_back_watchdog']()
    assert events[0]['success'] is False
    assert events[0]['execution_applied'] is False
    assert ns['_vnf_native_action_queue'] is None


def test_back_native_failure_never_has_ready_snapshot():
    ns, events, _, _, _, _, _ = env()
    queue(ns)
    ns['_vnf_publish_back_result'](False, 'native action failed')
    assert events[0]['error'] == 'native action failed'
    assert events[0]['success'] is False
    assert 'presentation_ready' not in events[0]


@pytest.mark.parametrize("outcome", ["return", "error", "cancel"])
def test_native_executor_defers_completion_and_reports_real_failure(outcome):
    ns, events, _, _, focus, _, _ = env()
    class End(Exception):
        pass
    class Cancel(Exception):
        pass
    class JumpOut(Exception):
        pass
    calls = []
    def run(action):
        calls.append(action)
        if outcome == "error":
            raise ValueError("native failed")
        if outcome == "cancel":
            raise Cancel()
        return True
    ns.update(vnf_player=types.SimpleNamespace(enabled=True), _vnf_pending_click=None,
              _vnf_shim_resolved_flag=[False], _VNF_CONTROL_EXCEPTIONS=(Cancel,), _vnf_EndInteraction=End)
    ns['renpy'].run = run
    ns['renpy'].game.JumpOutException = JumpOut
    def end(value):
        raise End()
    ns['renpy'].end_interaction = end
    executor = load_shim_functions('_vnf_execute_native_action_once', namespace=ns)
    ns['_vnf_execute_native_action_once'] = executor['_vnf_execute_native_action_once']
    action = queue(ns)
    if outcome != "return":
        with pytest.raises((ValueError, Cancel)):
            ns['_vnf_execute_native_action_once']()
        assert len(events) == 1 and events[0]['success'] is False
    else:
        with pytest.raises(End):
            ns['_vnf_execute_native_action_once']()
        assert events == []
        render(ns, focus)
        assert events[0]['success'] is True
    ns['_vnf_execute_native_action_once']()
    assert calls == [action]
