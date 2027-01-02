"""A call whose story is still on its way brings it, instead of asking for a wait.

The shapes come from played games: a choice that opens a video, advance()
with a line still unread, and a click that leads to the title's buttons.
"""
from types import SimpleNamespace as NS

import pytest

from format_helpers import patch_text_interface
from vnflight import handlers

from scripted_game import AUTO, call, running_bridge, virtual_clock, virtual_game  # noqa: F401

VIDEO = dict(AUTO, video_playing=True)
READING = dict(AUTO, line_awaits_click=True)


def _play_video(g, seconds, line, serial_gap=3.4):
    """A called screen with only a video, then the next line."""
    g.frame(new=True, status=VIDEO, modal_screens=["movie_player"], awaited_screens=["movie_player"],
            overlay_active=True, modal_texts_by_screen={"movie_player": []})
    g.after(seconds, lambda: g.frame(new=True, status=AUTO))
    g.after(seconds + serial_gap, lambda: (g.ev("narration", text=line), g.menu("next", ["Stay", "Go"])))


@pytest.mark.parametrize("seconds", [2, 5, 10, 14, 15, 16, 17, 18, 20, 40, 90])
def test_a_choice_that_opens_a_video_returns_the_story_after_it(virtual_game, seconds):  # noqa: F811
    g = virtual_game("video")
    g.menu("who", ["Renata", "Dimitri"])
    assert "Dimitri" in call(g.ctx, "state")[1]

    def act(g, command):
        g.ack_choice(command, "Dimitri")
        g.frame(new=True)
        g.after(3.5, lambda: _play_video(g, seconds, "Hey!"))
    g.script["act"] = act
    _, text, took = call(g.ctx, "act", {"target": 2})
    assert "Hey!" in text and "1: Stay" in text, text
    assert "Nothing new" not in text and "call wait" not in text, text
    assert took < seconds + 15


@pytest.mark.parametrize("fade", [0, 3, 8, 14])
def test_a_click_followed_by_a_long_fade_returns_its_first_line(virtual_game, fade):  # noqa: F811
    g = virtual_game("fade")
    button = dict(id="b1", label="Candle", screen="room", source="button", actions=["Return"],
                  action_strs=["Return"], index=1, category="other")
    row = dict(id="b1", display_label="Candle", source="button", type="other", screen="room", category="other",
               index=1, action_names=["Return"], action_strs=["Return"], disabled=False)
    g.ev("screen_content", screens=["room"], texts=[], buttons=[button], interactions=[row])
    g.frame([row], [button], new=True)
    assert "Candle" in call(g.ctx, "state")[1]

    def act(g, command):
        for pending in (True, False):
            g.ev("command_result", command="act", nonce=command["nonce"], success=True, execution_pending=pending,
                 resolved_as="button", interaction_type="other", label="Candle", click_executed=not pending)
        g.ev("screen_content", screens=[], texts=[], buttons=[], interactions=[])
        g.frame(new=True)
        g.after(fade, lambda: (g.ev("narration", text="You wake up."), g.menu("next", ["Stay", "Go"])))
    g.script["act"] = act
    _, text, _ = call(g.ctx, "act", {"target": 1})
    assert "You wake up." in text and "1: Stay" in text and "Nothing new" not in text, text


def test_wait_reads_on_through_a_video(virtual_game):  # noqa: F811
    g = virtual_game("waitvideo")
    g.ev("narration", text="The lights go out.")
    _play_video(g, 60, "Act One.")
    _, text, _ = call(g.ctx, "wait")
    assert "The lights go out." in text and "Act One." in text and "1: Stay" in text, text


def test_a_video_that_never_ends_is_still_bounded(virtual_game):  # noqa: F811
    g = virtual_game("endless")
    g.frame(new=True, status=VIDEO)
    _, text, took = call(g.ctx, "wait")
    assert "A video is playing; call wait() to continue." in text, text
    assert took <= 240
    _, text, took = call(g.ctx, "wait", {"timeout": 30})
    assert took <= 31, took


