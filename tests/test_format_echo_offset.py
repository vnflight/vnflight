"""Cross-output contracts: preserve story occurrences and one numbering table."""

import re

import pytest
from hypothesis import given, settings, strategies as st

from vnflight.format import (
    _build_pending, build_wait_data, format_event, format_pending_text,
    format_wait_text,
)


@given(st.lists(st.sampled_from(["Door opens.", "Wait.", "No."]), min_size=1, max_size=20))
@settings(max_examples=60, deadline=None)
def test_sequenced_story_keeps_repetitions_without_screen_echo(lines):
    events = [{"type": "narration", "text": line, "_seq": n + 1}
              for n, line in enumerate(lines)]
    data = build_wait_data(events)
    data["_screen_texts"] = list(dict.fromkeys(lines)) + ["Journal heading"]
    # The echo is its own screen; a screen with other rows keeps them all.
    data["_screen_text_owners"] = ["echo"] * len(set(lines)) + ["journal"]
    out = format_wait_text(data)
    assert out["text"].splitlines() == lines
    assert out["screen_text"] == "Journal heading"
    assert [s["text"] for s in out["_story_render_sections"]
            if s["channel"] == "text"] == lines


@pytest.mark.parametrize("fmt", ["text", "quiet"])
@pytest.mark.parametrize("identity", [{}, {"_seq": 41}, {"_source_seq": 41}])
def test_screen_echo_filter_does_not_depend_on_story_identity(fmt, identity):
    data = build_wait_data([{"type": "narration", "text": "Door opens.", **identity}])
    data["_screen_texts"] = ["Door opens.", "Journal heading"]
    data["_screen_text_owners"] = ["echo", "journal"]
    out = format_wait_text(data, fmt)
    assert out["text"] == "Door opens."
    assert out["screen_text"] == "Journal heading"


def _numbers(text):
    return [(int(n), label) for n, label in re.findall(r"^\s*(\d+): ([^\n]+)$", text, re.M)]


@given(st.lists(st.sampled_from(["enabled", "disabled", "caption"]), min_size=1, max_size=15), st.booleans())
@settings(max_examples=80, deadline=None)
def test_transcript_and_live_pending_share_numbers(kinds, enabled_choices_only):
    rows = [{"label": "Row " + str(n), "is_caption": kind == "caption",
             "is_disabled": kind == "disabled"} for n, kind in enumerate(kinds)]
    choices = [row for row, kind in zip(rows, kinds) if kind == "enabled"] if enabled_choices_only else rows
    event = {"type": "choice_request", "id": "menu", "choices": choices,
             "full_items": rows, "interactions": [
                 {"type": "other", "source": "button", "display_label": "Inspect cart",
                  "screen": "hud", "action_names": ["Function"]}]}
    expected = [(n + 1, row["label"]) for n, row in enumerate(
        row for row, kind in zip(rows, kinds) if kind == "enabled")]
    expected.append((len(expected) + 1, "Inspect cart"))
    transcript = format_event(event, colour=False, verbose=False)
    live = format_pending_text(_build_pending(event))
    assert _numbers(live) == expected
    assert _numbers(transcript) == expected


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_prompt_delta_is_shown_by_the_page_only_for_its_own_screen(fmt):
    data = build_wait_data([
        {"type": "narration", "text": "Blue", "_seq": 10},
        {"type": "screen_text", "screens": ["other"], "texts": ["Blue"], "_seq": 11},
        {"type": "screen_text", "screens": ["panel"], "texts": ["Blue"], "_seq": 12},
    ])
    data.update(_screen_texts=["Heading", "Blue"], _screen_text_owners=["panel", "panel"])
    out = format_wait_text(data, fmt=fmt)
    if fmt == "json":
        assert [row["text"] for row in out["story"]] == ["Blue", "Blue"]
        assert out["screen_text"] == ["Heading", "Blue"]
    else:
        assert out["text"].splitlines() == ["Blue", "Blue"]
        assert out["screen_text"] == "Heading\nBlue"
    assert len(data["story"]) == 3
