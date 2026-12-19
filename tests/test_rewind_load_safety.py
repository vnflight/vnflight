"""Timeline transitions preserve permissions, ownership and explicit continuation."""
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_shim_static import load_shim_functions
from test_nativeop_click_traces import pipeline, queue_click
from test_transport_recovery import shim_client


def rewind_pipeline():
    ns, events, calls, cache, contexts, *_ = pipeline()
    ctx = NS(rollback=True)
    contexts[0] = ctx
    ns['renpy'].game.contexts[:] = [ctx]
    ns['renpy'].exports.current_interact_type = lambda: 'say'
    ns['_vnf_runtime'].say_owner = dict(context=ctx, interactive=True,
                                      shown=True, shown_serial=1)
    ns['renpy'].config.rollback_enabled = True
    ns['renpy'].store._rollback = True
    ns['renpy'].exports.can_rollback = lambda: True
    def rollback(force):
        assert force is False
        def execute():
            raise type('RollbackException', (BaseException,), {})()
        return execute
    ns['Rollback'] = rollback
    # A successful native roll-forward returns checkpoint data, including False.
    # None is the declined/no-history outcome and has separate receipt tests.
    ns['RollForward'] = lambda: lambda: False
    return ns, events, calls, cache, ctx


@pytest.mark.parametrize('limit', [0, 1, None])
def test_zero_rollback_limit_is_reported_as_disabled_not_a_future_checkpoint(limit):
    ns, events, calls, cache, ctx = rewind_pipeline()
    if limit is not None:
        ns['renpy'].config.hard_rollback_limit = limit
    ns['renpy'].exports.can_rollback = lambda: False
    ns['_vnf_cmd_rewind']('rewind', {'nonce': 'no-checkpoint'})
    assert not calls
    receipt = events[-1]
    assert receipt['success'] is False
    if limit == 0:
        assert receipt['reason'] == 'rollback_disabled_by_game'
        # The standard text: no engine setting names in agent text.
        assert receipt['error'] == DISABLED
        assert 'hard_rollback_limit' not in receipt['error']
    else:
        assert receipt['reason'] == 'no_checkpoint_yet'


DISABLED = 'Rewind is disabled by the game. Use load() on a save to go back, or continue.'
NOTHING = 'Rewind is disabled: there is nothing to rewind to.'
FURTHER = NOTHING + " Use load() on a save to go back, or continue."


def test_a_game_that_turns_rollback_off_gets_the_standard_text():
    # Roadwarden: config.rollback_enabled is False, at the title and in play.
    for main_menu in (True, False):
        ns, events, calls, cache, ctx = rewind_pipeline()
        ns['renpy'].config.rollback_enabled = False
        ns['renpy'].store.main_menu = main_menu
        ns['_vnf_cmd_rewind']('rewind', {'nonce': 'off'})
        receipt = events[-1]
        assert not calls and receipt['reason'] == 'rollback_disabled_by_game'
        assert receipt['error'] == DISABLED and 'config' not in receipt['error']
        assert 'Use the CLI `load` command' in receipt['error_cli']


def test_at_the_title_there_is_nothing_to_rewind_to():
    # The title runs no story: its context has no rollback, and retrying never helps.
    ns, events, calls, cache, ctx = rewind_pipeline()
    ns['renpy'].store.main_menu = True
    ctx.rollback = False
    ns['renpy'].exports.can_rollback = lambda: False
    ns['_vnf_cmd_rewind']('rewind', {'nonce': 'title'})
    receipt = events[-1]
    assert not calls and receipt['reason'] == 'main_menu_active'
    assert receipt['error'] == ('Rewind is disabled at the main menu: there is nothing to rewind to. '
                                'Start the game, or use load() on a save.')
    assert 'try' not in receipt['error'] and 'called screen' not in receipt['error']
    assert 'use the CLI `load` command' in receipt['error_cli']