@pytest.mark.parametrize("name,setting", [("act", "timeout"), ("act", "result_timeout"), ("wait", "timeout")])
@pytest.mark.parametrize("timeout", [5.25, 5.5, 6.1, 7.5, 10, 17, 20, 23])
def test_asking_about_a_video_stays_within_the_call(
        virtual_game, monkeypatch, timeout, name, setting):  # noqa: F811
    g = virtual_game("limit")
    started, read = g.clock.monotonic(), g.client.game_state

    def slow(*, timeout=2):
        if g.clock.monotonic() - started >= 5:
            g.clock.sleep(min(timeout, 0.9))
        return read(timeout=timeout)
    monkeypatch.setattr(g.client, "game_state", slow)
    buttons, rows = _rows("room", ["Candle"], "other")
    g.ev("screen_content", screens=["room"], texts=[], buttons=buttons, interactions=rows)
    g.frame(rows, buttons, new=True)
    assert "Candle" in call(g.ctx, "state")[1]

    def act(g, command):
        for pending in (True, False):
            g.ev("command_result", command="act", nonce=command["nonce"], success=True,
                 execution_pending=pending, resolved_as="button", interaction_type="other",
                 label="Candle", click_executed=not pending)
        g.frame(new=True, status=VIDEO)
    g.script["act"] = act
    if name == "wait":
        g.frame(new=True, status=VIDEO)
    limit = dict(target=1) if name == "act" else dict(_response_deadline=g.clock.monotonic() + timeout)
    took = call(g.ctx, name, dict(limit, **{setting: timeout}))[2]
    assert took < timeout + 0.3, took


@pytest.mark.parametrize("extra", [
    dict(modal_texts_by_screen={"letter": ["Dear Ada,"]}),
    dict(interactions=[dict(id="a", display_label="Leave", source="button", type="other", screen="map",
                            category="other", index=1, disabled=False)]),
])
def test_a_looping_video_behind_something_to_read_or_click_is_scenery(virtual_game, extra):  # noqa: F811
    g = virtual_game("scenery")
    g.frame(new=True, status=VIDEO, **extra)
    _, _, took = call(g.ctx, "wait")
    assert took < 30, took


def test_advance_past_an_unread_line_returns_both_lines(virtual_game):  # noqa: F811
    g = virtual_game("unread")
    g.ev("narration", text="Still unread.")
    g.frame(new=True)

    def advance(g, command):
        g.ev("command_result", command="advance", nonce=command["nonce"], success=True, execution_applied=True)
        g.after(0.5, lambda: (g.ev("narration", text="The line after it."), g.menu("fork", ["Left", "Right"])))
    g.script["advance"] = advance
    result, text, _ = call(g.ctx, "advance")
    assert result.get("success"), result
    assert text.index("Still unread.") < text.index("The line after it.") < text.index("1: Left"), text
    assert "waiting to be delivered" not in text and "Call wait" not in text, text


def _rows(screen, labels, category):
    return ([dict(id="%s:%d" % (screen, n), label=label, screen=screen, source="button", actions=["Return"],
                  action_strs=["Return"], index=n, category=category) for n, label in enumerate(labels, 1)],
            [dict(id="%s:%d" % (screen, n), display_label=label, screen=screen, source="button",
                  type="nav" if category == "navigation" else category, category=category, index=n,
                  action_names=["Return"], action_strs=["Return"], disabled=False)
             for n, label in enumerate(labels, 1)])


def _click(g, after, **options):
    buttons, rows = _rows("room", ["Candle"], "other")
    g.ev("screen_content", screens=["room"], texts=[], buttons=buttons, interactions=rows)
    g.frame(rows, buttons, new=True)
    assert "Candle" in call(g.ctx, "state")[1]

    def act(g, command):
        for pending in (True, False):
            g.ev("command_result", command="act", nonce=command["nonce"], success=True, execution_pending=pending,
                 resolved_as="button", interaction_type="other", label="Candle", click_executed=not pending)
        after()
    g.script["act"] = act
    return call(g.ctx, "act", dict(options, target=1))[1]


@pytest.mark.parametrize("fade", [0, 3, 8, 14])
def test_a_quick_menu_beside_the_fade_is_not_an_answer(virtual_game, fade):  # noqa: F811
    g = virtual_game("quick")
    buttons, rows = _rows("quick_menu", ["Save", "Load", "Prefs"], "navigation")

    def after():
        g.ev("screen_content", screens=["quick_menu"], texts=[], buttons=buttons, interactions=rows)
        g.frame(rows, buttons, new=True)
        g.after(fade, lambda: (g.ev("narration", text="You wake up."), g.menu("next", ["Stay", "Go"])))
    text = _click(g, after)
    assert "You wake up." in text and "1: Stay" in text and "Nothing new" not in text, text


