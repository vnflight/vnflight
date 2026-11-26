"""A text prompt on a screen with its own buttons keeps those buttons visible and numbered."""
import copy

from vnflight.format import build_state_data, format_state_text


def raw():
    rows = [
        dict(id="name_input:Random name", display_label="Random name", type="other", source="button",
             screen="name_input", index=1, action_names=["Function"], action_strs=["Function(randomize)"]),
        dict(id="name_input:Female", display_label="Female", type="other", source="button",
             screen="name_input", index=2, action_names=["SetVariable"], action_strs=["SetVariable('g','f')"]),
    ]
    buttons = [dict(id=r["id"], label=r["display_label"], screen=r["screen"], index=r["index"],
                    actions=r["action_names"], is_disabled=False) for r in rows]
    return dict(status="waiting_for_input", context={"context": "in_game"},
                pending_request=dict(type="input_request", id="in1", prompt="What is your name?", default="Alex"),
                game_state=dict(interactions=rows, screen_buttons=buttons))


def test_brief_state_keeps_the_buttons_beside_an_input():
    data = build_state_data(raw())
    brief = format_state_text(copy.deepcopy(data), verbose=False)
    for rendered in (brief,):
        text = "\n".join(str(value) for value in rendered.values() if isinstance(value, str))
        # Shown with a number that act accepts, not merely mentioned.
        assert "1: Random name" in text and "2: Female" in text, rendered
