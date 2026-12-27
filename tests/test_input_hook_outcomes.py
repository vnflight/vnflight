"""Post-input readiness probes must not turn progress into a false failure."""
from vnflight import navigation_handlers
import pytest

from vnflight import handlers
from test_handlers import MockClient


SKIP = dict(success=True, handled=False, auto_confirm_skipped='no_confirm_screen')


@pytest.mark.parametrize('when', ['initial', 'after_poll'])
def test_successor_choice_stops_confirmation_readiness_probes(monkeypatch, when):
    client = MockClient()
    client._state = {'custom_commands': ['after_input_text']}
    successor = dict(type='choice_request', id='next', choices=['Sleep outside'])
    if when == 'initial':
        client._state['pending_request'] = successor
    calls = []
    def command(*args, **kw):
        calls.append(kw)
        assert len(calls) == 1, 'No new hook should be submitted after native input progressed'
        return dict(SKIP)
    def poll(**kw):
        client._state['pending_request'] = successor
        return [{'type': 'narration', 'text': 'The name was accepted.'}]
    monkeypatch.setattr(client, 'command', command)
    monkeypatch.setattr(client, 'poll', poll)
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Maren', 'wait': False})
    assert result['confirmed'] is True
    assert result['auto_confirm_skipped'] == 'input_progressed'
    assert 'auto_confirm_error' not in result and 'auto_confirm_queued' not in result
    if when == 'after_poll':
        assert client._prefetched_events == [{'type': 'narration', 'text': 'The name was accepted.'}]


@pytest.mark.parametrize('late', [
    dict(success=False, pending=True, command_nonce='hook-1'),
    dict(success=False, acceptance_unknown=True, mutation_may_have_applied=True,
         transaction_state='acceptance_unknown', command_nonce='hook-1'),
    dict(success=False, execution_pending=True, command_nonce='hook-1'),
])
def test_successful_noop_cannot_hide_a_later_unconfirmed_hook(monkeypatch, late):
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    responses = [dict(SKIP), late]
    monkeypatch.setattr(client, 'command', lambda *a, **kw: responses.pop(0))
    monkeypatch.setattr(client, 'poll', lambda **kw: [])
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Maren', 'wait': False})
    assert result['confirmed'] is True  # Only the input itself is confirmed.
    assert result['auto_confirm_unconfirmed'] is True
    assert result['auto_confirm_nonce'] == 'hook-1'
    assert 'auto_confirm_skipped' not in result and 'auto_confirm_error' not in result
    rendered = handlers.render_tool_result_text(handlers.strip_internal_result_fields(result))
    assert 'automatic confirmation is unconfirmed' in rendered
    assert 'automatic confirmation failed' not in rendered
    assert responses == []


def test_successful_noop_cannot_hide_a_later_real_failure(monkeypatch):
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    responses = [dict(SKIP), dict(success=False, error='Confirm unavailable')]
    monkeypatch.setattr(client, 'command', lambda *a, **kw: responses.pop(0))
    monkeypatch.setattr(client, 'poll', lambda **kw: [])
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Maren', 'wait': False})
    assert result['_after_input_text_error'] == 'Confirm unavailable'
    assert 'Do not repeat the input' in result['auto_confirm_error']
    assert 'auto_confirm_skipped' not in result


