"""An act gets the same story budget as wait(), and the same quiet exit.

Acts carry ``_result_deadline`` and no ``timeout``,
so the settle loop's ``min(timeout, 60)`` capped every act at 60 s while
wait() read story up to the call budget. Owner (Nov 5 2026): if wait has the
higher cap, act should too. With the cap gone, silence must end the loop.
"""
from types import SimpleNamespace

import pytest

from vnflight import act_settle, handlers


@pytest.mark.parametrize('params,remaining', [
    ({'_result_deadline': 290}, 280),
    ({'timeout': None, '_result_deadline': 290}, 280),   # the CLI sends None
    ({'_result_deadline': -(10**400)}, 0),
    ({'_result_deadline': 10**400}, act_settle.CALL_BUDGET_SECONDS),
    ({'timeout': 5, '_result_deadline': 290}, 5),        # an explicit timeout still bounds it
    ({'timeout': 200, '_result_deadline': 290}, 200),    # ... without the old 60 s cap
    ({}, 60),
])
def test_an_act_deadline_is_the_call_budget_not_sixty_seconds(monkeypatch, params, remaining):
    monkeypatch.setattr(act_settle, 'time', SimpleNamespace(time=lambda: 1000, monotonic=lambda: 10))
    assert act_settle._act_settle_deadline(params) == 10 + remaining


class _ContinueForever:
    """A verdict that never ends the act: only the loop's own exits can."""
    handback_clock_running = False
    story_handback_at = None

    def judge(self, rendered, now=None):
        return act_settle._ACT_SETTLE_CONTINUE

    def note_transaction(self, view):
        pass

    def note_empty_probe(self, meaningful):
        pass


def _run_loop(monkeypatch, outputs):
    clock = dict(t=0.0)
    fake_time = SimpleNamespace(time=lambda: clock['t'], monotonic=lambda: clock['t'],
                                sleep=lambda s: clock.__setitem__('t', clock['t'] + s))
    monkeypatch.setattr(handlers, 'time', fake_time)
    monkeypatch.setattr(act_settle, 'time', fake_time)
    monkeypatch.setattr(handlers, '_stop_failed_or_preempted_act', lambda *a: False)
    monkeypatch.setattr(handlers, '_merge_newer_render', lambda *a, **k: None)
    feed = iter(outputs)

    def wait(ctx, params):
        clock['t'] += params['timeout']
        return next(feed, {})
    monkeypatch.setattr(handlers, 'handle_wait', wait)
    handlers._settle_act_until_verdict(
        SimpleNamespace(), {}, {'_result_deadline': 290.0}, {'text': 'opening'}, _ContinueForever())
    return clock['t']


def test_a_quiet_act_returns_after_the_idle_window_not_the_budget(monkeypatch):
    ended = _run_loop(monkeypatch, [])
    assert handlers.WAIT_IDLE_SECONDS <= ended < handlers.WAIT_IDLE_SECONDS + 10
    assert ended < 280


def test_story_that_keeps_coming_resets_the_idle_window(monkeypatch):
    story = [{'text': 'line %d' % n} for n in range(40)]  # new output on every poll
    ended = _run_loop(monkeypatch, story)
    assert ended > 60  # the old cap would have stopped here


def test_controls_that_keep_changing_without_story_do_not_hold_the_act(monkeypatch):
    # wait() counts story as activity; a changing button
    # row or footer alone must still let a quiet act end after the idle window.
    churn = [{'buttons': 'Countdown %d' % n} for n in range(200)]
    ended = _run_loop(monkeypatch, churn)
    assert ended < handlers.WAIT_IDLE_SECONDS + 10


def test_a_repeated_line_of_narration_still_counts_as_story(monkeypatch):
    # Identical narration repeated by the game has the same
    # visible signature, is absorbed rather than promoted, and must still
    # reset the idle window.
    repeated = [{'text': 'The wind howls.'} for _ in range(40)]
    ended = _run_loop(monkeypatch, repeated)
    assert ended > 60
