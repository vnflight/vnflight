"""Lifecycle exclusion survives cancellation and a bypassed observation lane."""
from vnflight import act_settle_handlers as _act_settle_handlers
import threading

import pytest

from test_handlers import MockClient
from vnflight.handlers import HandlerContext
from vnflight import presentation_lane as lane


def dispatch(ctx, name, body):
    if name == 'bridge_connect':
        return lane.run_presentation_transition(ctx, body,
            transition_name=name, preemptible=True)
    return lane.run_public_tool(ctx, name, {}, lambda *_: body())


@pytest.mark.parametrize('recovery', ['launch', 'stop', 'bridge_connect'])
def test_recovery_keeps_its_fresh_decision_when_abandoned_wait_finishes(recovery):
    ctx = HandlerContext(MockClient())
    ctx._presentation_preempt_wait_seconds = .01
    waiting, release = threading.Event(), threading.Event()
    results, stale_writes = [], []
    ctx.client.presented_decision = {'request_id': 'abandoned'}
    ctx.overlay.timeline_source_sequences = {'old': 20}

    @lane.presentation_wait
    def observe(ctx):
        waiting.set()
        assert release.wait(3)
        return {'ok': True}

    def old_call():
        observe(ctx)
        stale_writes.append(True)
        ctx.client.presented_decision = {'request_id': 'stale-after-wait'}

    fresh = {'request_id': 'fresh', 'controls': {1: {'id': 'new-control'}}}

    def recover():
        assert ctx.client.presented_decision is None
        assert ctx.overlay.timeline_source_sequences == {}
        ctx.client.presented_decision = fresh
        ctx.overlay.timeline_source_sequences = {'new': 1}
        return {'ok': True}

    thread = threading.Thread(target=lambda: results.append(dispatch(ctx, 'wait', old_call)))
    thread.start()
    try:
        assert waiting.wait(2)
        result = dispatch(ctx, recovery, recover)
        assert result['presentation_lane_preempted']
        assert ctx.client.presented_decision is fresh
        assert ctx.overlay.timeline_source_sequences == {'new': 1}
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not stale_writes
    assert results[0]['presentation_lane_superseded']
    assert ctx.client.presented_decision is fresh
    assert ctx.overlay.timeline_source_sequences == {'new': 1}


@pytest.mark.parametrize('first', ['launch', 'stop', 'bridge_connect'])
@pytest.mark.parametrize('second', ['launch', 'stop', 'bridge_connect'])
def test_lifecycle_owner_never_preempts_another_lifecycle(first, second):
    ctx = HandlerContext(MockClient())
    ctx._presentation_preempt_wait_seconds = .01
    entered, release = threading.Event(), threading.Event()
    results, calls = [], []

    def body():
        calls.append(first)
        entered.set()
        assert release.wait(3)
        ctx.client.slot_prefix = '/first'
        return {'ok': True}

    thread = threading.Thread(target=lambda: results.append(dispatch(ctx, first, body)))
    thread.start()
    try:
        assert entered.wait(2)
        for name in (second, 'launch', 'state'):
            refused = dispatch(ctx, name, lambda: calls.append(name))
            assert refused['reason'] == 'presentation_call_in_flight'
            assert refused['active_tool'] == first
        assert calls == [first]
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and results == [{'ok': True}]
    assert ctx.client.slot_prefix == '/first'
    assert dispatch(ctx, second, lambda: {'ok': True}) == {'ok': True}


@pytest.mark.parametrize('observation', ['wait', 'act'])
@pytest.mark.parametrize('recovery', ['launch', 'stop', 'bridge_connect'])
def test_recovery_from_wedged_wait_has_exclusive_lifecycle_ownership(observation, recovery):
    ctx = HandlerContext(MockClient())
    ctx._presentation_preempt_wait_seconds = .01
    waiting, recovering = threading.Event(), threading.Event()
    release_wait, release_recovery = threading.Event(), threading.Event()
    results = {}

    @lane.presentation_wait
    def wait_phase(ctx):
        waiting.set()
        assert release_wait.wait(3)
        return {'ok': True}

    def recover():
        recovering.set()
        assert release_recovery.wait(3)
        ctx.client.slot_prefix = '/new'
        return {'ok': True}

    waiter = threading.Thread(target=lambda: results.update(wait=dispatch(
        ctx, observation, lambda: wait_phase(ctx))))
    recovery_thread = threading.Thread(target=lambda: results.update(recovery=dispatch(ctx, recovery, recover)))
    waiter.start()
    try:
        assert waiting.wait(2)
        recovery_thread.start()
        assert recovering.wait(2)
        for name in ('launch', 'stop', 'bridge_connect', 'state'):
            refused = dispatch(ctx, name, lambda: pytest.fail('overlapping lifecycle'))
            assert refused['reason'] == 'presentation_call_in_flight'
        # Even after the abandoned wait releases the ordinary lock, the
        # lifecycle owner still excludes every competing binding mutation.
        release_wait.set()
        waiter.join(2)
        assert not waiter.is_alive()
        assert dispatch(ctx, 'stop', lambda: pytest.fail('overlap'))['reason'] == 'presentation_call_in_flight'
    finally:
        release_wait.set()
        release_recovery.set()
        waiter.join(3)
        if recovery_thread.ident is not None:
            recovery_thread.join(3)
    assert results['wait']['presentation_lane_superseded']
    assert results['recovery']['presentation_lane_preempted']
    assert ctx.client.slot_prefix == '/new'


