import pytest

from test_handlers import _scraped_button_state
from test_tree_sections import act, acted, chooser, sections, session
from vnflight.bridge import GameState
from vnflight.handlers import handle_tool


def publish(bridge, items, cup_revision):
    page = _scraped_button_state(chooser(items=items))
    for row in page["game_state"]["interactions"]:
        if row.get("label") == "Copper cup":
            row["binding_revision"] = cup_revision
    bridge.push_event(dict(page["game_state"], type="game_state"))


@pytest.mark.parametrize("read", [None, "OTHER", "LIST"])
def test_redisplayed_row_needs_its_own_occurrence_read(read):
    game = GameState()
    ctx = session(chooser())
    ctx.client.state = lambda: game.get_state(ctx.client.cursor)
    publish(game, ("Copper cup", "Chalk"), 1)
    ctx.client.cursor = game.event_counter
    before = handle_tool(ctx, "state", {})
    assert "1: Copper cup" in before["buttons"]
    old = game.get_state()["decision"]
    publish(game, ("Spare", "Chalk"), 1)
    publish(game, ("Copper cup", "Chalk"), 2)
    ctx.client.cursor = game.event_counter
    new = game.get_state()["decision"]
    assert old["surface"] == new["surface"] and old["target_occurrences"] != new["target_occurrences"]
    if read:
        shown = sections(ctx, show=read)
        assert ("Copper cup" in shown["buttons"]) == (read == "LIST")
    result = act(ctx, "1")
    assert acted(ctx) == (["Copper cup"] if read == "LIST" else []), (acted(ctx), result.get("reason"))


@pytest.mark.parametrize("target,expected", [("Copper", ["Copper cup"]), ("3", []), ("2", ["Chalk"])])
def test_sequential_reads_keep_only_the_rows_delivered(target, expected):
    ctx = session(chooser(items=("Copper cup", "Chalk")))
    sections(ctx, show="GROUPS")
    shown = sections(ctx, show="LIST")
    assert "2: Chalk" in shown["buttons"]
    act(ctx, target)
    assert acted(ctx) == expected


def test_unbound_row_is_not_offered_without_an_explanation():
    ctx = session(chooser())
    handle_tool(ctx, "state", {})
    page = chooser("Lore")
    page["pending_request"] = {"type": "choice", "id": "m2", "choices": [
        {"label": "Leave", "index": 0}, {"label": "Stay", "index": 1}]}
    ctx.client.state = lambda: _scraped_button_state(page)
    shown = sections(ctx, show="LIST")
    assert ctx.client.presented_decision is None
    if shown.get("controls"):
        number = shown["controls"][0]["number"]
        refused = act(ctx, str(number))
        assert acted(ctx) == [] and refused.get("reason")
        from vnflight.tool_text import render_tool_text
        assert "state" in render_tool_text("sections", shown).lower(), (shown["buttons"], refused.get("reason"))


@pytest.mark.parametrize("observer", ["state", "sections"])
def test_observed_load_clears_the_previous_screen_text_receipt(observer):
    from vnflight import handlers
    before = chooser()
    before["screen"] = {"screens": ["chooser"], "main_menu": True,
                        "texts": ["The blue door is locked."],
                        "buttons": before["game_state"]["screen_buttons"]}
    ctx = session(before)
    handle_tool(ctx, "state", {"format": "json"})
    assert ctx.overlay.ordinary_screen_presentation_receipt
    boundary = {"type": "game_resumed", "reason": "load", "_seq": 5}
    after = chooser("Lore")
    after["transcript"] = [boundary]
    ctx.client.state = lambda: _scraped_button_state(after)
    if observer == "sections":
        sections(ctx, show="OTHER")
    else:
        handle_tool(ctx, "state", {})
    assert ctx.overlay.timeline_source_sequences.get("legacy") == 5
    ctx.client._get = lambda *a, **k: (200, {"screen": before["screen"]})
    next_menu = {"pending": "CHOICE REQUIRED\n1. Done",
                 "_data": {"pending": {"type": "choice", "choices": [{"label": "Done"}]}}}
    handlers._refresh_missing_screen_text_from_state(
        ctx, next_menu, {}, pre_screen_presentation=ctx.overlay.ordinary_screen_presentation_receipt)
    assert next_menu.get("screen_text") == "The blue door is locked.", ctx.overlay.ordinary_screen_presentation_receipt
