"""A settled act whose reply shows nothing to act on says what to call next,
as a menu choice's story hand-back does. A reply with controls is a screen
the agent acts on and gets no such note.

Game text is invented.
"""
from vnflight import handlers
from vnflight.act_settle import act_story_handback_hint


def _with_rows(text, rows):
    """A reply that shows button rows (a title, a week menu, a HUD)."""
    return {"ok": True, "transaction_state": "settled", "text": text,
            "buttons": "--- NAVIGATION ---\n  " + "  |  ".join(rows),
            "controls": [{"label": label, "disabled": False} for label in rows],
            "_data": {"buttons": [{"label": label, "screen": "main_menu"} for label in rows]}}


def test_a_reply_with_nothing_to_act_on_says_to_wait():
    """The game's own load prompt: "Yes" closed it and nothing is shown."""
    result = {"ok": True, "transaction_state": "settled", "text": "Clicked Yes", "_data": {}}
    handlers._note_story_left_open(result)
    assert act_story_handback_hint() in result["warning"]


def test_a_screen_of_buttons_is_something_to_act_on():
    """A title after Return, a week menu, a HUD after its Jump: no note, and
    a wait() there would only return the same screen."""
    for result in (_with_rows("Clicked Return", ["Start game", "Load game", "Quit"]),
                   _with_rows("Week 2", ["Skills", "Mood", "Classes"]),
                   _with_rows("Jumped away.", ["Stats", "Jumper"])):
        handlers._note_story_left_open(result)
        assert "warning" not in result and "story_continues" not in result, result


def test_rendered_buttons_count_without_structured_rows():
    result = {"ok": True, "transaction_state": "settled", "text": "Clicked Return", "_data": {},
              "buttons": "--- NAVIGATION ---\n  Start game  |  Quit"}
    handlers._note_story_left_open(result)
    assert "warning" not in result


def test_an_act_not_yet_settled_keeps_its_own_guidance():
    """A running or unconfirmed act is guided by its receipt, later."""
    for state in ("accepted", "applied", "acceptance_unknown"):
        result = {"ok": True, "transaction": {"transaction_state": state}, "text": "", "_data": {}}
        handlers._note_story_left_open(result)
        assert "warning" not in result and "story_continues" not in result


def test_a_held_line_points_at_advance():
    result = {"ok": True, "transaction_state": "settled", "text": "One line.",
              "_data": {"playback_status": {"line_awaits_click": True, "auto_advance_requested": False}}}
    result["playback_status"] = result["_data"]["playback_status"]
    handlers._note_story_left_open(result)
    assert handlers._advance_hint() in result.get("warning", ""), result


def test_a_reply_with_its_own_guidance_is_left_alone():
    guided = {"ok": True, "transaction_state": "settled", "text": "Clicked Yes", "_data": {},
              "warning": "The action ran; more story may still follow. Call wait() to read it."}
    handlers._note_story_left_open(guided)
    assert guided["warning"].count("wait()") == 1


def test_a_load_button_enters_the_story_like_start():
    """The Yes of the game's load prompt runs a load: the act reads the
    loaded story (and its load notice) as Start's reads the opening."""
    yes = {"resolved_as": "button", "label": "Yes", "action_names": ["FileLoad"]}
    assert handlers._button_runs_start_action(yes, None, actions=handlers._STORY_ENTRY_ACTIONS)
    assert not handlers._button_runs_start_action(yes, None)  # still not Start()
    close = {"resolved_as": "button", "label": "Close", "action_names": ["Hide"]}
    assert not handlers._button_runs_start_action(close, None, actions=handlers._STORY_ENTRY_ACTIONS)


def test_an_unobserved_click_reads_as_ran_not_failed():
    """A click whose result the shim could not observe ran: the reply says
    so, warns against repeating it and points to the story (wait), the same
    verdict on every lookup of that receipt."""
    from vnflight.action_outcome import action_outcome
    from vnflight.format import tool_ref
    receipt = {"action_nonce": "n1", "transaction_state": "failed", "reason": "click_render_unconfirmed",
               "execution_applied": True, "click_executed": True, "observation_unconfirmed": True,
               "retry_safe": False, "resolved_as": "button",
               "error": "The click ran, but its result was not observed directly. Do not repeat "
                        "it; read the story that follows."}
    result = {"ok": True, "action_nonce": "n1"}
    handlers._apply_transaction_to_output(result, dict(receipt))
    assert action_outcome(result) == "unconfirmed" and result["retry_safe"] is False
    text = handlers.render_tool_result_text(result)
    assert "ran" in text and "Do not repeat" in text and tool_ref("wait") in text, text
    assert "failed" not in text.lower(), text

