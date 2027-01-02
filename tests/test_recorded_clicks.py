"""Two clicks as played games recorded them: a notice before the title, and a
picture button followed by blank frames, a short button flash and a video."""
import pytest

from vnflight.slot_admission import shows_title_control

from scripted_game import AUTO, call, running_bridge, virtual_clock, virtual_game  # noqa: F401
from test_reply_brings_the_story import _rows

IDLE = dict(auto_advance_requested=False, mode=None, native_afm_enabled=False, pause_reason=None, line_awaits_click=False)
AFM = dict(auto_advance_requested=True, mode="afm", native_afm_enabled=True, pause_reason=None, line_awaits_click=False)


def start_screen(g, label, screen, status):
    b, r = _rows(screen, [label, "No"], "other")
    for x in r: x["type"] = "choice"; x.pop("category")
    for x in b: x.pop("category")
    g.ev("screen_content", screens=[screen], texts=["Disclaimer"], buttons=b, interactions=r, modal_screens=[screen])
    g.frame(r, b, new=True, status=status, modal_screens=[screen], overlay_active=True, choices_covered=True,
            awaited_screens=[screen], modal_texts_by_screen={screen: ["Disclaimer"]})
    call(g.ctx, "state")


def ack(g, command, label, screen, after):
    n = command["nonce"]
    g.ev("command_result", command="act", nonce=n, success=True, execution_pending=True, resolved_as="button",
         interaction_type="choice", label=label, screen=screen, causal_boundary=False)
    g.after(0.97, lambda: g.ev("command_result", command="act", nonce=n, success=True, execution_pending=True, label=label, screen=screen))
    g.after(1.16, lambda: (g.ev("command_result", command="act", nonce=n, success=True, execution_pending=False, click_executed=True), after()))


@pytest.mark.parametrize("screen", ["menu", "main_menu"])

@pytest.mark.parametrize("gap", [0.0, 0.41, 2.5])
def test_a_screen_choice_that_reaches_the_title_returns_it_at_once(virtual_game, screen, gap):
    g = virtual_game("t")
    start_screen(g, "I understand", "disclaimer", IDLE)
    def title():
        b, r = _rows(screen, ["Start", "Load", "Options", "Quit"], "navigation")
        for row, name in zip(r, ("Start", "ShowMenu", "ShowMenu", "Quit")):
            row["action_names"] = [name]
        for x in r + b: x.pop("category")
        g.ev("screen_content", screens=[screen], texts=[], buttons=b, interactions=r, main_menu=True, title_showing=True, modal_screens=[], choices_covered=False)
        g.frame(r, b, new=True, status=IDLE, title_showing=True, modal_screens=[], overlay_active=False, choices_covered=False, modal_texts_by_screen={})
        g.ev("context", context="main_menu", available_commands=["start", "quit"])
    g.script["act"] = lambda g, c: ack(g, c, "I understand", "disclaimer", lambda: (g.ev("scene"), g.ev("show"), g.after(gap, title)))
    _, text, took = call(g.ctx, "act", {"target": 1})
    assert "Start" in text and "Nothing new" not in text and took < 8, (round(took, 1), text)


@pytest.mark.parametrize("video", [0, 2, 6])

@pytest.mark.parametrize("bar", [False, True])
def test_a_picture_button_reads_through_blank_frames(virtual_game, video, bar):
    g = virtual_game("i")
    label = "[image button, middle right, x1404 y660]"
    start_screen(g, label, "room", AFM)
    b, r = _rows("_focus_list", ["Auto forward", "[unlabelled]", "[unlabelled] 2"], "navigation")
    for x in r + b: x.pop("category")
    def blank(**k): g.ev("screen_content", screens=[], texts=[], buttons=[], interactions=[]); g.frame(new=True, status=AFM, **k)
    def after():
        g.ev("pause"); blank()
        if bar:
            g.after(1.6, lambda: (g.ev("screen_content", screens=[], texts=[], buttons=b, interactions=r), g.frame(r, b, new=True, status=AFM)))
        g.after(1.8, blank)
        g.after(2.1, lambda: g.ev("pause")); g.after(2.3, blank)
        g.after(2.45, lambda: blank(modal_screens=["movie_player"], awaited_screens=["movie_player"], overlay_active=True, choices_covered=True))
        g.after(2.9 + video, lambda: (g.ev("scene"), g.ev("show"), g.ev("pause"), blank()))
        g.after(6.3 + video, lambda: (g.ev("narration", text="Wake up."), g.menu("next", ["Stay", "Go"])))
    g.script["act"] = lambda g, c: ack(g, c, label, "room", after)
    _, text, took = call(g.ctx, "act", {"target": 1})
    assert "Wake up." in text and "Stay" in text and "Nothing new" not in text, (round(took, 1), text)