def test_expired_noop_budget_preserves_honest_skip(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(handlers.time, 'monotonic', lambda: clock[0])
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    calls = []
    def command(*a, **kw):
        calls.append(kw)
        return dict(SKIP)
    def poll(**kw):
        clock[0] += 6
        return []
    monkeypatch.setattr(client, 'command', command)
    monkeypatch.setattr(client, 'poll', poll)
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Maren', 'wait': False})
    assert len(calls) == 1
    assert result['auto_confirm_skipped'] == 'no_confirm_screen'
    assert 'auto_confirm_error' not in result and 'auto_confirm_unconfirmed' not in result


def test_probe_refused_before_submission_does_not_erase_previous_noop(monkeypatch):
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    responses = [dict(SKIP), dict(success=False, reason='transport_timeout_before_submission')]
    monkeypatch.setattr(client, 'command', lambda *a, **kw: responses.pop(0))
    monkeypatch.setattr(client, 'poll', lambda **kw: [])
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Maren', 'wait': False})
    assert result['auto_confirm_skipped'] == 'no_confirm_screen'
    assert 'auto_confirm_error' not in result and 'auto_confirm_unconfirmed' not in result


def test_transport_exception_remains_unconfirmed(monkeypatch):
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    def command(*a, **kw):
        raise TimeoutError('Reply lost after submission')
    monkeypatch.setattr(client, 'command', command)
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Maren', 'wait': False})
    assert result['auto_confirm_unconfirmed'] is True
    assert 'do not repeat the input' in result['auto_confirm_message']
    assert result['_after_input_text']['error'] == 'Reply lost after submission'
    assert 'auto_confirm_skipped' not in result and 'auto_confirm_error' not in result


@pytest.mark.parametrize('receipt', [
    dict(success=False, error="Please retry typing"),
    dict(success=False, acceptance_unknown=True, error="Please retry typing"),
])
def test_confirmation_failure_never_turns_hook_text_into_fresh_input_advice(monkeypatch, receipt):
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    monkeypatch.setattr(client, 'command', lambda *a, **kw: dict(receipt))
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Maren', 'wait': False})
    guidance = result.get('auto_confirm_error', result.get('auto_confirm_message'))
    assert 'do not repeat the input' in guidance.lower()
    assert 'retry typing' not in guidance
    assert result['_after_input_text']['error'] == receipt['error']


def test_queued_rewind_is_pending_with_command_recovery_guidance(monkeypatch):
    client = MockClient()
    monkeypatch.setattr(client, 'command', lambda *a, **kw: dict(
        success=True, execution_pending=True, nonce='rewind-nonce', command='rewind'))
    result = handlers.handle_tool(handlers.HandlerContext(client), 'rewind', {})
    assert result['command_nonce'] == 'rewind-nonce'
    assert result['action_outcome'] == 'pending'
    text = handlers.render_tool_result_text(result)
    assert 'Command accepted; execution is not yet confirmed' in text
    assert 'same command_nonce' in text
    assert 'Continue with wait' not in text


@pytest.mark.parametrize('extra', [{}, {'transaction_state': 'applied', 'execution_applied': True}])
def test_failed_receipt_cannot_claim_skip(monkeypatch, extra):
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    client._command_results['after_input_text'] = dict(SKIP, success=False, error='Game hook failed', **extra)
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Maren', 'wait': False})
    assert result['_after_input_text_error'] == 'Game hook failed'
    assert 'Do not repeat the input' in result['auto_confirm_error']
    if extra.get('execution_applied'):
        assert result['auto_confirm_execution_applied'] is True
        assert result['auto_confirm_retry_safe'] is False
        assert 'Do not repeat the input' in result['auto_confirm_error']
    assert 'auto_confirm_skipped' not in result
    assert 'auto_confirm_queued' not in result
MENU = dict(type='choice', choices=[dict(label='Ask about the road', index=1)])
PENDING = dict(success=False, pending=True, command_nonce='hook-1')
FAILED = dict(success=False, error='Game hook failed')
APPLIED = dict(FAILED, transaction_state='applied', execution_applied=True)


def _input_then(monkeypatch, receipt, pending, command_results=()):
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    monkeypatch.setattr(client, 'command', lambda *a, **kw: dict(receipt))
    monkeypatch.setattr(client, 'poll', lambda **kw: [])
    wait_result = dict(story=[dict(type='narration', text='He nods.')])
    if pending:
        wait_result['pending'] = pending
    if command_results:
        wait_result['command_results'] = list(command_results)
    monkeypatch.setattr(navigation_handlers, 'handle_wait', lambda ctx, params: dict(wait_result))
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Ari'})
    public = handlers.strip_internal_result_fields(result)
    return result, public, handlers.render_tool_result_text(public)


@pytest.mark.parametrize('receipt', [PENDING, FAILED, APPLIED])
def test_next_menu_rewords_but_keeps_a_hook_failure_or_open_receipt(monkeypatch, receipt):
    # Roadwarden: both alarms sat above the next TOPICS menu. The input took;
    # the hook's own failure or open receipt stays reported.
    result, public, text = _input_then(monkeypatch, receipt, MENU)
    assert result['auto_confirm_after_progress'] is True
    assert 'auto_confirm_superseded' not in result and 'auto_confirm_skipped' not in result
    assert 'Input was entered' not in text and 'Your input was taken and the story moved on' in text
    assert 'Do not repeat the input.' in text
    assert public['auto_confirm_receipt']['success'] is False
    if receipt is PENDING:
        assert result['auto_confirm_unconfirmed'] is True
        assert 'has not reported its result' in text
    else:
        assert 'confirm step failed: Game hook failed.' in text
        assert public['auto_confirm_receipt']['error'] == 'Game hook failed'
    if receipt is APPLIED:
        assert public['auto_confirm_execution_applied'] is True
        assert public['auto_confirm_retry_safe'] is False
        assert public['auto_confirm_receipt']['execution_applied'] is True


@pytest.mark.parametrize('receipt', [PENDING, FAILED])
def test_next_menu_rewords_a_text_format_wait(monkeypatch, receipt):
    # MCP waits come back in text format, where
    # "pending" is the rendered menu and the structured one is in "_data".
    from vnflight.format import format_wait_text
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    monkeypatch.setattr(client, 'command', lambda *a, **kw: dict(receipt))
    monkeypatch.setattr(client, 'poll', lambda **kw: [])
    data = dict(status=dict(state='blocked_on_choice'), story=[dict(type='narration', text='He nods.')],
                pending=dict(MENU))

    def text_wait(ctx, params):
        out = format_wait_text(dict(data), fmt='text')
        out['_data'] = data
        return out
    monkeypatch.setattr(navigation_handlers, 'handle_wait', text_wait)
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Ari'})
    text = handlers.render_tool_result_text(handlers.strip_internal_result_fields(result))
    assert result['auto_confirm_after_progress'] is True
    assert 'Input was entered' not in text and 'Your input was taken and the story moved on' in text



TOPIC = dict(label='Which train stops at Cedar Junction?', screen='nvl', actions=['Jump'], _category='topics')
CONFIRM = dict(label='Confirm', screen='input', actions=['Function'])


@pytest.mark.parametrize('buttons, progressed', [
    ([TOPIC], True),
    ([dict(TOPIC, disabled=True)], False),
    ([CONFIRM], False),
])
def test_topic_buttons_count_as_the_story_moving_on(monkeypatch, buttons, progressed):
    # The next decision was a TOPICS screen of
    # buttons, not a menu, and "unconfirmed" sat beside the hook's late success.
    from vnflight.format import format_wait_text
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    monkeypatch.setattr(client, 'command', lambda *a, **kw: dict(PENDING))
    monkeypatch.setattr(client, 'poll', lambda **kw: [])
    late = dict(command='after_input_text', nonce='hook-1', success=True, handled=False)
    data = dict(status=dict(state='waiting'), story=[dict(type='narration', text='He straightens up.')],
                buttons=[dict(b) for b in buttons])

    def text_wait(ctx, params):
        out = format_wait_text(dict(data), fmt='text')
        out['_data'] = data
        out['command_results'] = [dict(late)]
        return out
    monkeypatch.setattr(navigation_handlers, 'handle_wait', text_wait)
    result = handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'Cedar Junction'})
    text = handlers.render_tool_result_text(handlers.strip_internal_result_fields(result))
    if progressed:
        assert result['auto_confirm_superseded'] == 'unconfirmed'
        assert 'automatic confirmation' not in text and 'confirm step' not in text
    else:
        assert result['auto_confirm_unconfirmed'] is True
        assert 'auto_confirm_superseded' not in result