@pytest.mark.parametrize('marks, text', [
    # Rows of earlier steps: the reach is spent mid-story.
    ([('earlier', 'row'), ('current', 'row')], FURTHER),
    # A decision made before this step counts as story too.
    ([('earlier', None)], FURTHER),
    # Only the step showing now published anything: the story's start.
    ([('current', 'row'), ('current', None)], NOTHING),
    # Rows of a branch a load left (entries this log does not hold).
    ([('abandoned', 'row'), ('current', 'row')], NOTHING),
    (None, NOTHING),
])
def test_without_a_completed_checkpoint_the_published_rows_tell_start_from_spent_reach(marks, text):
    ns, events, calls, cache, ctx = rewind_pipeline()
    ns['renpy'].exports.can_rollback = lambda: False
    current = NS(identifier='current', checkpoint=False, hard_checkpoint=False)
    earlier = NS(identifier='earlier', checkpoint=False, hard_checkpoint=False)
    ns['renpy'].game.log = NS(log=[earlier, current], rollback_limit=0, current=current)
    ns['_vnf_runtime'].story_marks = marks
    ns['_vnf_cmd_rewind']('rewind', {'nonce': 'no-reach'})
    receipt = events[-1]
    assert not calls and receipt['reason'] == 'no_checkpoint_yet' and receipt['error'] == text
    assert 'yet' not in receipt['error'] and 'from this point' not in receipt['error']


@pytest.mark.parametrize('history, reach, reason, text', [
    # The game zeroed the reach (block_rollback); its completed checkpoints
    # stay logged and hold story the shim published.
    ([dict(checkpoint=True, hard_checkpoint=True, identifier='shown'), dict(checkpoint=True), 'current'], 0,
     'rollback_disabled_by_game', DISABLED),
    # A new game: the log keeps completed checkpoints from before the
    # engine's start-of-story block, with no story under them.
    ([dict(checkpoint=True, hard_checkpoint=True, identifier='setup'), dict(checkpoint=True), 'current'], 0,
     'no_checkpoint_yet', NOTHING),
    # Line 1 of a fresh story (or a rewind back to it): the line is logged
    # before its checkpoint completes, behind setup entries without one.
    ([dict(), 'current'], 0, 'no_checkpoint_yet', NOTHING),
    (['current'], 0, 'no_checkpoint_yet', NOTHING),
    # Nothing was ever logged.
    ([], 0, 'no_checkpoint_yet', NOTHING),
    # A log the shim cannot read says nothing about why.
    (None, None, 'no_checkpoint_yet', 'No rollback is available here.'),
])
def test_a_rewind_without_reach_says_what_the_log_shows_without_implying_time(history, reach, reason, text):
    ns, events, calls, cache, ctx = rewind_pipeline()
    ns['renpy'].exports.can_rollback = lambda: False
    if history is None:
        ns['renpy'].game.log = NS()
    else:
        current = NS(checkpoint=False, hard_checkpoint=False, identifier='current')
        entries = [current if row == 'current' else NS(**dict(dict(checkpoint=False, hard_checkpoint=False), **row))
                   for row in history]
        ns['renpy'].game.log = NS(log=entries, rollback_limit=reach,
                                  current=current if 'current' in history else None)
        # The line showing now was published; an entry named 'shown' showed story too.
        shown = [('shown', dict(who=None, what='Earlier.'))] if any(
            isinstance(row, dict) and row.get('identifier') == 'shown' for row in history) else []
        ns['_vnf_runtime'].story_marks = shown + ([('current', dict(who=None, what='Now.'))]
                                                  if 'current' in history else [])
    ns['_vnf_cmd_rewind']('rewind', {'nonce': 'no-reach'})
    receipt = events[-1]
    assert not calls and receipt['success'] is False
    assert receipt['reason'] == reason and text in receipt['error']
    assert 'yet' not in receipt['error'] and 'from this point' not in receipt['error']
    if reason == 'rollback_disabled_by_game':
        assert 'Use the CLI `load` command' in receipt['error_cli']


@settings(max_examples=45, deadline=None)
@given(st.lists(st.tuples(st.booleans(), st.booleans(), st.booleans(), st.booleans()),
                min_size=2, max_size=12))