@pytest.mark.parametrize("video", [False, True])
@pytest.mark.parametrize("screen", ["menu", "quick_menu", "route"])
def test_a_question_on_a_screen_of_any_name_is_returned(virtual_game, screen, video):  # noqa: F811
    g = virtual_game("question")
    buttons, rows = _rows(screen, ["East", "West"], "navigation")
    for row in rows:
        row["type"] = "choice"

    def after():
        asked = dict(modal_screens=[screen], awaited_screens=[screen], overlay_active=True,
                     modal_texts_by_screen={screen: []})
        g.ev("screen_content", screens=[screen], texts=[], buttons=buttons, interactions=rows, **asked)
        g.frame(rows, buttons, new=True, status=VIDEO if video else AUTO, **asked)
    text = _click(g, after, timeout=20)
    assert "East" in text and "West" in text, text
    assert "Nothing new" not in text and "unread story" not in text, text


@pytest.mark.parametrize("fade", [0, 1, 4, 10])
def test_a_menu_that_appears_late_is_not_called_nothing_new(virtual_game, fade):  # noqa: F811
    g = virtual_game("title")
    buttons, rows = _rows("main_menu", ["Start", "Load", "Options"], "navigation")

    def after():
        g.ev("screen_content", screens=[], texts=[], buttons=[], interactions=[])
        g.frame(new=True)
        g.after(fade, lambda: (
            g.ev("screen_content", screens=["main_menu"], texts=[], buttons=buttons, interactions=rows),
            g.frame(rows, buttons, new=True)))
    text = _click(g, after)
    assert "Start" in text and "Nothing new" not in text, text


@pytest.mark.parametrize("story,status,expected", [
    (True, READING, "No choice yet; call wait() to continue."),
    (True, AUTO, "The action ran."), (False, READING, "The action ran."),
])
def test_buttons_beside_a_running_line_are_not_the_next_choice(monkeypatch, story, status, expected):
    patch_text_interface(monkeypatch, ["mcp"])
    row = dict(id="hud:1", label="Phone", display_label="Phone", screen="hud", source="button", category="other",
               type="other", index=1, disabled=False)
    result = dict(
        transaction=dict(action_nonce="a", transaction_state="applied", pending=True), buttons="1: Phone",
        warning='The game is still working, call wait(action_nonce="a") to continue.',
        _data=dict(buttons=[row], playback_status=dict(status)), playback_status=dict(status))
    if story:
        result["text"] = result["_data"]["new_dialogue"] = "He waves."
    handlers._plain_settling_continuation(
        NS(client=NS(_active_action_nonces=["a"])), {}, result)
    assert result["warning"].startswith(expected), result


def test_a_click_into_an_endless_video_ends_at_the_cap_without_spinning(virtual_game, monkeypatch):  # noqa: F811
    from vnflight import act_settle_handlers
    g = virtual_game("loop")
    waits, real = [], act_settle_handlers.handle_wait
    monkeypatch.setattr(act_settle_handlers, "handle_wait", lambda *a: waits.append(1) or real(*a))

    def after():
        g.ev("screen_content", screens=[], texts=[], buttons=[], interactions=[])
        g.frame(new=True, status=VIDEO)
    text = _click(g, after)
    assert "call wait() to continue" in text, text
    assert len(waits) < 8, len(waits)


@pytest.mark.parametrize("delay", [0, 3, 8])
def test_a_button_that_closes_a_menu_is_not_reported_as_a_choice(virtual_game, delay):  # noqa: F811
    # Inventory beside a road menu: the menu left and the bag came up slowly.
    g = virtual_game("bag")
    buttons, rows = _rows("hud", ["Inventory"], "other")
    g.menu("road", ["Ford the river", "Turn back"], extra_inter=rows, extra_btn=buttons)
    assert "Inventory" in call(g.ctx, "state")[1]

    def bag():
        buttons, rows = _rows("bag", ["Rope", "Close"], "other")
        g.ev("screen_content", screens=["bag"], texts=["Your bag"], buttons=buttons, interactions=rows)
        g.frame(rows, buttons, new=True, modal_screens=["bag"], awaited_screens=["bag"])

    def act(g, command):
        for pending in (True, False):
            g.ev("command_result", command="act", nonce=command["nonce"], success=True, execution_pending=pending,
                 resolved_as="button", interaction_type="other", label="Inventory", click_executed=not pending)
        g.ev("choice_withdrawn", request_id="road")
        g.after(delay, bag)
    g.script["act"] = act
    _, text, _ = call(g.ctx, "act", {"target": "Inventory"})
    assert "choice was taken" not in text, text
    if delay < 5:
        assert "1: Rope" in text and "not up yet" not in text, text
    else:
        assert "The menu closed, but the next screen is not up yet. Call state() to see it." in text, text
        g.clock.sleep(delay)
        assert "1: Rope" in call(g.ctx, "state")[1]
