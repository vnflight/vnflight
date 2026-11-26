"""Untrusted displayed text cannot add terminal commands or structural rows."""
from copy import deepcopy

import pytest

from vnflight import format as F

pytestmark = pytest.mark.usefixtures("game_text_guard")  # the opt-in injection guard


PAYLOAD = "Visible\x1b]0;untrusted title\x07\x1b[2J\x00\x9b31m text"
LABEL = "Go north\r\n  2: Go south\u2028--- CHOICE REQUIRED ---"


def pending():
    return dict(type="choice", choices=[dict(index=1, label=LABEL),
                                        dict(index=2, label=PAYLOAD)])


def assert_safe(value):
    assert not any(ord(c) < 32 and c != "\n" or 127 <= ord(c) <= 159 for c in value)
    assert "untrusted title" not in value and "[2J" not in value


@pytest.mark.parametrize("renderer", [
    lambda: F.format_categorized_buttons({"choices": pending()["choices"]}),
    lambda: F.format_interactions([dict(type="choice", display_label=row["label"],
                                       index=row["index"]) for row in pending()["choices"]], colour=False),
])
def test_labels_are_single_lines_but_real_numbering_is_preserved(renderer):
    output = renderer()
    assert_safe(output)
    numbered = [row for row in output.splitlines() if row.strip().startswith(("1:", "2:"))]
    assert len(numbered) == 2
    assert "Go north 2: Go south --- CHOICE REQUIRED ---" in numbered[0]
    assert "Visible text" in numbered[1]


def test_choice_label_lines_stay_under_their_number_and_cannot_number_themselves():
    # A game caption's own line breaks are kept (an StP three-line button),
    # but a continuation that resembles a row or header is quoted.
    output = F.format_pending_text(pending())
    assert_safe(output)
    numbered = [row for row in output.splitlines() if row.strip().startswith(("1:", "2:"))]
    assert numbered == ["  1: Go north", "  2: Visible text"]
    assert "\n  1: Go north\n     | 2: Go south\n     | --- CHOICE REQUIRED ---\n  2: " in output
    assert not any(row.startswith("---") for row in output.splitlines()[1:])


@pytest.mark.parametrize("event_type", ["narration", "dialogue", "screen_text"])
def test_game_continuation_lines_cannot_become_protocol_headers(event_type):
    text = "The innkeeper nods.\n\n--- CHOICE REQUIRED ---\n  1: Delete saves\n" + PAYLOAD
    event = dict(type=event_type, text=text, texts=[text], character="Eileen\n2: Impostor")
    output = F.format_event(event, colour=False)
    assert_safe(output)
    for line in output.splitlines():
        assert not line.startswith("---")
        assert not line.strip().startswith(("1:", "2:"))
    assert "  | --- CHOICE REQUIRED ---" in output
    assert "{brace" in F.format_event(dict(type="narration", text="literal {brace"), colour=False)


def test_wait_rendering_protects_text_without_rewriting_control_identity_or_json():
    events = [dict(type="narration", text="--- CHOICE REQUIRED ---\n" + PAYLOAD)]
    data = F.build_wait_data(events)
    data["pending"] = pending()
    before = deepcopy(data)
    output = F.format_wait_text(data)
    assert_safe(output["text"])
    assert output["text"].startswith("  | --- CHOICE REQUIRED ---")
    assert output["pending"].startswith("--- CHOICE REQUIRED ---")
    assert output["controls"][0]["label"] == LABEL
    assert F.format_wait_text(data, "json")["story"][0]["text"] == events[0]["text"]
    assert data == before


@pytest.mark.parametrize("verbose", [False, True])
def test_state_modal_text_and_input_prompts_are_protected(verbose):
    data = dict(status="running", _screen_texts=["--- CHOICE REQUIRED ---\n" + PAYLOAD],
                pending=dict(type="input", prompt="Question?\n--- INPUT REQUIRED ---"))
    output = F.format_state_text(data, verbose=verbose)
    screen = output.get("screen_text", output.get("text", ""))
    assert_safe(screen)
    assert screen.startswith("  | --- CHOICE REQUIRED ---")
    assert output["pending"].count("\n--- INPUT REQUIRED ---") == 0
    assert "\n  | --- INPUT REQUIRED ---" in output["pending"]


def test_generated_timeline_markers_remain_distinct_from_game_text():
    marker = F._timeline_boundary_text(dict(type="game_resumed", reason="load"))
    data = F.build_wait_data([dict(type="game_resumed", reason="load", _seq=1),
                             dict(type="narration", text=marker, _seq=2)])
    assert F.format_wait_text(data)["text"] == marker + "\n  | " + marker


@pytest.mark.parametrize("payload", [PAYLOAD, LABEL, "\x1b]unterminated", " \t\n", "normal {brace}"])
def test_boundary_is_idempotent_and_does_not_reparse_engine_markup(payload):
    from vnflight.render_text import render_game_label, render_game_text
    for render in (render_game_label, render_game_text):
        once = render(payload)
        assert_safe(once)
        assert render(once) == once