def test_rewind_checks_all_flags_and_checkpoints_at_admission_and_execution(states):
    ns, events, calls, cache, ctx = rewind_pipeline()
    def state(values):
        config, store, context, checkpoint = values
        ns['renpy'].config.rollback_enabled = config
        ns['renpy'].store._rollback = store
        ctx.rollback = context
        ns['renpy'].exports.can_rollback = lambda: checkpoint
    for index, (before, after) in enumerate(zip(states, states[1:])):
        state(before)
        nonce = 'rewind-' + str(index)
        count = len(calls)
        ns['_vnf_cmd_rewind']('rewind', {'nonce': nonce})
        state(after)
        try:
            ns['_vnf_execute_native_action_once']()
        except BaseException as exc:
            assert type(exc).__name__ == 'RollbackException'
        assert len(calls) - count == int(all(before) and all(after))
        assert ns['_vnf_runtime']._vnf_native_action_queue is None
        assert ns['_vnf_runtime'].native_command_pending is None


@pytest.mark.parametrize('kind', ['click', 'rewind', 'advance', 'replay'])
@pytest.mark.parametrize('transition', ['load', 'rollback'])
@pytest.mark.parametrize('load_applied', [False, True])
def test_timeline_retires_only_unexecuted_work_with_its_original_identity(kind, transition, load_applied):
    ns, events, calls, cache, ctx = rewind_pipeline()
    nonce = 'old-' + kind
    if kind == 'click':
        queue_click(ns, lambda: None, nonce=nonce)
    else:
        assert ns['_vnf_cmd_' + kind](kind, {'nonce': nonce}) is None
    assert ns['_vnf_runtime']._vnf_native_action_queue is not None
    if load_applied:
        ns['_vnf_cancel_unexecuted_native_actions'](transition)
        ns['_vnf_cancel_unexecuted_native_actions'](transition)
    try:
        ns['_vnf_execute_native_action_once']()
    except BaseException as exc:
        assert type(exc).__name__ == 'RollbackException'
    assert len(calls) == int(not load_applied)
    results = [e for e in events if e.get('nonce') == nonce]
    assert len(results) == 1
    assert results[0]['success'] is (not load_applied)
    if kind == 'click' and load_applied:
        assert cache[nonce] == results[0]


@pytest.mark.parametrize('transition', ['load', 'rollback'])
def test_transition_inside_executing_action_does_not_report_false_cancellation(transition):
    ns, events, calls, cache, ctx = rewind_pipeline()
    def execute():
        ns['_vnf_cancel_unexecuted_native_actions'](transition)
        raise type('UnfreezeException', (BaseException,), {})()
    assert ns['_vnf_queue_native_command'](
        'advance', {'nonce': 'executing'}, execute, kind='advance') is None
    assert ns['_vnf_runtime']._vnf_native_action_queue is execute
    with pytest.raises(BaseException):
        ns['_vnf_execute_native_action_once']()
    results = [e for e in events if e.get('nonce') == 'executing']
    assert len(results) == 1 and results[0]['success'] is True


@pytest.mark.parametrize('name,success', [('UnfreezeException', True), ('RestartTopContext', True),
    ('RestartContext', True), ('QuitException', False), ('JumpException', False), ('KeyboardInterrupt', False)])
def test_only_actual_load_control_flow_is_success(name, success):
    ns = load_shim_functions('_vnf_is_load_success_exception')
    exc = type(name, (BaseException,), {})()
    assert ns['_vnf_is_load_success_exception'](exc) is success


