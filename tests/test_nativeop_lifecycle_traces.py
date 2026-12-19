"""Step-3 baseline: lifecycle notification is not a uniform owner cancellation.

Execute production lifecycle hooks and publishers. These protocol-5 outcomes
are observations, including its limitations, not new cancellation guarantees.
"""
from types import FunctionType, SimpleNamespace as NS

import pytest

from test_nativeop_back_traces import admit, failure, pipeline
from test_nativeop_load_traces import load_pipeline, APPLIED, RESUME
from test_nativeop_click_traces import pipeline as click_pipeline, queue_click, result
from test_shim_static import load_shim_functions


def bind(ns, *names):
    ns.update(load_shim_functions(*names, namespace=ns))
    for name, fn in tuple(ns.items()):
        if isinstance(fn, FunctionType) and fn.__name__.startswith('_vnf_'):
            ns[name] = FunctionType(fn.__code__, ns, fn.__name__, fn.__defaults__, fn.__closure__)


@pytest.mark.parametrize('boundary', ['game_started', 'game_resumed', 'left_to_title'])
@pytest.mark.parametrize('replacement', [False, True])
@pytest.mark.parametrize('accepted', [False, True])
def test_back_supersession_checks_shared_queue_identity(boundary, replacement, accepted):
    ns, events, cache, _, _, _, outbox, calls = pipeline()
    admit(ns)
    runtime = ns['_vnf_runtime']
    other = lambda: None
    if replacement:
        runtime._vnf_native_action_queue = other
    outbox[0] = accepted
    event = dict(type=boundary)
    assert ns['_vnf_restore_event'](event) == event
    expected = failure('Back was superseded by a game lifecycle change.', reason='timeline_superseded')
    assert runtime._vnf_native_action_queue is (other if replacement else None)
    assert events == ([expected] if accepted else [])
    assert cache == ({'back-1': expected} if accepted else {})
    if not accepted:
        assert runtime._vnf_back_pending['final_event'] == expected
        outbox[0] = True
        ns['_vnf_back_watchdog']()
        assert events == [expected]
    assert runtime._vnf_back_pending is None and calls == []


@pytest.mark.parametrize('boundary', ['game_started', 'game_resumed', 'left_to_title'])
def test_raw_lifecycle_event_does_not_retire_load(boundary):
    ns, events, _, _, _, _, begin = load_pipeline()
    begin()
    owner = ns['_vnf_runtime']._vnf_restore
    event = dict(type=boundary)
    assert ns['_vnf_restore_event'](event) == event
    assert ns['_vnf_runtime']._vnf_restore is owner
    assert events == [APPLIED, RESUME]


def test_after_load_preserves_matching_command_owner_then_replaces_begun_owner():
    ns, events, _, _, _, calls, _ = load_pipeline()
    with pytest.raises(Exception) as transferred:
        ns['_vnf_cmd_load']('load', {'slot': 'checkpoint', 'nonce': 'load-cause'})
    assert ns['_vnf_is_load_success_exception'](transferred.value)
    owner = ns['_vnf_runtime']._vnf_restore
    assert not owner['begun'] and not events
    assert calls == [('load', '1-checkpoint')]
    ns['_vnf_after_load_callback']()
    assert ns['_vnf_runtime']._vnf_restore is owner and owner['begun']
    applied = dict(APPLIED, nonce='load-cause')
    assert events == [applied, dict(RESUME, command_nonce='load-cause')]
    ns['renpy'].game.log = object()  # A subsequent native UI load owns a new log.
    ns['_vnf_after_load_callback']()
    successor = ns['_vnf_runtime']._vnf_restore
    assert successor is not owner and successor['command_nonce'] is None
    assert events == [applied, dict(RESUME, command_nonce='load-cause'),
                      {k: v for k, v in RESUME.items() if k != 'command_nonce'}]


