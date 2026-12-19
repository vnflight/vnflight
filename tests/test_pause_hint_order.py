"""Pause and timer hints follow the action's result and the story it produced."""
from vnflight.handlers import render_tool_result_text


def test_pause_hint_follows_the_selection_and_story():
    text = render_tool_result_text(dict(
        success=True, resolved_label="Employment", resolved_as="choice", presented_number=2,
        transaction_state="settled",
        text="You are dead.", pending="Game over.",
        pacing_guidance="This pause is held while a game decision or input form is open.",
        timer_guidance="Timer actions: return from the current interaction."))
    order = [text.index(part) for part in (
        "Selected 2: Employment", "You are dead.", "This pause is held", "Timer actions", "Game over.")]
    assert order == sorted(order)
