"""Lines that only repeat what the agent was just shown are shown once.

Owner idea (Nov 6 2026), default on, display only:
* a game that has the player character speak the picked option;
* a game that re-shows the last line as the menu's caption (Slay the
  Princess, confirmed in a recorded run).
Short lines, other speakers' answers and vnflight's own rows are never
treated as echoes (from an adversarial review). Game text here is invented.
"""
import pytest

from vnflight.handlers import render_tool_result_text
from vnflight.presentation import dedupe_echoed_lines

MENU = "--- CHOICE REQUIRED ---\n  1: Open the door.\n  2: Wait."


@pytest.fixture(autouse=True)
def _spoken_choice_rule_on(monkeypatch):
    # The spoken-choice rule is off by default (it confirms the choice); these
    # tests exercise it, so they turn it on. The default has its own test.
    monkeypatch.setenv("VNFLIGHT_DEDUPE_SPOKEN_CHOICE", "1")


def test_by_default_the_spoken_choice_stays_and_the_caption_goes(monkeypatch):
    monkeypatch.delenv("VNFLIGHT_DEDUPE_SPOKEN_CHOICE")
    text = "[You] Okay, let's go.\n" + CAPTION + "\n" + CAPTION
    out = dedupe_echoed_lines(text, selected_label="Okay, let's go.", at_choice=True)
    assert out == "[You] Okay, let's go.\n" + CAPTION
CAPTION = "[Narrator] You're here for a reason, remember."



def test_the_spoken_choice_is_dropped_from_the_top_of_the_story():
    text = "[You] Okay. Make me forget.\n[Voice] You won't."
    out = dedupe_echoed_lines(text, selected_label="• ''Okay. Make me forget.''")
    assert out == "[Voice] You won't."


@pytest.mark.parametrize("label,line", [
    ("(Explore) “What is this place?”", "[You] What is this place?"),
    ("I shake her hand. “I’m...”", "I shake her hand. “I’m...”"),
])
def test_styling_and_quotes_do_not_hide_an_echo(label, line):
    assert dedupe_echoed_lines(line + "\nShe smiles.", selected_label=label) == "She smiles."


@pytest.mark.parametrize("label,line", [
    ("No.", "[Princess] No."),                         # an answer, not an echo
    ("Hello?", "[Princess] Hello?"),
    ("Kill her.", "(whispering) Kill her."),           # the stage direction stays
    ("Okay then.", "[Notification] Okay then."),       # vnflight's own row
    ("Make me forget.", "[You] make me forget."),      # case counts
    ("Its here now.", "[You] It's here now."),         # an apostrophe counts
])
def test_short_answers_markers_and_near_misses_are_kept(label, line):
    assert dedupe_echoed_lines(line, selected_label=label) == line


def test_only_the_first_line_is_considered():
    text = "She smiles.\n[You] Okay, let's go."
    assert dedupe_echoed_lines(text, selected_label="Okay, let's go.") == text


def test_a_caption_repeating_the_last_line_is_dropped_at_a_choice():
    text = CAPTION + "\n\nNote: You can skip seen dialogue.\n\n" + CAPTION
    out = dedupe_echoed_lines(text, at_choice=True)
    assert out == CAPTION + "\n\nNote: You can skip seen dialogue."


@pytest.mark.parametrize("text", [
    "[A] Please.\n[A] Please.",                                  # a short refrain
    "[P] ...\n[P] ...",
    "(only option, taken automatically: Go on.)\n(only option, taken automatically: Go on.)",
    "[Notification] +1 trust with the guard\n[Notification] +1 trust with the guard",
    CAPTION + "\nOne.\nTwo.\nThree.\n" + CAPTION,                 # too far apart
])
def test_repeats_that_are_not_a_caption_are_kept(text):
    assert dedupe_echoed_lines(text, at_choice=True) == text


def test_nothing_is_dropped_without_a_choice():
    text = CAPTION + "\n" + CAPTION
    assert dedupe_echoed_lines(text) == text


