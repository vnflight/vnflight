"""An act's reply never states a decision ahead of unread story, and a
click whose own story the reply delivered is applied.

Long Live the Queen's weekend menu (its question still unread) and a
click whose render the shim lost while the story moved on, as reviewed.
Game text is invented.
"""
import time

import pytest
from scripted_game import Game
from test_session_runtime import running_bridge  # noqa: F401
from test_story_read_failures import _act_reply_with_menu, CHOICE, Fake, ProbeClient
from vnflight import handlers
from vnflight.action_outcome import action_outcome


@pytest.mark.parametrize("receipt", ["unobserved", "confirmed"])
@pytest.mark.parametrize("scenario", ["retry", "scoped_wait", "unrelated_after", "unrelated_before"])
def test_one_click_has_one_verdict_whatever_story_follows(running_bridge, monkeypatch, scenario, receipt):
    """The verdict is the click's receipt: the original reply, a same-nonce
    retry and wait(action_nonce=...) read the same one. Story order is not
    evidence: a line after the click (its own, or an independent clock's)
    never turns an unobserved click into an applied one."""
    import threading
    game = Game(running_bridge, "click-evidence", monkeypatch)
    game.menu("chooser", ["Left", "Right"])
    timer_armed, timer_done = threading.Event(), threading.Event()

    def clock_callback():
        if timer_armed.wait(4):
            game.ev("narration", text="The independent clock chimed.", source="ambient-clock")
        timer_done.set()
    clock = threading.Thread(target=clock_callback) if scenario.startswith("unrelated") else None
    if clock:
        clock.start()

    def run(peer, cmd):
        if scenario == "unrelated_before":
            timer_armed.set()
            assert timer_done.wait(3)
        peer.ack_choice(cmd, "Right")
        if scenario == "unrelated_after":
            timer_armed.set()
            assert timer_done.wait(3)
        elif scenario != "unrelated_before":
            peer.ev("dialogue", character="Guide", text="You took the right-hand path.")
        if receipt == "unobserved":
            peer.ev("command_result", command="act", nonce=cmd["nonce"], success=False,
                    execution_pending=False, execution_applied=True, click_executed=True,
                    observation_unconfirmed=True, retry_safe=False, click_render_pending=False,
                    reason="click_render_unconfirmed", observation_reason="click_scope_lost",
                    error="The click ran, but its result was not observed directly.")
        else:
            # The shim saw this click set the story moving: its receipt says so.
            peer.ev("command_result", command="act", nonce=cmd["nonce"], success=True,
                    execution_pending=False, execution_applied=True, click_executed=True,
                    click_render_pending=False, resolved_as="choice", label="Right")
    game.script["act"] = run
    try:
        handlers.handle_tool(game.ctx, "wait", {"timeout": 1})
        args = dict(target="2", result_timeout=8, action_nonce="choice-receipt")
        original = handlers.handle_tool(game.ctx, "act", args.copy())
        verdict = action_outcome(original)
        expected = "unconfirmed" if receipt == "unobserved" else "applied"
        assert verdict == expected, handlers.render_tool_result_text(original)
        if scenario.startswith("unrelated"):
            return
        if scenario == "scoped_wait":
            replay = handlers.handle_tool(game.ctx, "wait", dict(action_nonce="choice-receipt", timeout=2))
        else:
            replay = handlers.handle_tool(game.ctx, "act", args.copy())
        assert len([c for c in game.log if c["name"] == "act"]) == 1
        assert action_outcome(replay) == verdict, handlers.render_tool_result_text(replay)
    finally:
        game.close()
        if clock:
            clock.join(5)


@pytest.mark.parametrize("mode", ["short", "outage", "ample"])
def test_an_act_never_shows_options_ahead_of_their_unread_question(mode, monkeypatch):
    fake = Fake()
    fake.push(type="narration", text="Earlier line.")
    client = ProbeClient(fake)
    client.poll(timeout=0)
    fake.push(type="narration", text="Which path this weekend?")
    fake.push(**dict(CHOICE))
    fake.pending = dict(CHOICE, _seq=fake.event_counter)
    result = _act_reply_with_menu()
    ctx = handlers.HandlerContext(client)
    assert not handlers._decision_prefix_delivered(ctx, client.state())
    if mode == "outage":
        def unavailable(*args, **kwargs):
            raise TimeoutError("state could not be checked")
        monkeypatch.setattr(client, "state", unavailable)
    params = {"_result_deadline": time.monotonic() + (0.8 if mode == "short" else 10)}
    handlers._withhold_act_decision_behind_unread_story(ctx, result, params)
    handlers._drain_trailing_story_before_decision(ctx, result, params)
    text = handlers.render_tool_result_text(result)
    assert "Walk in the Gardens" not in text or "Which path this weekend?" in text, text