@pytest.mark.parametrize('owner', [None, 'act', 'state', 'unknown'])
def test_unknown_or_non_observation_owner_is_not_abandoned(owner):
    ctx = HandlerContext(MockClient())
    ctx._presentation_preempt_wait_seconds = .01
    ctx._presentation_call_lock.acquire()
    ctx._presentation_call_name = owner
    try:
        result = dispatch(ctx, 'stop', lambda: pytest.fail('unsafe takeover'))
        assert result['reason'] == 'presentation_call_in_flight'
        assert ctx._presentation_lane_epoch == 0
        assert not ctx._presentation_lane_preempt.is_set()
    finally:
        ctx._presentation_call_lock.release()


def test_timeout_does_not_preempt_an_act_that_already_left_its_wait_phase():
    ctx = HandlerContext(MockClient())
    ctx._presentation_preempt_wait_seconds = .05
    waiting, mutating, release = threading.Event(), threading.Event(), threading.Event()
    @lane.presentation_wait
    def observe(ctx):
        waiting.set()
        assert ctx._presentation_lane_preempt.wait(2)
    def act():
        observe(ctx)
        mutating.set()
        assert release.wait(3)
        return {'ok': True}
    thread = threading.Thread(target=lambda: dispatch(ctx, 'act', act))
    thread.start()
    try:
        assert waiting.wait(2)
        result = dispatch(ctx, 'stop', lambda: pytest.fail('wait ended before takeover'))
        assert mutating.is_set()
        assert result['reason'] == 'presentation_call_in_flight'
        assert ctx._presentation_lane_epoch == 0
        assert not ctx._presentation_lane_preempt.is_set()
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()


@pytest.mark.parametrize('name', ['launch', 'stop', 'bridge_connect'])
def test_lifecycle_exception_releases_only_its_ownership(name):
    ctx = HandlerContext(MockClient())
    class Cancel(BaseException):
        pass
    def failed():
        raise Cancel()
    with pytest.raises(Cancel):
        dispatch(ctx, name, failed)
    assert not ctx._lifecycle_call_lock.locked()
    assert not ctx._presentation_call_lock.locked()
    assert ctx._lifecycle_call_name is None
    assert dispatch(ctx, name, lambda: {'ok': True}) == {'ok': True}


@pytest.mark.parametrize('recovery', ['launch', 'stop', 'bridge_connect'])
def test_two_recoveries_can_preempt_the_same_abandoned_wait(recovery):
    ctx = HandlerContext(MockClient())
    ctx._presentation_preempt_wait_seconds = .01
    waiting, release = threading.Event(), threading.Event()
    results = []
    @lane.presentation_wait
    def observe(ctx):
        waiting.set()
        assert release.wait(3)
        return {'ok': True}
    thread = threading.Thread(target=lambda: results.append(dispatch(ctx, 'wait', lambda: observe(ctx))))
    thread.start()
    try:
        assert waiting.wait(2)
        for epoch in (1, 2):
            result = dispatch(ctx, recovery, lambda: {'ok': True})
            assert result['ok'] and result['presentation_lane_preempted']
            assert ctx._presentation_lane_epoch == epoch
        assert ctx._presentation_lane_preempt.is_set()
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and results[0]['presentation_lane_superseded']


