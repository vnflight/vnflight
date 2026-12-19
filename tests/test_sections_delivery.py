import pytest

from test_tree_sections import act, acted, chooser, sections, session
from test_handlers import _scraped_button_state
from vnflight import handlers
from vnflight.mcp import _mcp_result_text


@pytest.mark.parametrize("show", [None, "OTHER", "LIST"])
def test_partial_label_needs_its_own_rows(show):
    ctx = session(chooser(items=("Copper kettle", "Iron pot"), list_collapse="closed"))
    if show:
        result = sections(ctx, show=show)
        assert ("Copper kettle" in result["buttons"]) == (show == "LIST")
    result = act(ctx, "Copper")
    assert acted(ctx) == (["Copper kettle"] if show == "LIST" else []), (acted(ctx), result.get("reason"))


@pytest.mark.parametrize("show", [None, "OTHER", "LIST"])
def test_unseen_successor_cannot_retarget_previous_abbreviation(show):
    ctx = session(chooser(items=("Copper cup", "Chalk")))
    before = handlers.handle_tool(ctx, "state", {})
    assert "Copper cup" in before["buttons"]
    ctx.client.state = lambda: _scraped_button_state(chooser(items=("Copper lever", "Paper")))
    if show:
        result = sections(ctx, show=show)
        assert ("Copper lever" in result["buttons"]) == (show == "LIST")
    result = act(ctx, "Copper")
    assert acted(ctx) == (["Copper lever"] if show == "LIST" else []), (acted(ctx), result.get("reason"))


@pytest.mark.parametrize("show", [None, "OTHER", "LIST"])
def test_first_section_binds_only_its_numbers(show):
    ctx = session(chooser(items=("Copper kettle", "Iron pot"), list_collapse="closed"))
    if show:
        sections(ctx, show=show)
    result = act(ctx, "1")
    assert acted(ctx) == (["Copper kettle"] if show == "LIST" else []), (acted(ctx), result.get("reason"))


@pytest.mark.parametrize("name", [None, "LIST", "missing"])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_screen_text_never_delivered_by_sections_still_appears(name, fmt):
    page = chooser()
    screen = {"screens": ["chooser"], "main_menu": True, "texts": ["The blue door is locked."],
              "buttons": page["game_state"]["screen_buttons"]}
    page["screen"] = screen
    page["game_state"]["screen_texts"] = screen["texts"]
    ctx = session(page)
    if name:
        result = sections(ctx, show=name, format=fmt)
        assert "The blue door is locked." not in _mcp_result_text("sections", {"format": fmt}, result, "text")
    ctx.client._get = lambda *a, **k: (200, {"screen": screen})
    next_menu = {"pending": "CHOICE REQUIRED\n1. Done",
                 "_data": {"pending": {"type": "choice", "choices": [{"label": "Done"}]}}}
    handlers._refresh_missing_screen_text_from_state(
        ctx, next_menu, {}, pre_screen_presentation=ctx.overlay.ordinary_screen_presentation_receipt)
    assert next_menu.get("screen_text") == "The blue door is locked.", ctx.overlay.ordinary_screen_presentation_receipt


def test_unanswered_state_read_is_unavailable():
    ctx = session(chooser())
    ctx.client.state = lambda: {}
    result = sections(ctx, show="LIST")
    assert result.get("reason") == "state_unavailable", result


def test_sections_behind_unread_story_explain_how_to_read_it():
    page = chooser()
    page["game_state"]["_seq"] = 2
    page["transcript"] = [{"type": "narration", "text": "A door opened.", "_seq": 1}]
    ctx = session(page)
    assert handlers.handle_tool(ctx, "state", {})["_data"]["unread_story"]
    result = sections(ctx, open="LIST")
    assert "wait" in result["error"].lower(), result