def test_paragraph_breaks_elsewhere_are_kept():
    text = "One.\n\n\nTwo.\n" + CAPTION + "\n" + CAPTION
    assert dedupe_echoed_lines(text, at_choice=True) == "One.\n\n\nTwo.\n" + CAPTION


def test_the_switch_turns_it_off(monkeypatch):
    monkeypatch.setenv("VNFLIGHT_DEDUPE_ECHOES", "0")
    text = "[You] Okay, let's go.\n" + CAPTION + "\n" + CAPTION
    assert dedupe_echoed_lines(text, selected_label="Okay, let's go.", at_choice=True) == text


@pytest.mark.parametrize("off,kept_choice,kept_caption", [
    ("VNFLIGHT_DEDUPE_SPOKEN_CHOICE", True, False),
    ("VNFLIGHT_DEDUPE_MENU_CAPTION", False, True),
])
def test_each_rule_has_its_own_switch(monkeypatch, off, kept_choice, kept_caption):
    monkeypatch.setenv(off, "0")
    text = "[You] Okay, let's go.\n" + CAPTION + "\n" + CAPTION
    out = dedupe_echoed_lines(text, selected_label="Okay, let's go.", at_choice=True)
    assert ("[You] Okay, let's go." in out) is kept_choice
    assert (out.count(CAPTION) == 2) is kept_caption


def test_a_reply_identical_to_the_choice_is_the_accepted_trade_off():
    # Text cannot prove who speaks, so another character
    # repeating the chosen phrase is dropped too; owner kept the heuristic
    # (Nov 6 2026), and VNFLIGHT_DEDUPE_SPOKEN_CHOICE=0 turns it off.
    assert dedupe_echoed_lines("[Mara] I trust you.", selected_label="I trust you.") == ""


RAW_MENU = {"type": "choice_request", "choices": ["Open the door.", "Wait."]}


def _act_result(text, label="• Okay, let's go.", raw=RAW_MENU):
    return {"success": True, "text": text, "pending": MENU, "_pending_raw": raw, "presented_number": 2,
            "transaction": {"resolved_as": "choice", "resolved_label": label,
                            "transaction_state": "settled"}}


@pytest.mark.parametrize("raw", [
    None,                                                         # no menu data
    dict(RAW_MENU, _auto_advancing=True),                         # the scene continues
    {"type": "choice_request", "choices": [],
     "full_items": [{"label": "Locked.", "disabled": True}]},     # nothing to pick
])
def test_the_caption_rule_needs_a_menu_to_pick_from_in_the_data(raw):
    # The rule read "CHOICE REQUIRED" in rendered text that
    # carries game-written labels; it now asks the raw pending.
    public = render_tool_result_text(_act_result("She nods.\n" + CAPTION + "\n" + CAPTION, raw=raw))
    assert public.count(CAPTION) == 2


def test_an_act_result_shows_the_choice_once_and_the_caption_once():
    public = render_tool_result_text(_act_result(
        "[You] Okay, let's go.\nShe nods.\n" + CAPTION + "\n" + CAPTION))
    assert public.startswith("Selected 2: • Okay, let's go.")
    assert public.count("Okay, let's go.") == 1
    assert public.count(CAPTION) == 1
    assert "She nods." in public and "1: Open the door." in public


def test_an_echo_that_was_the_whole_story_leaves_no_gap_before_the_menu():
    # The story-sections path appended an empty block.
    result = _act_result("")
    result["_story_render_sections"] = [{"channel": "text", "text": "[You] Okay, let's go."}]
    public = render_tool_result_text(result)
    assert "\n\n\n" not in public and "--- CHOICE REQUIRED ---" in public


def test_the_switch_restores_every_line_in_the_result(monkeypatch):
    monkeypatch.setenv("VNFLIGHT_DEDUPE_ECHOES", "off")
    public = render_tool_result_text(_act_result("[You] Okay, let's go.\n" + CAPTION + "\n" + CAPTION))
    assert "[You] Okay, let's go." in public and public.count(CAPTION) == 2
