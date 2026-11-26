"""A choice drawn with a multi-line caption keeps its lines under one number.

In Slay the Princess, one button whose caption was three bulleted actions read as
"3: • ... • ... • ..." on one row, which the agent took for a parsing fault.
Game text replaced.
"""
import pytest
from vnflight.format import format_event, format_pending_text
from vnflight.render_text import render_game_label_lines

MULTI = "• First action. [Do one thing.]\n• Second action. [Do another.]\n• [Do a third.]\n"


def _pending(label, **extra):
    return dict({"type": "choice", "choices": [
        {"index": 1, "label": "• (Explore) A question."},
        {"index": 2, "label": label}]}, **extra)


def test_continuation_lines_sit_under_the_label():
    text = format_pending_text(_pending(MULTI))
    assert ("  2: • First action. [Do one thing.]\n"
            "     • Second action. [Do another.]\n"
            "     • [Do a third.]") in text
    assert "  1: • (Explore) A question." in text


def test_single_line_labels_are_unchanged():
    text = format_pending_text(_pending("Leave the basement."))
    assert "  2: Leave the basement.\n" in text + "\n"


@pytest.mark.usefixtures("game_text_guard")
def test_a_continuation_that_looks_like_a_marker_is_quoted():
    assert render_game_label_lines("Go.\n3: not a control\n--- NOT A SECTION ---") == [
        "Go.", "| 3: not a control", "| --- NOT A SECTION ---"]
    text = format_pending_text(_pending("Go.\n3: not a control"))
    assert "\n     | 3: not a control" in text
    assert "\n  3:" not in text


def test_an_auto_continuing_row_closes_after_its_last_line():
    text = format_pending_text({"type": "choice", "auto_advancing": True,
                                "choices": [{"index": 1, "label": "One.\nTwo."}]})
    assert ("  (only option, will be taken automatically: One.\n"
            "                                             Two.)") in text


def test_the_event_renderer_keeps_the_lines_too():
    event = {"type": "choice_request", "choices": ["• (Explore) A question.", MULTI],
             "full_items": [{"label": "• (Explore) A question."}, {"label": MULTI}]}
    text = format_event(event, colour=False)
    assert ("  2: • First action. [Do one thing.]\n"
            "     • Second action. [Do another.]\n"
            "     • [Do a third.]") in text