def test_same_hook_reporting_success_later_clears_the_open_receipt(monkeypatch):
    late = dict(command='after_input_text', nonce='hook-1', success=True, handled=False)
    result, public, text = _input_then(monkeypatch, PENDING, MENU, [late])
    assert result['auto_confirm_superseded'] == 'unconfirmed'
    assert result['auto_confirm_skipped'] == 'input_progressed'
    assert 'auto_confirm_unconfirmed' not in result and 'auto_confirm_after_progress' not in result
    assert public['auto_confirm_late_receipt']['success'] is True
    assert 'confirm step' not in text and 'automatic confirmation' not in text


@pytest.mark.parametrize('late', [
    dict(command='after_input_text', nonce='other-hook', success=True),
    dict(command='after_input_text', nonce='hook-1', success=True, outcome_unconfirmed=True),
    dict(command='after_input_text', nonce='hook-1', success=False, error='late failure', pending=True),
])
def test_another_or_unclean_late_receipt_keeps_the_open_receipt(monkeypatch, late):
    result, _, text = _input_then(monkeypatch, PENDING, MENU, [late])
    assert result['auto_confirm_unconfirmed'] is True and result['auto_confirm_after_progress'] is True
    assert 'has not reported its result' in text


def test_same_hook_reporting_failure_later_says_it_failed(monkeypatch):
    # A known late failure must not read as "not reported".
    late = dict(command='after_input_text', nonce='hook-1', success=False, error='late failure')
    result, public, text = _input_then(monkeypatch, PENDING, MENU, [late])
    assert result['auto_confirm_unconfirmed'] is True and result['auto_confirm_after_progress'] is True
    assert public['auto_confirm_late_receipt']['error'] == 'late failure'
    assert 'confirm step failed: late failure. Do not repeat the input.' in text
    assert 'has not reported' not in text


@pytest.mark.parametrize('receipt', [PENDING, FAILED])
@pytest.mark.parametrize('pending', [
    dict(type='input', prompt='Your name?'),
    dict(type='choice', choices=[dict(label='Who are you?', caption=True)]),
    dict(type='choice', choices=[dict(label='Leave', index=1, disabled=True)]),
    dict(type='choice', choices=[dict(label='Leave', index=1, enabled=False)]),
    None,
])
def test_no_selectable_successor_keeps_the_input_alarm(monkeypatch, receipt, pending):
    result, _, text = _input_then(monkeypatch, receipt, pending)
    assert 'auto_confirm_after_progress' not in result and 'auto_confirm_superseded' not in result
    assert 'Input was entered, but automatic confirmation' in text


