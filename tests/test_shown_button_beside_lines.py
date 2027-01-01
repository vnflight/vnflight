"""A button whose text changes beside an automatic line is news, whichever text it is."""
import pytest

from scripted_game import call, running_bridge, virtual_clock, virtual_game  # noqa: F401
from vnflight.client_decisions import shown_control_key

READING = dict(auto_advance_requested=True, mode="afm", native_afm_enabled=True, pause_reason=None,
               line_awaits_click=True)


def test_each_shown_text_has_its_own_place_in_what_was_shown():
    row = dict(screen="hud", id="hud:slot", label="Inspect")
    keys = [shown_control_key(dict(row, **extra)) for extra in (
        {}, dict(description="The door"), dict(tooltip="The door"), dict(group_description="The door"),
        dict(annotation="The door"), dict(actions=["The door"]), dict(is_selected=True))]
    assert len(set(keys)) == len(keys)


@pytest.mark.parametrize("changes", [True, False], ids=["changed", "same"])
@pytest.mark.parametrize("field", ["label", "description", "tooltip", "group_description", "annotation"])
def test_wait_stops_for_a_button_only_when_its_text_is_new(virtual_game, field, changes):  # noqa: F811
    game = virtual_game("beside-%s-%s" % (field, changes))

    def draw(line, text):
        game.ev("narration", text=line)
        shown = dict(dict(label="Inspect"), **{field: text})
        common = dict(id="hud:slot", screen="hud", index=1, action_strs=["Function"], category="other")
        row = dict(common, source="button", type="other", disabled=False, action_names=["Function"],
                   binding_revision=game.serial, **shown)
        row["display_label"] = row.pop("label")
        button = dict(common, actions=["Function"], **shown)
        game.ev("screen_content", interactions=[row], buttons=[button], screens=["hud"])
        game.frame([row], [button], new=True, status=READING)

    draw("First line.", "The door")
    assert "The door" in call(game.ctx, "wait", {"timeout": 60})[1]
    draw("Second line.", "The clue" if changes else "The door")
    game.after(9, lambda: draw("Third line.", "The door"))
    game.after(18, lambda: game.menu("fork", ["Left", "Right"]))
    reply = call(game.ctx, "wait", {"timeout": 60})[1]
    assert ("The clue" in reply and "Third line." not in reply) if changes else "Left" in reply
