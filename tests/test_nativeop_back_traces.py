"""Protocol-5 baseline for the Back experiment, through the shipped executor.

The lifecycle failure traces deliberately describe today's wire contract.
A failure once Hide/Return has started reports an unconfirmed outcome,
never "not applied".
"""
import types

import pytest

from test_shim_back_readiness import env, queue
from test_shim_static import load_shim_functions


def pipeline():
    ns, events, cache, clock, focus, screens, accepted = env()
    calls = []
    ns.update(vnf_player=types.SimpleNamespace(enabled=True),
              _vnf_shim_resolved_flag=[False], _vnf_restore=None,
              _vnf_restored_story_origin=None)
    ns['_vnf_client'].push_event_sync = events.append
    ns['_vnf_client'].has_pending_critical_events = lambda: False
    ns['renpy'].game.JumpOutException = type('JumpOutException', (Exception,), {})
    ns['renpy'].run = lambda action: (calls.append(action), action())[1]
    functions = load_shim_functions(
        '_vnf_execute_native_action_once', '_vnf_restore_event',
        '_vnf_record_restore_screen', '_vnf_execute_pending_command', namespace=ns)
    ns.update(functions)
    # load_shim_functions copies the namespace; put all callbacks on one dict.
    for name in tuple(ns):
        fn = ns[name]
        if isinstance(fn, types.FunctionType) and fn.__name__.startswith('_vnf_'):
            ns[name] = types.FunctionType(fn.__code__, ns, fn.__name__, fn.__defaults__, fn.__closure__)
    return ns, events, cache, clock, focus, screens, accepted, calls


def admit(ns, action=lambda: None):
    ns['_vnf_queue_back_action'](action, dict(nonce='back-1', instance_id='game', reset_generation=2))


def frame(ns, focus):
    focus.focus_list = []
    assert ns['_vnf_begin_back_capture']()
    ns['_vnf_record_restore_screen'](
        dict(type='screen_content', texts=['delta'], buttons=[], screens=['say'], main_menu=False),
        ['The entire successor frame.'])
    ns['_vnf_restore_event'](dict(type='game_state', interactions=[]))
    ns['_vnf_finish_back_capture']()


def success():
    return dict(type='command_result', command='back', nonce='back-1', success=True,
                causal_boundary=True, instance_id='game', reset_generation=2,
                presentation_ready=True,
                screen_content=dict(type='screen_content', texts=['The entire successor frame.'],
                                    buttons=[], screens=['say'], main_menu=False),
                game_state=dict(type='game_state', interactions=[]),
                pending_request=None, context={'context': 'in_game'})


def failure(error, applied=False, reason='back_not_completed'):
    return dict(type='command_result', command='back', nonce='back-1', success=False,
                causal_boundary=True, instance_id='game', reset_generation=2,
                execution_applied=applied, error=error, reason=reason)


def failure_while_executing(error, reason='native_action_interrupted'):
    # Once Hide/Return started, a failure cannot claim
    # the back was not applied; its outcome is unconfirmed.
    return dict(type='command_result', command='back', nonce='back-1', success=False,
                causal_boundary=True, instance_id='game', reset_generation=2,
                outcome_unconfirmed=True, retry_safe=False, error=error, reason=reason)


def test_second_back_refusal_preserves_first_operation():
    ns, events, _, _, focus, _, _, calls = pipeline()
    admit(ns)
    ns['_vnf_queue_back_action'](lambda: None, dict(nonce='back-2'))
    refused = dict(type='command_result', command='back', success=False,
                   reason='action_in_flight', execution_applied=False,
                   error='Another back command is still pending.')
    assert events == [refused]  # Protocol 5 does not put back-2 on this receipt.
    ns['_vnf_execute_native_action_once']()
    frame(ns, focus)
    assert events == [refused, success()] and len(calls) == 1


def test_executed_back_deadline_keeps_execution_evidence():
    ns, events, _, clock, _, _, _, calls = pipeline()
    admit(ns)
    ns['_vnf_execute_native_action_once']()
    clock[0] = 31
    ns['_vnf_back_watchdog']()
    ns['_vnf_back_watchdog']()
    assert events == [failure('Back did not reach a coherent successor frame before its deadline.', True)]
    assert len(calls) == 1


def test_interaction_change_discards_partial_back_frame():
    ns, events, _, _, focus, _, _, _ = pipeline()
    admit(ns)
    ns['_vnf_execute_native_action_once']()
    focus.focus_list = []
    assert ns['_vnf_begin_back_capture']()
    ns['_vnf_record_restore_screen'](dict(type='screen_content'), ['Obsolete partial frame'])
    mark = load_shim_functions('_vnf_mark_focus_snapshot_stale', namespace=ns)
    mark['_vnf_mark_focus_snapshot_stale']()
    ns['_vnf_restore_event'](dict(type='game_state', interactions=[]))
    ns['_vnf_finish_back_capture']()
    assert events == []
    frame(ns, focus)
    assert events == [success()]


