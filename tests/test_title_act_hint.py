"""An act suggested at the title must select the Start row it describes."""
from format_helpers import patch_text_interface
import threading

import pytest

from vnflight import format as vf
from scripted_game import HELD, call, game, running_bridge, virtual_clock, virtual_game  # noqa: F401


POSITION = "[image button, middle center, x320 y240]"


def show_title(g, labels, *, actions=("Show", "Start", "Quit"), screen="title", texts=(), kind="button", frame_after=0.0):
    buttons = [dict(id="title:%d" % i, label=label, screen=screen, source="button",
                    actions=[action], action_strs=[action], index=i, category="other" if kind == "button" else None)
               for i, (label, action) in enumerate(zip(labels, actions), 1)]
    rows = [dict(id=b["id"], display_label=b["label"], source="button", type=kind,
                 screen=screen, category=b["category"], index=b["index"], action_names=b["actions"],
                 action_strs=b["action_strs"], disabled=False) for b in buttons]
    g.ev("context", context="main_menu")
    g.ev("screen_content", screens=[screen], texts=list(texts), buttons=buttons, interactions=rows,
         main_menu=True, title_showing=True, choices_covered=False, modal_screens=[])
    if frame_after:
        g.after(frame_after, lambda: g.frame(rows, buttons, new=True, awaited_screens=[screen]))
    else:
        g.frame(rows, buttons, new=True, awaited_screens=[screen])


@pytest.mark.parametrize("iface,fmt", [("mcp", "text"), ("cli", "text"), ("mcp", "quiet"),
                                        ("mcp", "json"), ("mcp", "debug")])
def test_title_hint_disambiguates_identical_positions(game, monkeypatch, iface, fmt):
    g = game("title-position")
    g.ctx.output_format = fmt
    patch_text_interface(monkeypatch, [iface])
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


@pytest.mark.parametrize("frame_after", [0.0, 0.3, 3.0])
@pytest.mark.parametrize("arrives", [3.0, 17.0, 18.5, 19.5, 20.0])
def test_a_click_before_the_title_names_its_start_control_not_another_wait(virtual_game, arrives, frame_after):
    # A language menu, splash cards, then the title just as the act ends: the
    # reply said "No choice yet; call wait()" above the title's own controls.
    g = virtual_game("language")
    g.menu("language", ["English", "Polski"])
    assert "English" in call(g.ctx, "state")[1]

    def click(g, command):
        g.ack_choice(command, "English")
        g.frame(new=True, status=HELD)
        for at in (0.5, 2.5, 6.5, 11.5):
            if at < arrives:
                g.after(at, lambda: (g.ev("scene"), g.ev("pause", delay=4)))
        # The context is known first, then the buttons, then the whole frame.
        g.after(arrives - 0.3, lambda: g.ev("context", context="main_menu"))
        g.after(arrives, lambda: show_title(
            g, ["Options", "Begin", "Exit"], actions=("ShowMenu", "Start", "Quit"),
            screen="menu", texts=["1.3"], kind="nav", frame_after=frame_after))

    g.script["act"] = click
    _, text, _ = call(g.ctx, "act", {"target": "1"})
    if "Begin" not in text:
        assert arrives > 19, text
        return
    assert 'act(target="Begin")' in text and "No choice yet" not in text, text


@pytest.mark.parametrize("frame_after", [0.0, 0.3, 3.0])
def test_a_picker_with_several_starts_is_not_answered_by_the_hint(virtual_game, frame_after):
    # "Easy" and "Hard" both start the game: neither is the one to suggest.
    g = virtual_game("difficulty")
    g.menu("language", ["English", "Polski"])
    assert "English" in call(g.ctx, "state")[1]

    def click(g, command):
        g.ack_choice(command, "English")
        g.frame(new=True, status=HELD)
        for at in (0.5, 2.5, 6.5, 11.5):
            g.after(at, lambda: (g.ev("scene"), g.ev("pause", delay=4)))
        g.after(19.5, lambda: show_title(g, ["Easy", "Hard"], actions=("Start", "Start"),
                                         screen="menu", kind="nav", frame_after=frame_after))

    g.script["act"] = click
    _, text, _ = call(g.ctx, "act", {"target": "1"})
    assert "Easy" in text and "Hard" in text, text
    assert 'act(target=' not in text and "waits for one of its controls" in text, text