@pytest.mark.parametrize('name', ['UnfreezeException', 'RestartTopContext', 'RestartContext'])
def test_load_handler_preserves_each_real_engine_success_unwind(name):
    from test_nativeop_load_traces import load_pipeline
    ns, events, *_ = load_pipeline()
    family = load_shim_functions('_vnf_is_load_success_exception')
    ns['_vnf_is_load_success_exception'] = family['_vnf_is_load_success_exception']
    exception = type(name, (Exception,), {})
    def native_load(slot):
        raise exception()
    ns['renpy'].exports.load = native_load
    with pytest.raises(exception):
        ns['_vnf_cmd_load']('load', dict(slot='checkpoint', nonce='load-legacy'))
    assert not [event for event in events if event.get('command') == 'load']
    assert ns['_vnf_runtime']._vnf_load_attempt['receipt']['execution_pending'] is True


@pytest.mark.parametrize('outcome', ['declined', 'corrupt', 'QuitException', 'JumpException'])
def test_failed_load_never_resets_or_confirms_and_control_exits_propagate(outcome):
    from test_nativeop_load_traces import load_pipeline
    ns, events, *_ = load_pipeline()
    family = load_shim_functions('_vnf_is_load_success_exception')
    ns['_vnf_is_load_success_exception'] = family['_vnf_is_load_success_exception']
    exception = type(outcome, (Exception,), {})
    is_control = outcome.endswith('Exception')
    ns['_VNF_CONTROL_EXCEPTIONS'] = (exception,) if is_control else ()
    resets = []
    ns['_vnf_client'].reset_bridge = lambda **kw: resets.append(True)
    def native_load(slot):
        if outcome != 'declined':
            raise exception('cannot load')
    ns['renpy'].exports.load = native_load
    if is_control:
        with pytest.raises(exception):
            ns['_vnf_cmd_load']('load', dict(slot='checkpoint', nonce='interrupted-load'))
    else:
        ns['_vnf_cmd_load']('load', dict(slot='checkpoint'))
    assert not resets
    assert not any(event.get('command') == 'load' and event.get('success') for event in events)
    failures = [event for event in events if event.get('command') == 'load' and event.get('success') is False]
    assert len(failures) == 1
    if is_control:
        assert failures[0]['nonce'] == 'interrupted-load'


def test_hold_is_owned_by_one_context_and_old_scope_cannot_release_new_rewind():
    context, nested = object(), object()
    current = [context]
    ns = load_shim_functions('_vnf_claim_rewind_hold', '_vnf_release_rewind_hold',
        namespace={'renpy': NS(game=NS(context=lambda: current[0]))})
    sync = []
    ns['_vnf_pref_sync_auto_advance'] = lambda **kw: sync.append(True)
    runtime = ns['_vnf_runtime']
    old = dict(context=context, claimed=False)
    runtime.rewind_hold = old
    current[0] = nested
    assert ns['_vnf_claim_rewind_hold']() is None
    current[0] = context
    assert ns['_vnf_claim_rewind_hold']() is old
    assert ns['_vnf_claim_rewind_hold']() is None
    new = dict(context=context, claimed=False)
    runtime.rewind_hold = new
    ns['_vnf_release_rewind_hold'](old)
    assert runtime.rewind_hold is new and not sync
    ns['_vnf_release_rewind_hold'](ns['_vnf_claim_rewind_hold']())
    assert runtime.rewind_hold is None and sync == [True]


