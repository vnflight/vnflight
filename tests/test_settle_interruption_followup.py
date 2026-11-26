"""An interrupt request arriving between settlement and follow-up wins."""
from types import SimpleNamespace

import pytest

from vnflight import handlers
from test_handlers import MockClient, MockWaitResult


@pytest.mark.parametrize('params,remaining', [
    ({'timeout': 10**400}, 60),
    ({'timeout': 5, '_result_deadline': 10**400}, 5),
    ({'timeout': 5, '_result_deadline': -(10**400)}, 0),
])
def test_unrepresentable_settle_inputs_stay_bounded(monkeypatch, params, remaining):
    from vnflight import act_settle
    monkeypatch.setattr(act_settle, 'time', SimpleNamespace(time=lambda: 1000, monotonic=lambda: 10))
    assert act_settle._act_settle_deadline(params) == 10 + remaining


@pytest.mark.parametrize('wall_step', [-3600, 3600])
def test_settle_budget_survives_system_clock_changes(monkeypatch, wall_step):
    from vnflight import act_settle
    clock = dict(wall=10000.0, monotonic=10.0)
    polls = []
    def sleep(seconds):
        clock['monotonic'] += seconds
    fake_time = SimpleNamespace(time=lambda: clock['wall'],
                               monotonic=lambda: clock['monotonic'], sleep=sleep)
    monkeypatch.setattr(handlers, 'time', fake_time)
    monkeypatch.setattr(act_settle, 'time', fake_time)
    monkeypatch.setattr(handlers, '_stop_failed_or_preempted_act', lambda *args: False)
    monkeypatch.setattr(handlers, '_keep_rejected_render_occurrences', lambda *args: None)
    def wait(ctx, params):
        polls.append(params)
        assert len(polls) <= 4, 'a backward clock step extended the settle budget'
        clock['monotonic'] += min(1.0, params['timeout'])
        clock['wall'] += wall_step
        return {}
    monkeypatch.setattr(handlers, 'handle_wait', wait)
    observer = SimpleNamespace(judge=lambda _: handlers._ACT_SETTLE_CONTINUE,
        handback_clock_running=False, story_handback_at=None,
        note_transaction=lambda _: None, note_empty_probe=lambda _: None)
    handlers._settle_act_until_verdict(None, {},
        {'timeout': 60, '_result_deadline': clock['monotonic'] + 3.25}, {}, observer)
    assert len(polls) == 3
    assert clock['monotonic'] == pytest.approx(13.25)


@pytest.mark.parametrize('wall_step', [0, -3600, 3600])
def test_post_choice_advance_preserves_remaining_wait_budget(monkeypatch, wall_step):
    from vnflight import act_settle
    clock = dict(wall=10000.0, monotonic=10.0)
    client = MockClient()
    ctx = handlers.HandlerContext(client=client)
    stale = dict(type='choice_request', id='stale', choices=['Tell him.'])
    fresh = dict(type='choice_request', id='fresh', choices=['Leave.'])
    client._state = dict(status='waiting_for_input', pending_request=stale)
    client._act_result = dict(ok=True, resolved_as='choice')
    waits = [
        MockWaitResult(events=[dict(type='narration', text='She begins.')], pending=stale),
        MockWaitResult(events=[], pending=stale),
        MockWaitResult(events=[dict(type='narration', text='Finished.')], pending=fresh),
    ]
    budgets = []
    def wait(timeout=60, **kwargs):
        budgets.append(timeout)
        if len(waits) == 1:
            clock['monotonic'] += timeout
            clock['wall'] += timeout
        result = waits.pop(0)
        client._acted_request_id = None
        client._state = dict(status='waiting_for_input', pending_request=result.pending)
        return result
    def command(name, **kwargs):
        assert name == 'advance'
        clock['monotonic'] += 4.75
        clock['wall'] += 4.75 + wall_step
        return dict(ok=True, success=True)
    client.wait, client.command = wait, command
    fake_time = SimpleNamespace(time=lambda: clock['wall'],
        monotonic=lambda: clock['monotonic'], sleep=lambda _: None)
    monkeypatch.setattr(handlers, 'time', fake_time)
    monkeypatch.setattr(act_settle, 'time', fake_time)
    handlers.handle_act(ctx, dict(target='1', wait=True, timeout=5))
    assert clock['monotonic'] == pytest.approx(15.0)
    assert budgets[-1] == pytest.approx(.25)


def test_interrupt_request_after_settle_prevents_followup_wait(monkeypatch):
    interrupted = False
    ctx = handlers.HandlerContext(client=MockClient())
    ctx.hooks.on_event = lambda events: interrupted
    rendered = {"buttons": "Old button", "_data": {"buttons": [{"label": "Old button"}]}}
    calls = []

    def wait(context, params):
        calls.append(params)
        return dict(rendered)

    observer = SimpleNamespace(preempts=True, story_handback=False,
                               note_transaction=lambda value: None,
                               judge=lambda value: None)
    monkeypatch.setattr(handlers, "handle_wait", wait)
    monkeypatch.setattr(handlers, "_ActSettleObserver", lambda *args, **kwargs: observer)

    def settled(context, result, params, current, settle):
        nonlocal interrupted
        interrupted = True
        return current

    monkeypatch.setattr(handlers, "_settle_act_until_verdict", settled)
    result = {"ok": True, "resolved_as": "choice"}
    handlers._settle_wait_after_action(
        ctx, result, {"timeout": 10}, button_context=False,
        pre_state_sig=None, pre_rendered=rendered,
        pre_visible_sig=handlers._visible_output_signature(rendered),
        pre_pending_id=None, pre_was_button_only=False,
    )
    assert len(calls) == 1, "an interrupt request must prevent the extra follow-up wait"
    assert result.get("_interrupted") is True