@pytest.mark.parametrize("note,replaced", [("handback", True), ("other", False), ("no title", False)])
def test_only_the_plain_wait_note_gives_way_to_the_title_hint(note, replaced):
    from vnflight.act_settle import act_story_handback_hint
    from vnflight.wait_reconcile import _guide_from_title
    buttons = [dict(label=label, screen="title", actions=[action], id=label)
               for label, action in (("Begin", "Start"), ("Exit", "Quit"))]
    warning = "The outcome is unknown." if note == "other" else act_story_handback_hint()
    out = dict(text="This story is fiction.", buttons=buttons, warning=warning, _wait_again_notes=[warning])
    data = {} if note == "no title" else {"_title_controls": buttons}
    _guide_from_title(out, data)
    if replaced:
        # Just clicked, with the title still drawn: do not ask for it again.
        for label, state, kept in (("Begin", "applied", True), ("English", "applied", False), ("Begin", "settled", False)):
            again = dict(text="This story is fiction.", buttons=buttons, warning=warning,
                         label=label, transaction_state=state)
            _guide_from_title(again, data)
            assert (again["warning"] == warning) is kept, (label, state)
        assert "Begin" in out["warning"] and "_wait_again_notes" not in out, out
    else:
        assert out["warning"] == warning and out["_wait_again_notes"] == [warning], out


@pytest.mark.parametrize("drawn", [None, True])
@pytest.mark.parametrize("action", ["Return", "Start", "Quit"])
def test_opening_story_in_menu_context_is_not_another_title_prompt(action, drawn):
    from vnflight.handlers import _add_title_guidance
    out = {"text": "The journey begins."}
    _add_title_guidance(out, {"_screen_texts": ["Choose your path"]},
                        [{"label": label, "actions": [action]} for label in ("Easy", "Hard")], drawn=drawn)
    assert not out.get("warning")


@pytest.mark.parametrize("drawn", [True, False])
def test_title_hint_uses_drawn_title_even_with_story(game, drawn):
    g = game("title-signal")
    g.ev("context", context="in_game")
    g.ev("narration", text="The last star fades." if drawn else "Choose your path.")
    if drawn:
        g.ev("left_to_title")
    g.ev("context", context="main_menu")
    buttons = [dict(id="control", label="Load" if drawn else "Quit",
                    screen="custom", actions=["FileLoad" if drawn else "Quit"])]
    g.ev("screen_content", screens=["custom"], main_menu=True, title_showing=drawn,
         buttons=buttons, modal_screens=[])
    g.frame(buttons=buttons, new=True, awaited_screens=["custom"])
    _, text, _ = call(g.ctx, "wait", {"timeout": 3})
    assert ("at its title screen" in text) is drawn, text
    if drawn:
        assert text.index("The last star fades.") < text.index("at its title screen")


@pytest.mark.parametrize("drawn", [None, True, False])
def test_title_heading_and_difficulty_caption_are_distinct(drawn):
    from vnflight.handlers import _add_title_guidance
    def hint(names):
        out = {}
        buttons = [dict(id=name, screen="main_menu", label=name, actions=["Start"]) for name in names]
        _add_title_guidance(out, {"_screen_texts": ["Heading"]}, buttons, drawn=drawn)
        return out.get("warning")

    assert bool(hint(["Begin"])) is (drawn is not False)
    assert not hint(["Easy", "Hard"])


def test_splash_and_start_menu_share_the_first_reply(game):
    g = game("first-title")
    g.ev("narration", text="A distant station.")
    show_title(g, ["Help", "Begin", "Quit"])
    _, text, _ = call(g.ctx, "wait", {"timeout": 3})
    assert text.index("A distant station.") < text.index("at its title screen"), text
    assert 'act(target="Begin")' in text