def test_load_retires_queued_back_and_request_before_publishing_resume():
    ns, events, _, _, _, _, _ = load_pipeline()
    admit(ns)
    ns['_vnf_request'] = NS(request_id='choice', action_nonce='choice-act', reset=lambda: None)
    ns['_vnf_unblock_mouse'] = lambda: None
    ns['_vnf_old_max_default'] = None
    ns['_vnf_preresolve'] = NS(reset=lambda: None)
    ns['_vnf_client'].cancel_request_retry = lambda rid: events.append(('cancel-retry', rid))
    bind(ns, '_vnf_clear_active_request', '_vnf_report_pending_choice')
    def push(event):
        events.append(ns['_vnf_restore_event'](event))
    ns['_vnf_client'].push_event_sync = push
    ns['_vnf_after_load_callback']()
    assert events == [
        failure('Queued back was cancelled by load.', reason='timeline_superseded'),
        dict(type='command_result', command='act', nonce='choice-act', success=False,
             execution_pending=False, error='The choice request ended before the choice was selected.',
             reason='choice_not_selected'),
        ('cancel-retry', 'choice'),
        {k: v for k, v in RESUME.items() if k != 'command_nonce'},
    ]
    assert ns['_vnf_runtime']._vnf_restore['begun']
    assert ns['_vnf_request'].action_nonce is None


@pytest.mark.parametrize('boundary', ['start', 'rollback'])
def test_native_boundary_clears_restore_before_back_failure_but_not_active_request(boundary):
    ns, events, _, _, _, _, begin = load_pipeline()
    begin()
    events[:] = []
    admit(ns)
    ns['_vnf_request'].request_id = 'still-current'
    bind(ns, '_vnf_finish_rollback_resume', '_vnf_rollback_landing', '_vnf_readable_line',
         '_vnf_story_entry_key')
    observed = []
    def push(event):
        observed.append((ns['_vnf_runtime']._vnf_restore, ns['_vnf_request'].request_id))
        events.append(ns['_vnf_restore_event'](event))
    ns['_vnf_client'].push_event_sync = push
    if boundary == 'start':
        ns['_vnf_start_callback']()
        expected = dict(type='game_started', game_name='Probe', version='1')
    else:
        ns['_vnf_finish_rollback_resume']()
        expected = dict(type='game_resumed', reason='rollback', timestamp=0.0)
    assert observed == [(None, 'still-current')]
    reason = ('Queued back was cancelled by rollback.' if boundary == 'rollback'
              else 'Back was superseded by a game lifecycle change.')
    assert events == [failure(reason, reason='timeline_superseded'), expected]
    assert ns['_vnf_runtime']._vnf_restore is None
    assert ns['_vnf_runtime']._vnf_back_pending is None


@pytest.mark.parametrize('late_failure', [False, True])
def test_start_inside_two_running_frames_keeps_both_owners_until_unwind(late_failure):
    ns, events, calls, _, context, _, _ = click_pipeline()
    def inner():
        ns['_vnf_start_callback']()
        assert [entry['nonce'] for entry in ns['_vnf_runtime']._vnf_native_menu_entries] == ['outer', 'inner']
        if late_failure:
            raise ValueError('inner failed after start')
    def outer():
        context[0] = object()
        queue_click(ns, inner, nonce='inner')
        if late_failure:
            with pytest.raises(ValueError, match='inner failed after start'):
                ns['_vnf_execute_native_action_once']()
        else:
            ns['_vnf_execute_native_action_once']()
        assert [entry['nonce'] for entry in ns['_vnf_runtime']._vnf_native_menu_entries] == ['outer']
    queue_click(ns, outer, nonce='outer')
    ns['_vnf_execute_native_action_once']()
    assert events == [dict(type='game_started', game_name='fixture', version='1'),
                      result('inner', not late_failure, 'inner failed after start' if late_failure else None,
                             executions=2, reason='native_exception' if late_failure else None),
                      result('outer')]
    assert calls == [outer, inner] and ns['_vnf_runtime']._vnf_native_menu_entries == []


@pytest.mark.parametrize('boundary', ['load', 'rollback'])
def test_restored_line_restarts_auto_advance_pacing(boundary):
    ns, events, _, _, _, _, _ = load_pipeline()
    ns['_vnf_runtime']._vnf_auto_advance_last_what = 'The repeated line.'
    if boundary == 'load':
        ns['_vnf_after_load_callback']()
    else:
        bind(ns, '_vnf_finish_rollback_resume', '_vnf_rollback_landing', '_vnf_readable_line',
         '_vnf_story_entry_key')
        ns['_vnf_finish_rollback_resume']()
    assert ns['_vnf_runtime']._vnf_auto_advance_last_what is None