ASKED_AGAIN = dict(type='input', id='input-2', prompt='What do you try to do?')


def _typed_then(monkeypatch, pending):
    client = MockClient(); client._state = {'custom_commands': ['after_input_text']}
    client._input_result = dict(client._input_result, request_id='input-1')
    monkeypatch.setattr(client, 'command', lambda *a, **kw: dict(PENDING))
    monkeypatch.setattr(client, 'poll', lambda **kw: [])
    wait = dict(story=[dict(type='narration', text='The spider lunges.')], pending=dict(pending))
    monkeypatch.setattr(navigation_handlers, 'handle_wait', lambda ctx, params: dict(wait))
    return handlers.handle_input_text(handlers.HandlerContext(client), {'text': 'fire'})


def test_a_new_input_request_counts_as_the_story_moving_on(monkeypatch):
    # Roadwarden spider fight: "fire", an auto-taken reply, then the same question.
    result = _typed_then(monkeypatch, ASKED_AGAIN)
    assert result['auto_confirm_after_progress'] is True
    text = handlers.render_tool_result_text(handlers.strip_internal_result_fields(result))
    assert 'Input was entered, but automatic confirmation' not in text


@pytest.mark.parametrize('pending', [dict(ASKED_AGAIN, id='input-1'), dict(ASKED_AGAIN, id=None)])
def test_the_typed_input_or_an_unidentified_one_keeps_the_input_alarm(monkeypatch, pending):
    # Story drained with it may be the typed prompt's own lead-up.
    result = _typed_then(monkeypatch, pending)
    assert 'auto_confirm_after_progress' not in result and result['auto_confirm_unconfirmed'] is True


def test_a_late_hook_row_names_the_input_it_confirmed():
    from vnflight.format import build_wait_data, format_wait_text
    ctx = handlers.HandlerContext(MockClient())
    handlers._remember_input_hook_text(ctx, 'input-hook-n1-0', 'fire')
    rows = [dict(type='command_result', late_command_result=True, command='after_input_text',
                 nonce=nonce, success=True) for nonce in ('input-hook-n1-0', 'input-hook-gone-0')]
    data = build_wait_data(rows)
    handlers._name_input_hook_rows(ctx, data)
    note = format_wait_text(data)['command_result_note'].splitlines()
    assert note == ['[Late result] Confirmation of your input “fire” succeeded.',
                    '[Late result] Confirmation of an earlier input succeeded.']


def test_remembered_hook_texts_stay_bounded():
    ctx = handlers.HandlerContext(MockClient())
    for n in range(handlers._INPUT_HOOK_TEXTS_KEPT + 5):
        handlers._remember_input_hook_text(ctx, 'input-hook-%d-0' % n, 'text %d' % n)
    assert len(ctx._input_hook_texts) == handlers._INPUT_HOOK_TEXTS_KEPT
    assert 'input-hook-0-0' not in ctx._input_hook_texts


@pytest.mark.parametrize('hook_nonce, row_nonce, own', [
    ('input-hook-n-1', 'input-hook-n-1', True),
    ('input-hook-n-1', 'input-hook-n-0', False),  # an earlier probe of the same input
    (None, 'input-hook-n-0', True),               # nonce never named: the prefix decides
    (None, 'input-hook-m-0', False),
])
def test_the_exact_hook_nonce_decides_when_it_is_known(hook_nonce, row_nonce, own):
    result = dict(input_nonce='n', auto_confirm_unconfirmed=True)
    if hook_nonce:
        result['auto_confirm_nonce'] = hook_nonce
    row = dict(command='after_input_text', nonce=row_nonce, success=True, click_executed=True)
    assert handlers._is_own_hook_row(result, row) is own
    assert (handlers._late_hook_receipt(result, [row]) is row) is own
    assert (handlers._late_input_confirmation(dict(result, command_results=[row])) is row) is own


def test_a_late_no_op_probe_row_is_not_reported():
    # Roadwarden: probes that found no confirm screen arrived after the
    # story moved on and read "[Late result] Confirmation … succeeded".
    from vnflight.format import build_wait_data, format_wait_text
    rows = [dict(type='command_result', late_command_result=True, command='after_input_text',
                 nonce='input-hook-n1-10', success=True, handled=False,
                 auto_confirm_skipped='no_confirm_screen')]
    out = format_wait_text(build_wait_data(rows))
    assert 'command_result_note' not in out
    assert out['command_results'][0]['auto_confirm_skipped'] == 'no_confirm_screen'