@pytest.mark.parametrize("screen,labels,actions", [
    ("main_menu", ["Start", "Load", "Preferences", "About", "Help", "Quit"],
     ["Start", "ShowMenu", "ShowMenu", "ShowMenu", "ShowMenu", "Quit"]),
    ("station_hub", ["Start", "Load"], ["Start", "FileLoad"]),
    ("custom_title", ["Start", "Load"], ["Start", "Load"]),
])
def test_splash_and_title_text_with_standard_navigation(game, screen, labels, actions):
    g = game("splash-heading")
    g.ev("narration", text="A studio presents.")
    show_title(g, labels, actions=actions, screen=screen, texts=["Orbital", "Version one"])
    _, text, _ = call(g.ctx, "wait", {"timeout": 3})
    assert text.count("at its title screen") == 1, text
    assert text.index("A studio presents.") < text.index("at its title screen"), text
    assert 'act(target="Start")' in text, text


@pytest.mark.parametrize("drawn,load_screen", [(True, "quick_menu"), (False, "station_hub")])
def test_splash_needs_title_navigation_and_no_negative_title_signal(drawn, load_screen):
    from vnflight.handlers import _add_title_guidance
    out = {"text": "The journey begins."}
    _add_title_guidance(out, {}, [
        dict(screen="station_hub", label="Begin", actions=["Start"]),
        dict(screen=load_screen, label="Load", actions=["FileLoad"]),
    ], drawn=drawn)
    assert not out.get("warning")


def test_preferences_navigation_is_not_a_title(game):
    g = game("title-settings")
    show_title(g, ["Start", "Load", "Quit"], actions=["Start", "ShowMenu", "Quit"],
               screen="navigation", texts=["Preferences", "Text speed"])
    _, text, _ = call(g.ctx, "wait", {"timeout": 3})
    assert "Preferences" in text and "Start" in text, text
    assert "at its title screen" not in text, text


@pytest.mark.parametrize("screen,actions", [
    ("help", ["Start", "ShowMenu", "Quit"]),
    ("menu", ["Start", "ShowMenu", "Quit", "Return"]),
])
def test_open_page_without_a_selected_shortcut_is_not_a_title(game, screen, actions):
    g = game("title-page-no-selection")
    show_title(g, ["Start", "Load", "Quit", "Return"][:len(actions)], screen=screen, actions=actions)
    _, text, _ = call(g.ctx, "wait", {"timeout": 3})
    assert "Start" in text and "at its title screen" not in text, text


@pytest.mark.parametrize("count,other,title", [
    (3, "Back", False), (1, "Back", False),
    (3, "Options", False), (1, "Options", True),
])
def test_picker_with_menu_shortcut(count, other, title):
    from vnflight.handlers import _add_title_guidance
    out = {"text": "Choose a route."}
    buttons = [dict(id=str(n), screen="panel", label=str(n), actions=["Start"]) for n in range(count)]
    buttons.append(dict(screen="panel", label=other, actions=["ShowMenu"]))
    _add_title_guidance(out, {}, buttons, drawn=True)
    assert bool(out.get("warning")) is title


def _menu_frame(page, opened):
    # Both pages keep the title navigation under the same Ren'Py menu tag.
    # Only the currently open ShowMenu destination is selected and disabled.
    items = [("Start", "Start"), ("Load", "ShowMenu"), (page, "ShowMenu"),
             ("About", "ShowMenu"), ("Help", "ShowMenu"), ("Quit", "Quit")]
    if opened:
        items = [("Window", "SetField"), ("Fullscreen", "SetField"),
                 ("English", "Language"), ("Mute All", "ToggleField")] + items + [("Return", "Return")]
    buttons = [dict(id="menu:" + label, label=label, screen="menu", source="button",
                    actions=[action], index=i, category="navigation",
                    is_selected=opened and label in ("Window", page),
                    is_disabled=opened and label == page)
               for i, (label, action) in enumerate(items, 1)]
    rows = [dict(id=b["id"], display_label=b["label"], source="button", type="nav",
                 screen="menu", category="navigation", index=b["index"], action_names=b["actions"],
                 is_selected=b["is_selected"], disabled=b["is_disabled"]) for b in buttons]
    texts = (["Display", "Skip", "Text Speed", "Music Volume", page] if opened else
             (["Orbital", "A signal"] if page == "Preferences" else []))
    return dict(screens=["menu"], texts=texts, buttons=buttons, interactions=rows,
                main_menu=True, title_showing=True, choices_covered=False, modal_screens=[])