@pytest.mark.parametrize('phase', ['apply', 'render', 'admission'])
def test_recovery_preempts_real_act_observation_helpers(phase, monkeypatch):
    import time
    from vnflight import handlers
    ctx = HandlerContext(MockClient())
    ctx._presentation_preempt_wait_seconds = .01
    entered, release = threading.Event(), threading.Event()
    results = []
    def observe(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return {}
    monkeypatch.setattr(ctx.client, 'action_transaction', observe, raising=False)
    monkeypatch.setattr(_act_settle_handlers, 'handle_state', observe)
    def act():
        result = {'action_nonce': 'pending-owned-act', 'transaction_state': 'accepted'}
        if phase == 'apply': return handlers._probe_act_resolution(ctx, result, timeout=2)
        if phase == 'render': return handlers._wait_for_rendered_state_change(ctx, None, {}, timeout=2)
        handlers._await_act_admission(ctx, result, deadline=time.monotonic() + 2)
        return result
    thread = threading.Thread(target=lambda: results.append(dispatch(ctx, 'act', act)))
    thread.start()
    try:
        assert entered.wait(2)
        result = dispatch(ctx, 'stop', lambda: {'ok': True})
        assert result['ok'] and result['presentation_lane_preempted']
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and results[0]['presentation_lane_superseded']


@pytest.mark.parametrize('phase', ['submit', 'render', 'admission', 'nested_wait'])
@pytest.mark.parametrize('read_error', [False, True])
def test_forced_takeover_unwinds_before_old_handler_can_mutate_replacement(phase, read_error, monkeypatch):
    import time
    from vnflight import handlers
    ctx = HandlerContext(MockClient())
    ctx._presentation_preempt_wait_seconds = .01
    ctx.client.slot_prefix = '/original'
    entered, release, finished = (threading.Event() for _ in range(3))
    results, mutations = {}, []
    failure = dict(ok=False, success=False, action_nonce='old-act', transaction_state='failed',
                   error='No active choice request for choice resolution')
    ctx.client._act_transaction_result = dict(failure)
    def observe(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        if read_error: raise OSError('old connection failed after takeover')
        return dict(failure) if phase in ('submit', 'admission') else {'ok': True}
    monkeypatch.setattr(ctx.client, 'action_transaction', observe, raising=False)
    monkeypatch.setattr(_act_settle_handlers, 'handle_state', observe)
    def command(name, *args, **kwargs):
        mutations.append((name, ctx.client.slot_prefix, ctx._lifecycle_call_lock.locked()))
        return False, 'must not send'
    monkeypatch.setattr(ctx.client, '_send_command', command)
    @lane.presentation_wait
    def inner(ctx):
        return observe()
    @lane.presentation_wait
    def outer(ctx):
        return inner(ctx)
    def act():
        deadline = time.monotonic() + 10
        result = {'action_nonce': 'old-act', 'transaction_state': 'accepted'}
        try:
            if phase == 'submit':
                call = handlers._ActCall(params={'target': 'Choice', 'wait': True,
                    '_result_deadline': deadline}, target='Choice', target_str='Choice',
                    act_deadline=deadline, pre_pending_id='old-menu',
                    pre_state_result={'_data': {'pending': {'type': 'choice', 'id': 'old-menu',
                        'choices': [{'index': 1, 'label': 'Choice'}]},
                        '_pending_raw': {'id': 'old-menu', 'choices': ['Choice']}}})
                handlers._submit_act(ctx, call)  # includes the real resync-retry branch
            elif phase == 'render':
                handlers._wait_for_rendered_state_change(ctx, None, {}, timeout=2)
            elif phase == 'admission':
                handlers._await_act_admission(ctx, result, deadline=deadline)
            else:
                outer(ctx)
        except Exception:
            # Ordinary transport-error recovery must not catch the ownership
            # unwind and resume a mutation against the new client binding.
            command('retry_after_error')
        command('next_mutation')
        return result
    def run_act():
        try: results['act'] = dispatch(ctx, 'act', act)
        finally: finished.set()
    def launch():
        ctx.client.slot_prefix = '/replacement'
        release.set()
        assert finished.wait(3)
        assert ctx._lifecycle_call_lock.locked()
        return {'ok': True}
    thread = threading.Thread(target=run_act)
    thread.start()
    try:
        assert entered.wait(2)
        results['launch'] = dispatch(ctx, 'launch', launch)
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and mutations == []
    assert results['act']['presentation_lane_superseded'] and results['act']['_interrupted']
    from vnflight.action_outcome import action_verdict, finalize_action_result
    verdict = finalize_action_result(results['act'])
    # A failed apply receipt is evidence; an empty/error observation is not.
    expected = 'failed' if phase == 'submit' else 'unconfirmed'
    assert verdict['action_outcome'] == expected
    assert action_verdict(verdict).recovery == 'state'
    assert verdict['retry_safe'] is False
    assert results['launch']['presentation_lane_preempted']
    assert ctx._presentation_wait_owner is None


@pytest.mark.parametrize('receipt,expected', [
    ({'action_nonce': 'old', 'transaction_state': 'failed', 'success': False}, 'failed'),
    ({'action_nonce': 'old', 'transaction_state': 'rejected', 'success': False}, 'refused'),
    ({'action_nonce': 'old', 'transaction_state': 'applied', 'success': True}, 'applied'),
    ({'transaction': {'action_nonce': 'old', 'transaction_state': 'settled'},
      'success': True}, 'applied'),
    ({'action_nonce': 'old', 'transaction_state': 'failed', 'outcome_unconfirmed': True}, 'unconfirmed'),
    ({'transaction_state': 'failed', 'success': False}, 'unconfirmed'),
    ({'action_nonce': 'old', 'transaction_state': 'accepted', 'success': True}, 'unconfirmed'),
    ({'action_nonce': 'old'}, 'unconfirmed'),
    ({'ok': True}, 'unconfirmed'),
    ({'error': 'Observation failed'}, 'unconfirmed'),
])
def test_takeover_preserves_only_terminal_per_nonce_evidence(receipt, expected):
    from vnflight.action_outcome import finalize_action_result
    ctx = HandlerContext(MockClient())
    def interrupted():
        raise lane._PresentationSuperseded(receipt)
    result = dispatch(ctx, 'act', interrupted)
    assert finalize_action_result(result)['action_outcome'] == expected
    assert result['_interrupted'] and result['interrupted']
    assert result['retry_safe'] is False
    assert 'do not automatically repeat' in result['warning']
    if expected == 'unconfirmed':
        assert result['outcome_confirmed'] is False
    else:
        assert 'outcome_confirmed' not in result


def test_ordinary_call_paused_after_precheck_cannot_enter_forced_recovery():
    ctx = HandlerContext(MockClient())
    ctx._presentation_preempt_wait_seconds = .01
    waiting, recovering, checked = (threading.Event() for _ in range(3))
    release_wait, release_recovery, release_act = (threading.Event() for _ in range(3))
    original = ctx._presentation_call_lock
    results, calls = {}, []

    class ScheduledLock:
        def acquire(self, *args, **kwargs):
            if threading.current_thread().name == 'act-after-precheck':
                checked.set()
                assert release_act.wait(3)
            return original.acquire(*args, **kwargs)
        def release(self):
            original.release()
        def locked(self):
            return original.locked()

    ctx._presentation_call_lock = ScheduledLock()
    @lane.presentation_wait
    def observe(ctx):
        waiting.set()
        assert release_wait.wait(3)
        return {'ok': True}
    def recover():
        recovering.set()
        assert release_recovery.wait(3)
        return {'ok': True}
    waiter = threading.Thread(target=lambda: dispatch(ctx, 'wait', lambda: observe(ctx)))
    actor = threading.Thread(name='act-after-precheck', target=lambda: results.update(
        act=dispatch(ctx, 'act', lambda: calls.append('act'))))
    recovery = threading.Thread(target=lambda: dispatch(ctx, 'launch', recover))
    waiter.start()
    try:
        assert waiting.wait(2)
        actor.start()
        assert checked.wait(2)
        recovery.start()
        assert recovering.wait(2)
        release_wait.set()
        waiter.join(2)
        assert not waiter.is_alive()
        release_act.set()
        actor.join(2)
        assert not actor.is_alive() and calls == []
        assert results['act']['reason'] == 'presentation_call_in_flight'
        assert results['act']['active_tool'] == 'launch'
    finally:
        for event in (release_wait, release_act, release_recovery):
            event.set()
        for thread in (waiter, actor, recovery):
            if thread.ident is not None:
                thread.join(3)
    assert not ctx._lifecycle_call_lock.locked() and not original.locked()


@pytest.mark.parametrize('name', ['stop', 'state'])
def test_attach_failure_never_blocks_stop(name):
    """stop names its own target; another tool still reports why it cannot attach."""
    ctx = HandlerContext(MockClient())
    def attach():
        raise RuntimeError('selection cannot be played')
    ctx.hooks.ensure_attached = attach
    if name == 'stop':
        assert dispatch(ctx, name, lambda: {'ok': True}) == {'ok': True}
    else:
        with pytest.raises(RuntimeError, match='cannot be played'):
            dispatch(ctx, name, lambda: {'ok': True})
    assert not ctx._presentation_call_lock.locked()
