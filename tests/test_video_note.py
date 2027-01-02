"""A cutscene says that a video plays, not that nothing happened."""
from types import SimpleNamespace as NS

import pytest

from scripted_game import AUTO, HELD, call, running_bridge, virtual_clock, virtual_game  # noqa: F401
from shim_loader import load_shim_functions
from vnflight.action_surface import only_video_playing

NOTE = "A video is playing; call wait() to continue."
VIDEO = dict(AUTO, video_playing=True)


@pytest.mark.parametrize("kind,playing,reported", [
    ("misc", "intro.webm", True), ("pause", "intro.webm", True), (None, "intro.webm", True),
    ("misc", None, False), ("say", "loop.webm", False), ("nvl", "loop.webm", False),
    ("menu", "loop.webm", False), ("input", "loop.webm", False),
])
def test_only_a_video_with_nothing_beside_it_is_reported(kind, playing, reported):
    asked = []
    ns = load_shim_functions("_vnf_video_playing", namespace=dict(renpy=NS(
        exports=NS(current_interact_type=lambda: kind),
        audio=NS(music=NS(get_playing=lambda channel: asked.append(channel) or playing)))))
    assert ns["_vnf_video_playing"]() is reported
    assert set(asked) <= {"movie"}


@pytest.mark.parametrize("playing", [True, False, None])
def test_a_called_screen_can_be_the_video_player(playing):
    ns = load_shim_functions("_vnf_video_playing", namespace=dict(renpy=NS(
        exports=NS(current_interact_type=lambda: "screen"), display=NS(video=NS(playing=lambda: playing)),
        store=NS(main_menu=False), context=lambda: NS(_menu=False))))
    assert ns["_vnf_video_playing"]() is bool(playing)


@pytest.mark.parametrize("main_menu,menu", [(True, True), (True, False), (False, True)])
def test_an_animated_title_or_menu_page_is_not_a_cutscene(main_menu, menu):
    ns = load_shim_functions("_vnf_video_playing", namespace=dict(renpy=NS(
        exports=NS(current_interact_type=lambda: "screen"), display=NS(video=NS(playing=lambda: True)),
        store=NS(main_menu=main_menu), context=lambda: NS(_menu=menu))))
    assert ns["_vnf_video_playing"]() is False


@pytest.mark.parametrize("extra,alone", [
    ({}, True), (dict(interactions=[dict(screen="quick_menu", type="nav")]), True),
    (dict(interactions=[dict(screen="quick_menu", type="nav")], awaited_screens=["quick_menu"]), False),
    (dict(interactions=[dict(screen="quick_menu", type="choice")]), False),
    (dict(interactions=[dict(screen="map", type="info")]), True),
    (dict(interactions=[dict(screen="map", type="nav", disabled=True)]), True),
    (dict(interactions=[dict(screen="preferences", type="nav")]), False),
    (dict(title_showing=True), False), (dict(main_menu=True), False), (dict(timed_choice={"id": 1}), False),
    (dict(choice_request_id="c"), False), (dict(pending={"id": "c"}), False),
    (dict(input_controls=[dict(operations=["set"])]), False), (dict(input_controls=[{}]), True),
    (dict(modal_texts_by_screen={"note": ["Dear"]}), False), (dict(modal_texts_by_screen={"movie": []}), True),
    (dict(playback_status=dict(HELD, video_playing=True)), False), (dict(playback_status=AUTO), False),
])
def test_what_makes_a_video_the_only_thing_to_follow(extra, alone):
    assert only_video_playing(dict(dict(playback_status=VIDEO), **extra)) is alone


def test_an_engine_without_a_movie_channel_reports_no_video():
    def missing(channel):
        raise Exception("Audio channel %r is unknown." % channel)
    ns = load_shim_functions("_vnf_video_playing", namespace=dict(renpy=NS(
        exports=NS(current_interact_type=lambda: "misc"), audio=NS(music=NS(get_playing=missing)))))
    assert ns["_vnf_video_playing"]() is False


def test_wait_and_state_name_the_video_and_stop_when_it_ends(virtual_game):  # noqa: F811
    g = virtual_game("cutscene")
    g.ev("narration", text="Her eyes fell shut.")
    g.frame(new=True, status=AUTO)
    assert "Her eyes fell shut." in call(g.ctx, "wait", {"timeout": 5})[1]
    g.frame(new=True, status=VIDEO)
    _, text, _ = call(g.ctx, "wait")
    assert text.count(NOTE) == 1 and "No new dialogue" not in text, text
    _, text, _ = call(g.ctx, "state")
    assert text.count(NOTE) == 1, text
    # The next line replaces the note.
    g.after(2.0, lambda: (g.ev("narration", text="Act One."), g.frame(new=True, status=HELD)))
    _, text, _ = call(g.ctx, "wait")
    assert "Act One." in text and "video" not in text, text
    assert "video" not in call(g.ctx, "state")[1]


def test_a_pause_that_needs_a_click_says_so_even_with_a_looping_video(virtual_game):  # noqa: F811
    g = virtual_game("loop")
    g.frame(new=True, status=dict(HELD, video_playing=True))
    for tool in ("wait", "state"):
        text = call(g.ctx, tool)[1]
        assert "advance()" in text and "video" not in text, (tool, text)


@pytest.mark.parametrize("fmt", ["text", "quiet", "json"])
@pytest.mark.parametrize("category,answer", [("other", True), ("navigation", False)])
def test_controls_in_front_of_a_looping_video_are_the_answer_not_waiting(virtual_game, fmt, category, answer):  # noqa: F811
    g = virtual_game("fork")
    buttons = [dict(id="fork:%d" % n, label=label, screen="fork", source="button", actions=["Return"],
                    action_strs=["Return"], index=n, category=category)
               for n, label in enumerate(("Left", "Right"), 1)]
    rows = [dict(id=b["id"], display_label=b["label"], source="button", type=category, screen="fork",
                 category=category, index=b["index"], action_names=["Return"], action_strs=["Return"],
                 disabled=False) for b in buttons]
    g.ev("screen_content", screens=["fork"], texts=[], buttons=buttons, interactions=rows)
    g.frame(rows, buttons, new=True, status=VIDEO)
    result, text, _ = call(g.ctx, "state", {"format": fmt})
    assert "Left" in text + str(result), (text, result)
    assert ("video is playing" in text + str(result.get("pacing_guidance"))) is not answer, (text, result)
