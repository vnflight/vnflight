"""One click, one verdict: a same-nonce act() retry, before the next
decision has appeared, reads the click's retained receipt (applied when the
shim observed it, unconfirmed when it did not), as wait(action_nonce=...)
does; exactly one click reaches the game.
"""
import threading
import time

import pytest
from scripted_game import Game
from test_session_runtime import running_bridge  # noqa: F401
from vnflight import handlers
from vnflight.action_outcome import action_outcome


@pytest.mark.parametrize("observed", [True, False])
@pytest.mark.parametrize("scenario", ["retry", "scoped_wait", "unrelated_after", "unrelated_before"])
def test_a_retry_before_the_next_decision_keeps_the_verdict(running_bridge, monkeypatch, scenario, observed):
    game = Game(running_bridge, "click-evidence", monkeypatch)
    game.menu("chooser", ["Left", "Right"])
    timer_armed = threading.Event()
    timer_done = threading.Event()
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
        time.sleep(2.4)
        peer.ack_choice(cmd, "Right")
        if scenario == "unrelated_after":
            timer_armed.set()
            assert timer_done.wait(3)
        elif scenario != "unrelated_before":
            peer.ev("dialogue", character="Guide", text="You took the right-hand path.")
        if observed:
            peer.frame(new=True, click_completed_nonce=cmd["nonce"])
            # The next decision is still unavailable.
            return
        peer.ev("command_result", command="act", nonce=cmd["nonce"], success=False,
                execution_pending=False, execution_applied=True, click_executed=True,
                observation_unconfirmed=True, retry_safe=False, click_render_pending=False,
                reason="click_render_unconfirmed", observation_reason="click_scope_lost",
                error="The click ran but its render was not observed.")
    game.script["act"] = run
    try:
        handlers.handle_tool(game.ctx, "wait", {"timeout": 1})
        args = dict(target="2", result_timeout=8, action_nonce="choice-receipt")
        original = handlers.handle_tool(game.ctx, "act", args.copy())
        before = action_outcome(original)
        if scenario.startswith("unrelated"):
            assert before == ("applied" if observed else "unconfirmed"), handlers.render_tool_result_text(original)
            return
        assert before == ("applied" if observed else "unconfirmed"), handlers.render_tool_result_text(original)
        if scenario == "scoped_wait":
            replay = handlers.handle_tool(game.ctx, "wait", dict(action_nonce="choice-receipt", timeout=2))
        else:
            replay = handlers.handle_tool(game.ctx, "act", args.copy())
        assert len([c for c in game.log if c["name"] == "act"]) == 1
        assert action_outcome(replay) == before, {k: v for k, v in replay.items() if k in ("transaction_state","retry_refusal","error","reason")}
    finally:
        game.close()
        if clock:
            clock.join(5)
