"""An act suggested at the title must select the Start row it describes."""
import threading

import pytest

from vnflight import format as vf
from scripted_game import call, game, running_bridge  # noqa: F401


POSITION = "[image button, middle center, x320 y240]"


def show_title(g, labels):
    buttons = [dict(id="title:%d" % i, label=label, screen="title", source="button",
                    actions=[action], action_strs=[action], index=i, category="other")
               for i, (label, action) in enumerate(zip(labels, ("Show", "Start", "Quit")), 1)]
    rows = [dict(id=b["id"], display_label=b["label"], source="button", type="button",
                 screen="title", category="other", index=b["index"], action_names=b["actions"],
                 action_strs=b["action_strs"], disabled=False) for b in buttons]
    g.ev("context", context="main_menu")
    g.ev("screen_content", screens=["title"], texts=[], buttons=buttons, interactions=rows,
         main_menu=True, title_showing=True, choices_covered=False, modal_screens=[])
    g.frame(rows, buttons, new=True, awaited_screens=["title"])


@pytest.mark.parametrize("iface,fmt", [("mcp", "text"), ("cli", "text"), ("mcp", "quiet"),
                                        ("mcp", "json"), ("mcp", "debug")])
def test_title_hint_disambiguates_identical_positions(game, monkeypatch, iface, fmt):
    g = game("title-position")
    g.ctx.output_format = fmt
    monkeypatch.setattr(vf, "_TEXT_INTERFACE", [iface])
    show_title(g, [POSITION] * 3)
    result, text, _ = call(g.ctx, "wait", {"timeout": 3})
    assert ('act(target="2")' if iface == "mcp" else '`act "2"`') in result["warning"], text
    clicked = threading.Event()
    g.script["act"] = lambda game, command: clicked.set()
    reply, text, _ = call(g.ctx, "act", {"target": "2", "wait": False})
    assert reply["transaction_state"] == "accepted" and clicked.wait(3), text
    assert g.log[-1]["args"]["id"] == "title:2"


def test_a_digit_label_does_not_make_the_suggested_number_ambiguous(game):
    g = game("title-digit")
    show_title(g, ["2", "Play", "Play"])
    _, text, _ = call(g.ctx, "wait", {"timeout": 3})
    assert 'act(target="2", by="number")' in text, text
    reply, text, _ = call(g.ctx, "act", {"target": "2", "by": "number", "wait": False})
    assert reply["transaction_state"] == "accepted", text


@pytest.mark.parametrize("fmt", ["text", "quiet"])
def test_title_hint_follows_the_ending_and_precedes_the_controls(game, fmt):
    g = game("ending-title")
    g.ctx.output_format = fmt
    g.ev("context", context="in_game")
    g.ev("narration", text="The last star fades.")
    g.ev("left_to_title")
    show_title(g, [POSITION] * 3)
    result, text, _ = call(g.ctx, "wait", {"timeout": 3})
    assert result.get("_title_boundary") and text.count("The last star fades.") == 1, text
    assert text.index("The last star fades.") < text.index("The game is at its title screen") < text.index(POSITION), text
    assert text.count('act(target="2")') == 1


@pytest.mark.parametrize("permission", ["unknown_token", "trust_token"])
def test_save_permission_over_title_does_not_suggest_a_title_action(game, permission):
    g = game("title-confirm")
    show_title(g, ["Options", "Play", "Quit"])
    g.ev("context", context="game_menu", current_screen="confirm", save_permission=permission)
    buttons = [dict(id="confirm:no", screen="confirm", label="No", actions=["Return"])]
    g.ev("screen_content", screens=["title", "confirm"], main_menu=True,
         modal_screens=["confirm"], buttons=buttons)
    g.frame(buttons=buttons, new=True, awaited_screens=["confirm"])
    g.ev("narration", text="Review this save.")
    _, text, _ = call(g.ctx, "wait", {"timeout": 2})
    assert "Review this save." in text
    assert "at its title screen" not in text, text


@pytest.mark.parametrize("labels", [["More", "Begin", "Exit"], [POSITION] * 3])
def test_picker_click_announces_the_drawn_title_and_its_start_control(game, labels):
    from test_button_passage import panel, AFM
    g = game("picker")
    panel(g, "Select", "menu", "SetField", AFM)
    assert "Select" in call(g.ctx, "state")[1]

    def click(g, command):
        g.ev("command_result", command="act", nonce=command["nonce"], success=True,
             resolved_as="button", execution_pending=False, click_executed=True, label="Select")
        show_title(g, labels)

    g.script["act"] = click
    _, text, _ = call(g.ctx, "act", {"target": "Select", "timeout": 8})
    assert text.count("title screen") == 1, text
    assert ('act(target="2")' if labels[0] == POSITION else 'act(target="Begin")') in text, text