def test_normal_back_trace_and_lost_response_retry_execute_once():
    ns, events, cache, _, focus, _, _, calls = pipeline()
    admit(ns)
    ns['_vnf_execute_native_action_once']()
    assert events == []
    frame(ns, focus)
    assert events == [success()]
    # The first response was lost at the transport. Retry the actual dispatcher.
    ns['_vnf_command_result_cache'] = cache
    ns['_vnf_pending_command_box'] = [dict(name='back', nonce='back-1', args={})]
    ns['_vnf_execute_pending_command']()
    ns['_vnf_execute_native_action_once']()
    assert events == [success(), success()]
    assert len(calls) == 1


@pytest.mark.parametrize('partial_effect', [False, True])
def test_failure_trace_does_not_invent_a_successor(partial_effect):
    ns, events, _, _, _, _, _, calls = pipeline()
    mutated = []
    def action():
        if partial_effect:
            mutated.append('effect not observable by protocol 5')
        raise ValueError('native failed')
    admit(ns, action)
    with pytest.raises(ValueError, match='native failed'):
        ns['_vnf_execute_native_action_once']()
    assert events == [failure_while_executing('native failed', 'native_exception')]
    assert len(calls) == 1 and bool(mutated) == partial_effect


@pytest.mark.parametrize('executed', [False, True])
@pytest.mark.parametrize('boundary', ['game_started', 'game_resumed', 'left_to_title'])
def test_lifecycle_supersession_keeps_original_nonce_and_effect(executed, boundary):
    ns, events, _, _, _, _, _, calls = pipeline()
    admit(ns)
    if executed:
        ns['_vnf_execute_native_action_once']()
    ns['_vnf_restore_event'](dict(type=boundary))
    ns['_vnf_execute_native_action_once']()
    assert events == [failure('Back was superseded by a game lifecycle change.', executed,
                              'timeline_superseded')]
    assert len(calls) == int(executed)


def test_replacement_before_dispatch_and_native_interrupt_traces():
    ns, events, _, _, _, _, _, calls = pipeline()
    admit(ns)
    ns['_vnf_native_action_queue'] = None
    ns['_vnf_back_watchdog']()
    assert events == [failure('Queued back action was replaced before execution.',
                              reason='replaced_before_execution')]
    assert calls == []
    events.clear()
    class Interrupt(Exception):
        pass
    ns['_VNF_CONTROL_EXCEPTIONS'] = (Interrupt,)
    def interrupt():
        raise Interrupt()
    admit(ns, interrupt)
    with pytest.raises(Interrupt):
        ns['_vnf_execute_native_action_once']()
    assert events == [failure_while_executing('Back was cancelled by native control flow.')]


def test_capture_refuses_visible_target_then_publishes_once_after_unblock():
    ns, events, _, _, focus, screens, _, calls = pipeline()
    action = lambda: None
    ns['_vnf_queue_back_action'](action, dict(nonce='back-1', instance_id='game', reset_generation=2), target='panel')
    ns['_vnf_execute_native_action_once']()
    focus.focus_list = []
    screens['panel'] = object()
    assert not ns['_vnf_begin_back_capture']()
    assert events == []
    screens.clear()
    frame(ns, focus)
    ns['_vnf_finish_back_capture']()
    assert events == [success()] and len(calls) == 1


def test_lost_enqueue_retains_exact_receipt_across_lifecycle_change():
    ns, events, _, _, focus, _, accepted, calls = pipeline()
    admit(ns)
    ns['_vnf_execute_native_action_once']()
    accepted[0] = False
    frame(ns, focus)
    ns['_vnf_restore_event'](dict(type='game_started'))
    assert events == []
    accepted[0] = True
    ns['_vnf_back_watchdog']()
    assert events == [success()] and len(calls) == 1


@pytest.mark.parametrize('name', ['KeyboardInterrupt', 'ParseErrorException'])
def test_an_interrupt_listed_among_control_exceptions_is_not_success(name):
    # Ren'Py 8 lists these in CONTROL_EXCEPTIONS; they
    # are failures of the action, not a transfer it made.
    ns, events, _, _, _, _, _, calls = pipeline()
    interrupt = type(name, (Exception,), {})
    ns['_VNF_CONTROL_EXCEPTIONS'] = (interrupt,)
    def action():
        raise interrupt()
    admit(ns, action)
    with pytest.raises(interrupt):
        ns['_vnf_execute_native_action_once']()
    assert events == [failure_while_executing('The action was interrupted ({}).'.format(name))]
