"""Generated reader journeys against a real bridge and a scripted game."""
from collections import Counter
import itertools
import random
import re
import threading
import time

import pytest

from scripted_game import AUTO, HELD, call, game, running_bridge  # noqa: F401


def _check_next_step(result, text):
    # The scripted peer has native menus and prompts. A timed-out read
    # without one must tell the reader how to continue, once, after story.
    instructions = re.findall(r"\b(?:wait|advance)\(", text)
    assert len(instructions) <= 1, text
    # A deliberate stop on a newly delivered manual line is itself a
    # decision to click. A timeout with manual pacing is still a timeout.
    if result.get("_ended_by") == "held_line":
        assert result["playback_status"]["line_awaits_click"], text
        return
    if not (result.get("pending") or result.get("endings")
            or result.get("stream_closed") or result.get("_title_boundary")):
        assert len(instructions) == 1, text


def test_wait_on_an_action_the_game_has_not_run_gives_one_next_step(game):
    g = game("slow-turn")
    run = threading.Event()

    def turn(g, command):
        assert run.wait(30)
        g.ack_choice(command, "Explore")
        g.ev("narration", text="Passage-one.")
        g.menu("continue", ["Continue"], status=HELD)

    g.script["act"] = turn
    g.menu("start", ["Explore", "Stay"], status=HELD)
    try:
        assert "Explore" in call(g.ctx, "wait", dict(timeout=3))[1]
        call(g.ctx, "act", dict(target="1", wait=False, result_timeout=.5))
        result, text, _ = call(g.ctx, "wait", dict(timeout=.5))
        assert "Action accepted; execution is not yet confirmed." in text, text
        assert len(re.findall(r"\bwait\(action_nonce=", text)) == 1, text
        _check_next_step(result, text)
    finally:
        run.set()
    assert "Passage-one." in call(g.ctx, "wait", dict(timeout=10))[1]


@pytest.mark.parametrize("status, nav", [(AUTO, False), (AUTO, True), (HELD, False)])
def test_wait_read_cap_leaves_a_single_step_after_the_last_line(game, monkeypatch, status, nav):
    from vnflight import handlers
    g = game("capped-journey")
    # Use the actual poll deadline, not a fired handback callback.
    from vnflight import wait_handlers as _wait_handlers
    monkeypatch.setattr(_wait_handlers, "STORY_READ_SECONDS", .65)
    g.ev("narration", text="Passage-one.")
    if nav:
        hud = dict(id="hud:menu", source="button", type="nav", category="navigation",
                   display_label="Settings", screen="hud", action_names=["ShowMenu"])
        g.frame([hud], [dict(hud, label="Settings", actions=["ShowMenu"])], status=status, new=True)
    else:
        g.frame(status=status, new=True)
    result, text, _ = call(g.ctx, "wait")
    _check_next_step(result, text)
    if nav:
        assert "Settings" in text, text
    step = "advance()" if status == HELD else "wait()"
    assert text.index("Passage-one.") < text.index(step), text
    if status == AUTO:
        g.ev("narration", text="Passage-two.")
        g.menu("finish", ["Stay", "Leave"])
        result, text, _ = call(g.ctx, "wait")
        _check_next_step(result, text)
        assert "Passage-one." not in text and "Passage-two." in text and "Stay" in text, text
        assert "wait(" not in text, text


@pytest.mark.parametrize("wait_first,profile", itertools.product([False, True], ["held", "burst", "paced"]))
def test_story_occurrences_through_reply_boundaries(game, wait_first, profile):
    g = game("journey")
    rng = random.Random(profile + str(wait_first))
    status = HELD if profile == "held" else AUTO
    written, delivered, clicks = [], [], []

    def emit(tag, **extra):
        if profile == "paced":
            time.sleep(.04)
        line = "Passage-{}-{}.".format(tag, len(written))
        written.append(line)
        g.ev("narration", text=line, **extra)

    def read(name="wait", **params):
        if name != "act":
            params.setdefault("timeout", 3)
        else:
            params.setdefault("result_timeout", 5)
        result, text, _ = call(g.ctx, name, params)
        lines = re.findall(r"Passage-\w+-\d+\.", text)
        delivered.extend(lines)
        assert Counter(delivered) == Counter(written[:len(delivered)]), text
        _check_next_step(result, text)
        if lines:
            for marker in ("Note:", "wait(", "advance("):
                if marker in text:
                    assert text.index(marker) > text.rindex(lines[-1]), text
        assert "load succeeded" not in text, text
        if "Clicked" in text or "Chose" in text:
            assert clicks, text
        return text

    def turn(g, command):
        clicks.append(command["nonce"])
        g.ack_choice(command, "Explore")
        for _ in range(rng.randint(1, 4)):
            emit("start")
        g.menu("continue", ["Continue"], status=status)
        g.ev("choice_resolved", id="continue", request_id="continue", label="Continue", resolved_by="auto")
        emit("caption", menu_caption=True, mode="nvl")
        g.ev("auto_skipped", label="Continue")
        g.state.set_pending_request(dict(type="input_request", id="name", prompt="Your name?"))
        g.frame(new=True, status=status)

    g.script["act"] = turn
    g.menu("start", ["Explore", "Stay"], status=status)
    assert "Explore" in read()
    text = read("act", target="1", wait=wait_first)
    for _ in range(3):
        if "Your name?" in text:
            break
        text = read()
    assert "Your name?" in text and len(clicks) == 1, text

    def answer():
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            action = g.state.consume_action("name")
            if action:
                g.ev("input_resolved", request_id="name", input_nonce=action["input_nonce"],
                     success=True, value="Alex", resolved_by="external")
                for _ in range(rng.randint(1, 3)):
                    emit("answer")
                g.menu("end", ["Finish", "Stay"], status=status)
                return
            time.sleep(.02)

    worker = threading.Thread(target=answer)
    worker.start()
    text = read("input_text", text="Alex")
    worker.join(7)
    if "Finish" not in text:
        text = read()
    assert "Finish" in text and delivered == written, (text, delivered, written)
    g.ev("game_resumed", reason="load", restore_id="restore", timeline_serial=1)
    g.ev("load_ready", restore_id="restore", pending_request=None,
         screen_content={}, game_state={}, timeline_serial=1)
    # A delayed row from the same timeline must still be read once.
    g.seq += 1
    late_seq = g.seq
    g.ev("notification", text="Restored.", timeline_serial=1)
    emit("late", _source_seq=late_seq, timeline_serial=1)
    emit("restored", timeline_serial=1)
    g.frame(status=status, new=True, timeline_serial=1)
    read(timeout=1)
    assert delivered == written