@pytest.mark.parametrize("page", ["Preferences", "Options"])
def test_title_hint_leaves_with_settings_and_returns_on_back(game, monkeypatch, page):
    g = game("title-page")
    patch_text_interface(monkeypatch, ["cli"])
    title = _menu_frame(page, False)
    g.ev("context", context="main_menu")
    g.ev("screen_content", **title)
    g.frame(title["interactions"], title["buttons"], new=True)
    assert 'act "Start"' in call(g.ctx, "wait", {"timeout": 3})[1]

    def open_page(g, command):
        g.ev("command_result", command="act", nonce=command["nonce"], success=True,
             resolved_as="button", interaction_type="nav", wait_after_action=False,
             execution_pending=False, navigation_entered=True, label=page)
        screen = _menu_frame(page, True)
        # The independent context poll can still say main_menu on this frame.
        g.ev("screen_content", **screen)
        g.frame(screen["interactions"], screen["buttons"], new=True, status={}, awaited_screens=["menu"],
                input_controls=[dict(id="input:speed", kind="bar", label="text speed", value=44,
                                     range=200, screen="menu", layer="screens", operations=[],
                                     availability="discovery_only", destination="preference")])

    def back(g, command):
        g.ev("command_result", command="back", nonce=command["nonce"], success=True,
             instance_id=command["instance_id"], reset_generation=command["reset_generation"],
             presentation_ready=True, pending_request=None, context={"context": "main_menu"},
             screen_content=title, game_state=dict(interactions=title["interactions"],
                                                  screen_buttons=title["buttons"], title_showing=True))

    g.script.update(act=open_page, back=back)
    _, clicked, _ = call(g.ctx, "act", {"target": page, "timeout": 8})
    _, waited, _ = call(g.ctx, "wait", {"timeout": 3})
    result, restored, _ = call(g.ctx, "back", {"timeout": 5})
    for text in (clicked, waited):
        assert "Return" in text and "Start" in text and page in text, text
        assert "at its title screen" not in text, text
    assert result.get("presentation_ready") and "Start" in restored, restored
    assert restored.count("at its title screen") == restored.count('act "Start"') == 1, restored


def test_empty_scoped_receipt_distinguishes_an_open_page_from_a_title_toggle():
    from vnflight.handlers import _ensure_empty_scoped_wait_receipt
    for action, expected in [("ShowMenu", "game menu page"), ("SetField", "title screen")]:
        buttons = [dict(screen="menu", actions=[action], is_selected=True, is_disabled=True),
                   dict(screen="menu", label="Start", actions=["Start"])]
        out = dict(transaction=dict(transaction_state="settled", settled_by="native_choice_screen_successor"),
                   _title_boundary=True, buttons="Start", _data=dict(buttons=buttons, _title_controls=buttons))
        _ensure_empty_scoped_wait_receipt(out, {"action_nonce": "opening"})
        assert expected in out["brief"]


@pytest.mark.parametrize("actions,told", [
    (["ToggleField", "ShowMenu"], False), (["SetField", "NullAction"], False),
    (["ToggleField", "Start"], True), (["ShowMenu", "Quit"], True), (["ShowMenu", "Function"], True),
])
def test_a_splash_with_only_settings_asks_for_no_click(actions, told):
    from vnflight.handlers import _add_title_guidance
    out = {}
    _add_title_guidance(out, {}, [
        {"id": str(n), "label": "Button %d" % n, "screen": "menu", "actions": [action]}
        for n, action in enumerate(actions)], drawn=True)
    assert bool(out.get("warning")) is told, out
