"""One 20 s idle window and a 240 s cap across the entire public story read."""

import time

import pytest

from vnflight import act_settle, handlers
from test_handlers import MockClient


@pytest.fixture
def windows(monkeypatch):
    seen = []
    real = handlers._WaitStoryHandback
    def capture(inner, *, seconds, armed, since=None, idle_seconds=None, answered_requests=()):
        seen.append(dict(seconds=seconds, armed=armed, idle=idle_seconds))
        return real(inner, seconds=seconds, armed=armed, since=since, idle_seconds=idle_seconds,
                    answered_requests=answered_requests)
    monkeypatch.setattr(handlers, "_WaitStoryHandback", capture)
    return seen


def public_wait(params):
    return handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "wait", params)


def test_defaults_are_a_five_minute_call_with_a_twenty_second_idle_return():
    assert act_settle.CALL_BUDGET_SECONDS == 300.0
    assert act_settle.WAIT_IDLE_SECONDS == 20.0
    assert act_settle._ACT_STORY_HANDBACK_SECONDS == 240.0


def test_public_wait_reads_flowing_story_for_its_whole_budget(windows):
    public_wait({})
    assert windows[0] == dict(seconds=237.0, armed=True, idle=20.0)


def test_short_caller_timeout_does_not_change_the_idle_limit(windows):
    public_wait({"timeout": 40})
    assert windows[0]["idle"] == 20.0 and windows[0]["armed"]


def test_internal_waits_keep_the_short_bound_and_no_idle_return(windows):
    handlers.handle_wait(handlers.HandlerContext(client=MockClient()), {"timeout": 60})
    assert windows[0]["seconds"] == 20.0 and windows[0]["idle"] is None


def test_act_uses_the_same_window_within_its_own_budget():
    assert act_settle.story_handback_seconds(295.0) == 240.0
    assert act_settle.story_handback_seconds(60.0) == 60.0
    assert act_settle.story_handback_seconds(10.0) == 20.0  # cannot fire; old bound
    assert act_settle.story_handback_seconds(None) == 20.0


def test_settle_policy_honours_the_per_call_window():
    evidence = act_settle._ActSettleEvidence(
        story_flowing=True, action_applied=True, settled_story_seconds=30.0)
    assert act_settle._act_settle_positive_verdict(evidence) is None  # 240 s default
    evidence.handback_seconds = 25.0
    assert act_settle._act_settle_positive_verdict(evidence) == act_settle._ACT_SETTLE_STORY_HANDBACK


def test_idle_return_fires_without_new_output_and_is_not_an_interrupt():
    handback = handlers._WaitStoryHandback(None, seconds=285.0, armed=True,
                                           since=time.monotonic(), idle_seconds=0.2)
    assert handback([]) is None
    handback([{"type": "narration", "text": "A line."}])
    time.sleep(0.1)
    assert handback([]) is None  # a line restarted the window
    time.sleep(0.25)
    assert handback([]) is True and handback.fired and not handback.idle_fired


def test_a_decision_found_after_a_story_handback_is_not_an_interrupt(monkeypatch):
    from test_handlers import MockWaitResult

    class FiredHandback:
        fired, idle_fired = True, False

        def __init__(self, *_args, **_kwargs):
            pass

        def __call__(self, _batch):
            return True

    monkeypatch.setattr(handlers, "_WaitStoryHandback", FiredHandback)
    client = MockClient()
    client._wait_result = MockWaitResult(
        events=[{"type": "narration", "text": "The storm passes."}],
        pending={"type": "choice_request", "id": "after-storm", "choices": ["Go on", "Rest"]},
    )
    client._wait_result.interrupted = True

    out = handlers.handle_wait(handlers.HandlerContext(client=client), {"timeout": 5})

    assert "Go on" in out["pending"]
    assert "_interrupted" not in out


def test_a_decision_ends_the_wait_on_its_own_terms_before_idle():
    handback = handlers._WaitStoryHandback(None, seconds=285.0, armed=True,
                                           since=time.monotonic(), idle_seconds=0.0)
    assert handback([{"type": "choice_request", "id": "m"}]) is None
    assert not handback.idle_fired


def test_public_act_defaults_to_the_call_budget(monkeypatch):
    seen = {}
    def act(ctx, params):
        seen.update(params)
        return {"ok": True}
    monkeypatch.setitem(handlers._HANDLERS, "act", act)
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "act", {"target": "1"})
    assert seen["result_timeout"] == 290.0
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "act", {"target": "1", "result_timeout": 30})
    assert seen["result_timeout"] == 30
    # CLI shape: an omitted --timeout arrives as timeout=None.
    seen.clear()
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "act", {"target": "1", "timeout": None})
    assert handlers._act_result_timeout(seen) == 290.0
    seen.clear()
    handlers.handle_tool(handlers.HandlerContext(client=MockClient()), "act", {"target": "1", "timeout": 0})
    assert handlers._act_result_timeout(seen) == 0.0


def test_an_alias_of_the_answered_choice_is_old_but_a_successor_still_ends_the_window():
    clock = handlers._WaitStoryHandback(None, seconds=1, armed=True, since=time.monotonic()-5,
                                        answered_requests=("first",))
    alias = {"type": "choice_request", "logical_request_id": "first", "id": "republished"}
    successor = {"type": "choice_request", "id": "second"}
    line = {"type": "narration", "text": "Next line."}
    assert clock([alias, line]) is True
    clock = handlers._WaitStoryHandback(None, seconds=1, armed=True, since=time.monotonic()-5,
                                        answered_requests=("first",))
    assert clock([alias, successor, line]) is None
    assert not clock.fired


def test_a_shorter_configured_call_still_reserves_reply_time(monkeypatch):
    import runpy
    monkeypatch.setenv("VNFLIGHT_CALL_SECONDS", "60")
    module = runpy.run_path(act_settle.__file__, run_name="vnflight.test_clock_limits")
    assert module["STORY_READ_SECONDS"] == 47