@pytest.mark.parametrize('origin', ['say', 'choice_request', 'input_request'])
@pytest.mark.parametrize('successor', ['say', 'choice_request', 'input_request'])
@pytest.mark.parametrize('replacement', ['same', 'new_unclaimed', 'new_claimed'])
def test_abandoned_scope_hands_same_hold_to_successor_without_touching_new_rewind(origin, successor, replacement):
    import time
    context, events = object(), []
    ns = load_shim_functions('_vnf_wrap_display_say', namespace={
        'vnf_player': NS(enabled=True), '_vnf_time': time,
        'renpy': NS(game=NS(context=lambda: context), config=NS(skipping=None)),
        '_vnf_client': NS(push_event_sync=events.append, cancel_request_retry=lambda rid: None)})
    ns['_vnf_pref_sync_auto_advance'] = lambda **kw: None
    ns['_vnf_publish_request'] = lambda *args, **kwargs: 'request'
    runtime = ns['_vnf_runtime']
    old = runtime.rewind_hold = dict(context=context, claimed=False)
    newer = dict(context=context, claimed=replacement == 'new_claimed')

    class Jump(BaseException):
        pass

    def abandon(*args, **kwargs):
        if replacement != 'same':
            runtime.rewind_hold = newer
        raise Jump()

    with pytest.raises(Jump):
        if origin == 'say':
            ns['_vnf_wrap_display_say'](abandon)('who', 'held', interact=True)
        else:
            with ns['_VNFRequestScope'](origin) as scope:
                scope.publish()
                abandon()
    assert runtime.rewind_hold is (old if replacement == 'same' else newer)
    assert runtime.rewind_hold['claimed'] is (replacement == 'new_claimed')
    if successor == 'say':
        ns['_vnf_wrap_display_say'](lambda *a, **kw: None)('who', 'next', interact=True)
    else:
        with ns['_VNFRequestScope'](successor) as scope:
            scope.publish()
            scope.finish(dict(type='choice_resolved' if successor == 'choice_request' else 'input_resolved', success=True))
    assert (runtime.rewind_hold is None) is (replacement != 'new_claimed')
    if replacement == 'new_claimed':
        assert runtime.rewind_hold is newer and newer['claimed']


@settings(max_examples=35, deadline=None)
@given(st.lists(st.sampled_from(['say', 'choice_request', 'input_request']), min_size=1, max_size=8))
def test_repeated_control_exits_preserve_one_unclaimed_hold_until_real_dismissal(origins):
    import time
    context = object()
    ns = load_shim_functions('_vnf_wrap_display_say', namespace={
        'vnf_player': NS(enabled=True), '_vnf_time': time,
        'renpy': NS(game=NS(context=lambda: context), config=NS(skipping=None)),
        '_vnf_client': NS(push_event_sync=lambda e: None, cancel_request_retry=lambda rid: None)})
    ns['_vnf_pref_sync_auto_advance'] = lambda **kw: None
    ns['_vnf_publish_request'] = lambda *args, **kwargs: 'request'
    runtime = ns['_vnf_runtime']
    hold = runtime.rewind_hold = dict(context=context, claimed=False)
    class Jump(BaseException):
        pass
    def jump(*args, **kwargs):
        raise Jump()
    for origin in origins:
        with pytest.raises(Jump):
            if origin == 'say':
                ns['_vnf_wrap_display_say'](jump)('who', 'held', interact=True)
            else:
                with ns['_VNFRequestScope'](origin) as scope:
                    scope.publish()
                    jump()
        assert runtime.rewind_hold is hold and not hold['claimed']
    ns['_vnf_wrap_display_say'](lambda *a, **kw: None)('who', 'dismissed', interact=True)
    assert runtime.rewind_hold is None


@pytest.mark.parametrize('mode', ['afm', 'text', 'external'])
def test_hold_suppresses_afm_without_changing_auto_advance_setting(mode):
    ns = load_shim_functions('_vnf_pref_sync_auto_advance', namespace={
        'vnf_player': NS(enabled=True, auto_advance=True),
        '_vnf_effective_dialogue_advance_mode': lambda: mode,
        '_vnf_compute_afm_time': lambda: 4,
        'renpy': NS(config=NS(), game=NS(preferences=NS(afm_enable=False, afm_time=10)))})
    claims, released = [], []
    def claim(*args, reassert=False):
        assert reassert is False  # Rewind reconciliation must preserve overrides.
        claims.append(args)
    ns['_vnf_pref_claim'] = claim
    ns['_vnf_pref_release'] = lambda owner, preference=None: released.append((owner, preference))
    ns['_vnf_runtime'].rewind_hold = object()
    ns['_vnf_pref_sync_auto_advance']()
    # The hold's own claim outranks auto-advance; the auto-advance claim
    # stays what the agent asked for, so the release changes nothing else.
    assert claims[0] == ('rewind_hold', 'afm_enable', False, 40)
    assert ('auto_advance', 'afm_enable', mode == 'afm', 20) in claims
    assert ns['vnf_player'].auto_advance is True
    ns['_vnf_runtime'].rewind_hold = None
    ns['_vnf_pref_sync_auto_advance']()
    assert ('rewind_hold', None) in released
    assert [claim for claim in claims if claim[0] == 'auto_advance' and claim[1] == 'afm_enable'] == [
        ('auto_advance', 'afm_enable', mode == 'afm', 20)] * 2
    assert bool([claim for claim in claims if claim[1] == 'afm_time']) is (mode == 'afm')