def test_a_choice_made_at_the_title_still_waits_for_what_it_starts(virtual_game):  # noqa: F811
    """The title repeats for a moment after the click; the story follows it."""
    g = virtual_game("confirm")
    b, r = _rows("warning", ["I am ready", "No"], "other")
    for x in r:
        x["type"] = "choice"
    title = dict(title_showing=True, main_menu=True)
    g.ev("screen_content", screens=["warning"], texts=[], buttons=b, interactions=r, **title)
    g.frame(r, b, new=True, status=IDLE, title_showing=True)
    call(g.ctx, "state")
    b2, r2 = _rows("main_menu", ["Start", "Load"], "navigation")
    for x in r2:
        x["type"] = "nav"

    def after():
        g.ev("screen_content", screens=["main_menu"], texts=[], buttons=b2, interactions=r2, **title)
        g.frame(r2, b2, new=True, status=IDLE, title_showing=True)
        g.after(1.5, lambda: (g.ev("narration", text="It begins."), g.menu("next", ["Stay", "Go"])))
    g.script["act"] = lambda g, c: ack(g, c, "I am ready", "warning", after)
    _, text, _ = call(g.ctx, "act", {"target": 1})
    assert "It begins." in text and "1: Stay" in text, text


@pytest.mark.parametrize("action,proves", [
    ("Start", True), ("Function", True), ("Jump", True),
    ("ToggleField", False), ("SetField", False), ("ShowMenu", False), ("NullAction", False),
])
def test_a_side_page_or_setting_does_not_prove_the_title(action, proves):
    row = dict(id="a", source="button", screen="menu", display_label="A", action_names=[action], disabled=False)
    assert shows_title_control(dict(awaited_screens=["menu"], interactions=[row])) is proves
    assert shows_title_control(dict(awaited_screens=[], interactions=[row])) is (action == "Start")


@pytest.mark.parametrize("drawn_by,action,awaited,at_once", [
    ("hud", "ToggleField", False, False), ("hud", "ShowMenu", False, False), ("hud", "Start", False, True),
    ("menu", "ToggleField", False, False), ("menu", "ShowMenu", False, False), ("menu", "Start", False, True),
    ("main_menu", "Function", False, False), ("main_menu", "Function", True, True),
])
def test_only_a_control_of_the_title_ends_the_click(virtual_game, drawn_by, action, awaited, at_once):  # noqa: F811
    """A splash can carry the title's flag below a mute button; its story is still the click's."""
    g = virtual_game("splash")
    label, line = "I understand", "The sand rose."
    start_screen(g, label, "disclaimer", IDLE)

    def after():
        b, r = _rows(drawn_by, ["New game", "Mute"], "navigation")
        for x in r + b:
            x.pop("category")
        r[0].update(action_names=[action])
        r[1].update(action_names=["ToggleField"])
        g.ev("scene")
        g.ev("screen_content", screens=["menu"], texts=[], buttons=b, interactions=r, main_menu=True,
             title_showing=True, modal_screens=[], choices_covered=False)
        g.frame(r, b, new=True, status=IDLE, title_showing=True, modal_screens=[], overlay_active=False,
                choices_covered=False, modal_texts_by_screen={}, awaited_screens=[drawn_by] if awaited else [])
        g.after(3.75, lambda: (g.ev("narration", text=line), g.menu("next", ["Stay", "Go"])))
    g.script["act"] = lambda g, c: ack(g, c, label, "disclaimer", after)
    _, text, took = call(g.ctx, "act", {"target": 1})
    assert (line not in text and took < 4) if at_once else line in text, (took, text)
