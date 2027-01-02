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


def test_only_the_buttons_the_reply_listed_count_as_shown():
    from vnflight.read_handlers import _shown_button_keys
    door = dict(id="a", screen="room", label="Open the door", tooltip="Oak", action_strs=["Function door"])
    lamp = dict(id="b", screen="room", label="Lamp", action_strs=["Function lamp"])
    chest = dict(door, label="Open the chest", action_strs=["Function chest"])
    other = dict(lamp, id="c")
    screen = dict(buttons=[door, lamp])

    def shown(*rows):
        listed = [{k: v for k, v in row.items() if k != "action_strs"} for row in rows]
        return _shown_button_keys(dict(_data=dict(buttons=listed, _interactions=list(rows))), screen)
    for rows in ([door, lamp], [lamp], [chest], [chest, lamp], [dict(door, action_strs=["Jump"])],
                 [dict(door, tooltip="Iron")], [door, other], []):
        assert shown(*rows) == [shown_control_key(row) for row in rows], rows
    # What the newer sample no longer says was not shown either.
    for field in ("tooltip", "description", "annotation", "group_description", "is_selected"):
        said = dict(lamp, **{field: True if field == "is_selected" else "Treasure"})
        for before, now in ((said, lamp), (lamp, said)):
            listed = [{k: v for k, v in now.items() if k != "action_strs"}]
            keys = _shown_button_keys(dict(_data=dict(buttons=listed, _interactions=[now])), dict(buttons=[before]))
            assert keys == [shown_control_key(now)], (field, before)
    assert _shown_button_keys(dict(_data={}), screen) == []
    assert _shown_button_keys({}, screen) == [shown_control_key(door), shown_control_key(lamp)]


@pytest.mark.parametrize("gone", [False, True])
def test_a_button_that_left_beside_an_open_menu_was_not_shown(virtual_game, gone):  # noqa: F811
    g = virtual_game("left")
    row = dict(id="hud:slot", screen="hud", index=3, category="other", type="other", source="button",
               display_label="Door", label="Door", action_strs=["Function"], actions=["Function"],
               action_names=["Function"], disabled=False)
    g.ev("screen_content", interactions=[row], buttons=[row], screens=["hud"], texts=[])
    g.menu("same", ["Stay", "Leave"], extra_inter=[row], extra_btn=[row])
    fetch, seen = g.client._get, []

    def get(path, **kw):
        if path == "/game_state":
            seen.append(path)
        elif path == "/state" and seen and "/state" not in seen and gone:
            seen.append(path)
            g.ev("screen_content", interactions=[], buttons=[], screens=[], texts=[])
            g.menu("same", ["Stay", "Leave"])
        return fetch(path, **kw)
    g.client._get = get
    text = call(g.ctx, "wait", {"timeout": 1.5})[1]
    assert "1: Stay" in text and ("Door" in text) is not gone, text
    assert bool(g.client._shown_controls) is not gone, g.client._shown_controls


def test_a_shown_button_is_remembered_with_the_action_its_number_is_bound_to():
    from vnflight.read_handlers import _shown_button_keys
    # The same menu was read again before the reply went out. Only what the
    # button does had changed, so its text stayed and its binding was renewed.
    before = dict(id="hud", screen="hud", label="Enter", action_strs=["SetField field=old"])
    now = dict(before, action_strs=["SetField field=new"])
    listed = dict(id="hud", screen="hud", label="Enter", index=3)
    reply = dict(_data=dict(buttons=[listed], _interactions=[before], _decision_interactions=[now]))
    assert _shown_button_keys(reply, dict(buttons=[before])) == [shown_control_key(now)]