@pytest.mark.parametrize('exit_kind', ['normal', 'rollback', 'load'])
@pytest.mark.parametrize('interactive', [False, True])
def test_say_scope_releases_only_its_normally_completed_interactive_hold(exit_kind, interactive):
    context = object()
    ns = load_shim_functions('_vnf_wrap_display_say', namespace={
        'vnf_player': NS(enabled=True),
        'renpy': NS(game=NS(context=lambda: context), config=NS(skipping=None))})
    ns['_vnf_pref_sync_auto_advance'] = lambda **kw: None
    runtime = ns['_vnf_runtime']
    hold = dict(context=context, claimed=False)
    runtime.rewind_hold = hold
    def original(who, what, *args, **kwargs):
        assert runtime.rewind_hold is hold
        if exit_kind != 'normal':
            raise type('ControlExit', (BaseException,), {})()
        return 'completed'
    wrapped = ns['_vnf_wrap_display_say'](original)
    if exit_kind == 'normal':
        assert wrapped('who', 'same repeated text', interact=interactive) == 'completed'
    else:
        with pytest.raises(BaseException):
            wrapped('who', 'same repeated text', interact=interactive)
    assert (runtime.rewind_hold is None) is (interactive and exit_kind == 'normal')


@pytest.mark.parametrize('mode', ['text', 'external'])
def test_periodic_cannot_end_held_dialogue(mode):
    ended = []
    ns = load_shim_functions('_vnf_periodic_auto_advance', namespace={
        'vnf_player': NS(enabled=True, auto_advance=True),
        '_vnf_auto_advance_active': True,
        '_vnf_effective_dialogue_advance_mode': lambda: mode,
        'renpy': NS(exports=NS(end_interaction=ended.append))})
    ns['_vnf_runtime'].rewind_hold = object()
    for _ in range(5):
        ns['_vnf_periodic_auto_advance']()
    assert not ended


@settings(max_examples=35, deadline=None)
@given(st.lists(st.sampled_from(['poll', 'load', 'reply', 'dispatch', 'retry']), min_size=1, max_size=25))
def test_late_poll_replies_never_execute_in_a_new_timeline_and_cached_truth_wins(sequence):
    events, executions, cache = [], [], {}
    def handler(name, args):
        executions.append(args['nonce'])
        return dict(success=True)
    ns = load_shim_functions('_vnf_execute_pending_command', namespace={
        'vnf_player': NS(enabled=True),
        '_vnf_pending_command_box': [None], '_vnf_command_result_cache': cache,
        '_vnf_remember_command_result': lambda nonce, event: cache.update({nonce: event}),
        '_vnf_command_handlers': {'probe': handler}, '_vnf_command_causal_boundaries': {},
        '_vnf_client': NS(has_pending_critical_events=lambda: False,
                          push_event=events.append, push_event_sync=events.append)})
    rt = ns['_vnf_runtime']
    generation, serial, pending, last = 0, 0, None, None
    outcomes, expected = {}, []
    for operation in sequence:
        if operation == 'poll':
            serial += 1
            pending = ('n'+str(serial), generation, rt.command_poll_epoch)
        elif operation == 'load':
            generation += 1
            rt.command_poll_epoch = object()
        elif operation in ('reply', 'retry'):
            candidate = last if operation == 'retry' else pending
            if candidate is not None and ns['_vnf_pending_command_box'][0] is None:
                nonce, origin, token = candidate
                ns['_vnf_buffer_polled_command']({'name': 'probe', 'nonce': nonce, 'args': {}}, token)
                last = candidate
        elif operation == 'dispatch':
            command = ns['_vnf_pending_command_box'][0]
            if command is not None:
                nonce = command['nonce']
                if nonce not in outcomes:
                    accepted = last[1] == generation
                    outcomes[nonce] = accepted
                    if accepted:
                        expected.append(nonce)
                ns['_vnf_execute_pending_command']()
                assert events[-1]['nonce'] == nonce
                assert events[-1]['success'] is outcomes[nonce]
        assert executions == expected


