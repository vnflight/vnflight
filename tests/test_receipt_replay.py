"""Two synthetic traces through a real loopback bridge and public handlers."""
from collections import deque
import time
from types import SimpleNamespace

import pytest

from scripted_game import Game
from test_session_runtime import running_bridge  # noqa: F401
from vnflight import bridge, client, handlers


@pytest.mark.parametrize("scoped, passage", [
    (False, ((.2, "First line."), (.5, "Last line."))),
    (True, ((.2, "Again."), (.3, "Again."), (.5, "Last line."))),
])
def test_menu_receipt_replay(running_bridge, simulated_story_time, monkeypatch, scoped, passage):
    clock = simulated_story_time
    monkeypatch.setattr(client, "time", clock)
    # Dispatch commands synchronously at the recorded call boundaries.
    monkeypatch.setattr(Game, "_run", lambda self: None)
    game = Game(running_bridge, "trace", monkeypatch)
    game.close()
    origin, epoch = clock.now, time.time()
    # Only the time observed by the bridge advances with the reader.
    # Networking and thread shutdown still use real sleeps.
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock

    install_clock(
        monkeypatch,
        SimpleNamespace(
            monotonic=clock.monotonic, time=lambda: epoch + (clock.now - origin), sleep=time.sleep
        ),
        BRIDGE_CLOCK_MODULES,
    )
    schedule = deque()
    advance = clock.sleep

    def sleep(seconds):
        advance(seconds)
        assert clock.now - origin <= 25
        while schedule and schedule[0][0] <= clock.now:
            _, emit = schedule.popleft()
            emit()

    monkeypatch.setattr(clock, "sleep", sleep)

    def call(tool, **params):
        reply = handlers.handle_tool(game.ctx, tool, dict(timeout=6, **params))
        text = handlers.render_tool_result_text(reply)
        visible = [line.strip() for line in text.splitlines()
                   if line.strip() and not line.startswith(("Note:", "---"))]
        return visible, reply.get("transaction_state"), game.client.cursor

    start = ["1: Left", "2: Right"]
    finish = ["1: North", "2: South"]
    game.menu("fork", ["Left", "Right"])
    assert call("wait") == (start, None, 1)
    assert call("act", target="2", wait=False) == ([], "accepted", 1)
    command = game.state.consume_command()
    assert command["name"] == "act"

    def choose():
        ack = dict(command="act", nonce=command["nonce"], success=True)
        game.ev("command_result", execution_pending=True, resolved_as="choice", label="Right", **ack)
        game.ev("command_result", execution_pending=False, **ack)
        game.ev("choice_resolved", request_id="fork")

    start_time = clock.now
    schedule.append((start_time + .1, choose))
    for delay, line in passage:
        schedule.append((start_time + delay, lambda text=line: game.ev("narration", text=text)))
    schedule.append((start_time + .6, lambda: game.menu("crossing", ["North", "South"])))

    # The scoped drain owns the rows without advancing the ordinary cursor.
    expected = ["Selected 2: Right", *(text for _, text in passage), *finish]
    end = 6 + len(passage)
    params = {"action_nonce": command["nonce"]} if scoped else {}
    assert call("wait", **params) == (expected, "settled", 1 if scoped else end)
    assert not schedule
    assert call("wait") == (finish, None, end)