@pytest.mark.parametrize('multiple', [(1, 2), (2, 2)])
def test_multiple_say_prefix_cannot_release_hold_without_an_interaction(multiple):
    context = object()
    ns = load_shim_functions('_vnf_wrap_display_say', namespace={
        'vnf_player': NS(enabled=True), 'renpy': NS(game=NS(context=lambda: context), config=NS())})
    ns['_vnf_pref_sync_auto_advance'] = lambda **kw: None
    hold = dict(context=context, claimed=False)
    ns['_vnf_runtime'].rewind_hold = hold
    wrapped = ns['_vnf_wrap_display_say'](lambda *args, **kwargs: None)
    wrapped('speaker', 'line', interact=True, multiple=multiple)
    assert (ns['_vnf_runtime'].rewind_hold is None) is (multiple[0] == multiple[1])


@pytest.mark.parametrize('skipping,multiple,interactive,claims', [
    (None, (1, 2), False, False), (None, (2, 2), True, True),
    ('fast', (2, 2), True, False)])
def test_integrated_say_scope_defers_fast_skip_hold_until_native_display(skipping, multiple, interactive, claims):
    context = object()
    ns = load_shim_functions('_vnf_wrap_display_say', namespace={
        'vnf_player': NS(enabled=True),
        'renpy': NS(game=NS(context=lambda: context), config=NS(skipping=skipping))})
    ns['_vnf_pref_sync_auto_advance'] = lambda **kw: None
    runtime = ns['_vnf_runtime']
    previous = runtime.say_owner = object()
    hold = runtime.rewind_hold = dict(context=context, claimed=False)
    def original(*args, **kwargs):
        assert runtime.say_owner['interactive'] is interactive
        assert runtime.say_owner['text'] == 'Python-called repeated line'
        assert runtime.say_owner['context'] is context
        assert hold['claimed'] is claims
        return 'done'
    # Real 7/8 positional signature: multiple is args[16] after who/what.
    args = [None] * 17
    args[1], args[16] = True, multiple
    assert ns['_vnf_wrap_display_say'](original)('who', 'Python-called repeated line', *args) == 'done'
    assert runtime.say_owner is previous
    assert (runtime.rewind_hold is None) is claims


def test_rollback_boundary_retries_in_order_before_new_requests(shim_client):
    from test_transport_recovery import eventually
    from vnflight.bridge import GameState
    game, sent = GameState(), []
    recovered = [False]
    def post(path, data, timeout=2):
        if path == '/transport':
            return game.transport_status(data)
        sent.append(dict(data))
        if data.get('type') == 'game_resumed' and not recovered[0]:
            return None
        return {'ok': True}
    shim_client._post = post
    shim_client._queue_post('/event', {'type': 'game_resumed', 'reason': 'rollback', 'timeline_serial': 8})
    shim_client._queue_post('/request', {'type': 'choice', 'id': 'new-menu', 'choices': []})
    eventually(lambda: len(sent) >= 5)
    assert game.transport_status().get('state') != 'suspended'
    assert shim_client.has_pending_critical_events()
    assert all(row.get('type') == 'game_resumed' for row in sent)
    recovered[0] = True
    # An uncertain sequenced delivery retries automatically, retaining its
    # original identity and keeping the new request behind the rollback.
    eventually(lambda: not shim_client.has_pending_critical_events())
    assert sent[-1]['id'] == 'new-menu'
    assert all(row == sent[0] for row in sent[:-1])
