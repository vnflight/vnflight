"""Collapsible screen sections in act replies (docs/DESIGN_TREE_SECTIONS.md)."""
import copy
import json

import pytest

from test_handlers import MockClient, _scraped_button_state
from vnflight.format import build_state_data, format_categorized_buttons, format_state_text
from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text
from vnflight.sections import present_sections, restore_section_view, section_arguments

pytestmark = pytest.mark.usefixtures("simulated_story_time")


GROUPS = ["Faith", "Weapons", "Lore"]
LIST_CLOSED = "--- LIST (closed) ---\n2 items"


def chooser(selected="Faith", items=("Alpha", "Beta"), list_collapse=None, group_collapse=None,
            list_header="LIST"):
    """A class-chooser-like screen: a compact list, a numbered list and Done."""
    groups = {"header": 'GROUPS (act "Group: <name>")', "compact": True}
    listing = {"header": list_header}
    if group_collapse:
        groups["collapse"] = group_collapse
    if list_collapse:
        listing["collapse"] = list_collapse
    buttons = [{"label": name, "screen": "chooser", "_category": "demo_groups",
                "actions": ["SetField"], "is_selected": name == selected} for name in GROUPS]
    buttons += [{"label": name, "screen": "chooser", "_category": "demo_list",
                 "actions": ["SetField"]} for name in items]
    buttons.append({"label": "Done", "screen": "chooser", "actions": ["Return"]})
    return {"status": "running", "game_state": {
        "button_categories": {"demo_groups": groups, "demo_list": listing},
        "screen_buttons": buttons}}


def session(*screens):
    """Screens in order: the first before any act, then one per act."""
    client = MockClient()
    client._act_result = {"ok": True, "success": True, "resolved_as": "button",
                          "interaction_type": "other"}

    def state():
        acts = sum(1 for name, _ in client.calls if name == "act")
        client.calls.append(("state", {}))
        return _scraped_button_state(screens[min(acts, len(screens) - 1)])
    client.state = state
    return HandlerContext(client=client)


def act(ctx, target, **params):
    return handle_tool(ctx, "act", dict(params, target=target))


def sections(ctx, **params):
    return handle_tool(ctx, "sections", params)


def acted(ctx):
    return [target for name, target in ctx.client.calls if name == "act"]


def test_without_declarations_act_replies_are_unchanged():
    ctx = session(chooser(), chooser("Weapons"))
    out = act(ctx, "Weapons")
    assert out["buttons"] == (
        '--- GROUPS (act "Group: <name>") ---\n'
        "  Faith  |  Weapons (selected)  |  Lore\n\n"
        "--- LIST ---\n  1: Alpha\n  2: Beta\n\n"
        "--- OTHER ---\n  3: Done")
    assert "_closed_sections" not in out


def test_closed_section_renders_header_and_info_without_hints():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"),
                  chooser("Lore", list_collapse="closed"))
    out = act(ctx, "Weapons")
    assert out["buttons"] == (
        '--- GROUPS (act "Group: <name>") ---\n'
        "  Faith  |  Weapons (selected)  |  Lore\n\n"
        "--- LIST (closed) ---\n2 items\n\n"
        "--- OTHER ---\n  3: Done")
    # Numbering stays as if every section were open: Done keeps 3.
    assert [row["number"] for row in out["controls"]] == [3]
    assert [row["number"] for row in ctx.client.presented_decision["controls"]] == [3]
    # Replies carry no tool hints; the sections description teaches them.
    again = act(ctx, "Lore")["buttons"]
    assert LIST_CLOSED + "\n\n--- OTHER ---" in again
    assert "to see" not in out["buttons"] + again


def test_closed_header_uses_the_short_name_and_selection():
    ctx = session(chooser(), chooser("Weapons"), chooser("Lore"))
    sections(ctx, close="GROUPS")
    first = act(ctx, "Weapons")
    assert "--- GROUPS (closed) ---\n3 items, selected: Weapons\n\n" in first["buttons"]
    second = act(ctx, "Lore")
    assert "--- GROUPS (closed) ---\n3 items, selected: Lore\n\n" in second["buttons"]
    assert "Faith" not in second["buttons"]


def test_json_lists_closed_and_changed_sections():
    ctx = session(chooser(list_collapse="closed"), chooser("Lore", list_collapse="closed"),
                  chooser("Lore", items=("Gamma", "Beta"), list_collapse="closed"))
    sections(ctx, close="groups")
    out = act(ctx, "Lore", format="json")
    assert out["buttons"] == {"other": ["Done"]}
    assert out["closed_sections"] == [
        {"section": "GROUPS", "items": 3, "selected": ["Lore"]},
        {"section": "LIST", "items": 2, "selected": []}]
    assert [row["number"] for row in out["controls"]] == [3]
    changed = act(ctx, "Faith", format="json")
    assert {"section": "LIST", "changed": True} in changed["closed_sections"]
    assert changed["buttons"]["demo_list"] == ["Gamma", "Beta"]


def test_json_has_no_empty_closed_sections():
    ctx = session(chooser(), chooser("Weapons"), chooser("Lore", items=("Gamma", "Beta")))
    sections(ctx, close="LIST")
    act(ctx, "Weapons", format="json")
    out = act(ctx, "Lore", format="json")
    assert out["closed_sections"] == [{"section": "LIST", "changed": True}]
    ctx = session(chooser(), chooser("Weapons"))
    assert "closed_sections" not in act(ctx, "Weapons", format="json")


def test_open_overrides_the_adapter_default_shows_rows_and_close_folds_again():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"),
                  chooser("Lore", list_collapse="closed"), chooser("Faith", list_collapse="closed"))
    opened = sections(ctx, open="list")
    assert opened["note"] == 'Replies show "LIST" in full from now on.'
    assert opened["buttons"] == "--- LIST ---\n  1: Alpha\n  2: Beta"
    assert acted(ctx) == []
    assert "--- LIST ---\n  1: Alpha\n  2: Beta" in act(ctx, "Weapons")["buttons"]
    assert "--- LIST ---\n  1: Alpha" in act(ctx, "Lore")["buttons"]
    closed = sections(ctx, close="LIST")
    assert closed["note"] == 'Replies fold "LIST" from now on.'
    assert "buttons" not in closed and "controls" not in closed
    assert LIST_CLOSED in act(ctx, "Faith")["buttons"]


def test_a_changed_closed_section_is_shown_and_marked():
    ctx = session(chooser(), chooser("Weapons"), chooser("Lore", items=("Gamma", "Beta")),
                  chooser("Faith", items=("Gamma", "Beta")))
    sections(ctx, close="LIST")
    assert LIST_CLOSED in act(ctx, "Weapons")["buttons"]
    out = act(ctx, "Lore")
    assert "--- LIST (closed; changed) ---\n  1: Gamma\n  2: Beta" in out["buttons"]
    assert [row["number"] for row in out["controls"]] == [1, 2, 3]
    # Shown once; unchanged after that, it folds again.
    assert LIST_CLOSED in act(ctx, "Faith")["buttons"]


def test_an_adapter_closed_section_seen_only_folded_still_shows_its_change():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"),
                  chooser("Lore", items=("Gamma", "Delta"), list_collapse="closed"))
    assert LIST_CLOSED in act(ctx, "Weapons")["buttons"]
    assert "--- LIST (closed; changed) ---\n  1: Gamma\n  2: Delta" in act(ctx, "Lore")["buttons"]


def test_moved_numbers_alone_do_not_reopen_a_closed_section():
    shifted = chooser("Lore", list_collapse="closed")
    shifted["game_state"]["screen_buttons"].insert(0, {
        "label": "New first", "screen": "chooser", "actions": ["Return"]})
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"), shifted)
    act(ctx, "Weapons")
    out = act(ctx, "Lore")
    assert LIST_CLOSED in out["buttons"]
    assert "changed" not in out["buttons"]


def test_state_and_wait_fold_like_act():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    sections(ctx, close="GROUPS")
    act(ctx, "Weapons")
    text = render_tool_result_text(handle_tool(ctx, "state", {}))
    assert "--- GROUPS (closed) ---\n3 items, selected: Weapons" in text
    assert LIST_CLOSED in text and "Alpha" not in text
    raw = _scraped_button_state(chooser("Weapons", list_collapse="closed"))
    for fmt in ("text", "json"):
        data = build_state_data(raw)
        for name in ("act", "wait", "state"):
            rendered = dict(format_state_text(data, verbose=True, fmt=fmt), _data=data)
            assert "Alpha" in json.dumps(rendered["buttons"])
            present_sections(ctx, name, rendered)
            assert "Alpha" not in json.dumps(rendered["buttons"]), (name, fmt)
            assert rendered["_closed_sections"]


def test_number_in_closed_section_is_refused_and_points_to_sections():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    refused = act(ctx, "1")
    assert refused["reason"] == "section_closed"
    assert refused["section"] == "LIST"
    assert refused["error"] == ('Did not act: 1 is in the closed section "LIST". '
                                'Call the CLI `sections show "LIST"` command to see it.')
    assert acted(ctx) == ["Weapons"]
    # state folds too: the number stays refused until a reply shows the row.
    assert LIST_CLOSED in render_tool_result_text(handle_tool(ctx, "state", {}))
    assert act(ctx, "1")["reason"] == "section_closed"
    sections(ctx, show="LIST")
    out = act(ctx, "1")
    assert out.get("reason") != "section_closed"
    assert acted(ctx)[-1] == "Alpha"


def test_exact_label_in_closed_section_acts_and_partial_label_is_refused():
    items = ("Sword drills", "Archery")
    ctx = session(*(chooser(name, items=items, list_collapse="closed") for name in GROUPS))
    sections(ctx, close="GROUPS")
    act(ctx, "Weapons")
    partial = act(ctx, "Sword")
    assert partial["reason"] == "section_closed"
    assert partial["section"] == "LIST"
    assert "'Sword' is in the closed section \"LIST\"" in partial["error"]
    out = act(ctx, "Lore")
    assert out.get("reason") is None
    assert acted(ctx)[-1] == "Lore"
    out = act(ctx, "Archery")
    assert out.get("reason") is None
    assert acted(ctx)[-1] == "Archery"


def test_names_match_the_displayed_header():
    # Terminal control text in a header is not displayed, so it is not part
    # of the name either.
    header = "\x1b[31mLIST\x1b[0m"
    ctx = session(chooser(list_header=header), chooser("Weapons", list_header=header))
    assert sections(ctx, close="LIST").get("reason") is None
    out = act(ctx, "Weapons")
    assert LIST_CLOSED in out["buttons"]


def test_folded_rendering_forms():
    rows = {"demo": [{"label": "A", "display_index": 1}, {"label": "B", "display_index": 2}]}
    extra = {"demo": {"header": "DEMO"}}
    assert format_categorized_buttons(rows, extra, folded={"demo": {
        "title": "DEMO", "lines": ["2 items"]}}) == "--- DEMO (closed) ---\n2 items"
    assert format_categorized_buttons(rows, extra, folded={"demo": {"title": "DEMO", "rows": True}}) == (
        "--- DEMO (closed) ---\n  1: A\n  2: B")
    assert format_categorized_buttons(rows, extra, folded={"demo": "changed"}) == (
        "--- DEMO (closed; changed) ---\n  1: A\n  2: B")


def test_retry_tables_compare_only_rows_the_reader_was_shown():
    from vnflight.presented_table import tables_equivalent
    row = lambda number, label: {"number": number, "label": label, "source": "button",
                                 "section": "buttons", "id": label}
    shown = {"controls": [row(3, "Done")], "interactions": [],
             "closed_sections": [{"section": "LIST", "members": [
                 {"number": 1, "id": "Alpha", "label": "Alpha"},
                 {"number": 2, "id": "Beta", "label": "Beta"}]}]}
    frozen = {"controls": [row(1, "Alpha"), row(2, "Beta"), row(3, "Done")], "interactions": []}
    assert tables_equivalent(shown, frozen, 3)
    assert not tables_equivalent(dict(shown, closed_sections=[]), frozen, 3)


def test_section_view_round_trips_through_json_and_drops_malformed_rows():
    class Client:
        pass
    client = Client()
    restore_section_view(client, json.loads(json.dumps({
        "open": {"game": {"list": False, "bad": "yes"}}, "seen": {"game": {"demo_list": "abc", "bad": 1}},
        "reveal": {"game": {"demo_list": True, "bad": "x"}}, "last": {"game": {}}})))
    assert client.section_view == {"open": {"game": {"list": False}}, "seen": {"game": {"demo_list": "abc"}},
                                   "reveal": {"game": {"demo_list": True}}}
    restore_section_view(client, "garbage")
    assert client.section_view == {"open": {}, "seen": {}, "reveal": {}}


# --- the sections tool --------------------------------------------------


def test_show_lists_rows_without_clicking_and_makes_their_numbers_work():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"),
                  chooser("Lore", list_collapse="closed"))
    act(ctx, "Weapons")
    shown = sections(ctx, show="list")
    assert acted(ctx) == ["Weapons"]
    assert shown["buttons"] == "--- LIST (closed) ---\n  1: Alpha\n  2: Beta"
    assert [row["number"] for row in shown["controls"]] == [1, 2]
    assert "note" not in shown
    # show changes no preference: the next act reply folds it again.
    assert ctx.client.section_view["open"][""] == {}
    out = act(ctx, "2")
    assert out.get("reason") is None
    assert acted(ctx)[-1] == "Beta"
    assert LIST_CLOSED in out["buttons"]


def test_show_keeps_the_numbers_the_last_reply_showed():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"),
                  chooser("Lore", list_collapse="closed"))
    act(ctx, "Weapons")
    sections(ctx, show="LIST")
    assert [row["number"] for row in ctx.client.presented_decision["controls"]] == [1, 2, 3]
    assert not ctx.client.presented_decision.get("closed_sections")
    act(ctx, "3")
    assert acted(ctx)[-1] == "Done"


def test_show_of_an_open_section_uses_its_normal_header_and_several_names():
    ctx = session(chooser(), chooser("Weapons"))
    act(ctx, "Weapons")
    shown = sections(ctx, show=["LIST", "GROUPS"])
    assert shown["buttons"] == (
        '--- GROUPS (act "Group: <name>") ---\n'
        "  Faith  |  Weapons (selected)  |  Lore\n\n"
        "--- LIST ---\n  1: Alpha\n  2: Beta")
    assert acted(ctx) == ["Weapons"]


def test_sections_never_clicks_a_button_named_like_the_section():
    screen = chooser(list_collapse="closed", items=("LIST", "Beta"))
    ctx = session(screen, chooser("Weapons", items=("LIST", "Beta"), list_collapse="closed"))
    act(ctx, "Weapons")
    shown = sections(ctx, show="LIST")
    assert acted(ctx) == ["Weapons"]
    assert shown["buttons"] == "--- LIST (closed) ---\n  1: LIST\n  2: Beta"
    sections(ctx, open="LIST")
    sections(ctx, close="LIST")
    assert acted(ctx) == ["Weapons"]


def test_act_on_a_section_name_clicks_the_button_with_that_label():
    # act knows no section names: "LIST" is the button List.
    ctx = session(*(chooser(name, items=("List", "Beta")) for name in GROUPS))
    act(ctx, "Weapons")
    out = act(ctx, "LIST")
    assert acted(ctx) == ["Weapons", "List"]
    assert out.get("reason") is None


def test_after_the_screen_moved_on_show_lists_only_current_rows_and_clicks_nothing():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    # The game moves on without an act from this reader.
    ctx.client.state = lambda: _scraped_button_state(
        chooser("Lore", items=("LIST", "Gamma"), list_collapse="closed"))
    shown = sections(ctx, show="LIST")
    assert acted(ctx) == ["Weapons"]
    assert shown["buttons"] == "--- LIST (closed) ---\n  1: LIST\n  2: Gamma"
    # Only the rows shown here are numbered; Done (3) was read on the old screen.
    assert [row["number"] for row in ctx.client.presented_decision["controls"]] == [1, 2]
    act(ctx, "2")
    assert acted(ctx)[-1] == "Gamma"


def test_show_after_the_table_was_cleared_numbers_only_its_rows():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    ctx.client.presented_decision = None
    shown = sections(ctx, show="LIST")
    assert shown["buttons"] == "--- LIST (closed) ---\n  1: Alpha\n  2: Beta"
    assert [row["number"] for row in ctx.client.presented_decision["controls"]] == [1, 2]


def test_open_persists_and_shows_rows():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"),
                  chooser("Lore", list_collapse="closed"))
    act(ctx, "Weapons")
    opened = sections(ctx, open="LIST")
    assert opened["buttons"] == "--- LIST ---\n  1: Alpha\n  2: Beta"
    assert ctx.client.section_view["open"][""] == {"list": True}
    act(ctx, "1")
    assert acted(ctx)[-1] == "Alpha"
    restored = type("Client", (), {})()
    restore_section_view(restored, json.loads(json.dumps(ctx.client.section_view)))
    assert restored.section_view["open"][""] == {"list": True}


def test_close_refuses_for_a_never_collapsible_section():
    ctx = session(chooser(group_collapse="never"), chooser("Weapons", group_collapse="never"))
    refused = sections(ctx, close=["LIST", "GROUPS"])
    assert refused["reason"] == "section_always_shown"
    assert refused["error"] == '"GROUPS" is always shown; it cannot be closed.'
    # A refusal changes nothing, not even the names before it.
    assert not getattr(ctx.client, "section_view", {"open": {}})["open"].get("")
    out = act(ctx, "Weapons")
    assert "Faith  |  Weapons (selected)  |  Lore" in out["buttons"]
    assert "--- LIST ---" in out["buttons"]


def test_unknown_name_lists_the_screen_sections():
    ctx = session(chooser(), chooser("Weapons"))
    refused = sections(ctx, show="missing")
    assert refused["reason"] == "unknown_section"
    assert refused["error"] == ('No section named "missing" on this screen. '
                                'Its sections: "GROUPS", "LIST", "OTHER".')
    assert acted(ctx) == []


@pytest.mark.parametrize("name", ["PICKS", "PICKS (morning)", "PICKS (afternoon)"])
def test_a_short_name_shared_by_two_sections_asks_for_the_full_name(name):
    def page(selected):
        screen = chooser(selected, list_collapse="closed", group_collapse="closed",
                         list_header="PICKS (afternoon)")
        screen["game_state"]["button_categories"]["demo_groups"]["header"] = "PICKS (morning)"
        return screen

    ctx = session(page("Faith"), page("Weapons"))
    shown = act(ctx, "Weapons")
    assert "PICKS (morning)" in shown["buttons"] and "PICKS (afternoon)" in shown["buttons"]
    result = sections(ctx, show=name)
    assert acted(ctx) == ["Weapons"]
    if name == "PICKS":
        assert result["reason"] == "ambiguous_section"
        assert result["error"] == ('"PICKS" names more than one section: '
                                   '"PICKS (morning)", "PICKS (afternoon)". Use the full name.')
    else:
        assert result["buttons"].startswith("--- {} (closed) ---".format(name))


def test_open_and_close_of_one_section_refuse():
    ctx = session(chooser())
    refused = sections(ctx, open="LIST", close="list")
    assert refused["reason"] == "invalid_arguments"
    assert refused["error"] == '"LIST" cannot be both opened and closed.'


def test_a_screen_without_sections_refuses():
    ctx = session({"status": "running", "game_state": {"screen_buttons": []}})
    refused = sections(ctx, show="LIST")
    assert refused["reason"] == "no_sections"
    assert refused["error"] == "The current screen shows no sections; nothing was shown or changed."


@pytest.mark.parametrize("value", ["", "  ", [], ["", " "]])
def test_empty_section_arguments_count_as_absent(value):
    assert section_arguments({"close": value}) == ({}, None)
    ctx = session(chooser())
    refused = sections(ctx, close=value)
    assert refused["reason"] == "invalid_arguments"
    assert refused["error"] == "Name a section to show, open or close."


@pytest.mark.parametrize("value", [3, ["LIST", 4], ["x" * 201], {"LIST": True}, ["x"] * 33])
def test_invalid_section_arguments_refuse(value):
    assert section_arguments({"show": value})[1]
    ctx = session(chooser())
    out = sections(ctx, show=value)
    assert out["reason"] == "invalid_arguments"
    assert out["error"] == "show must be a section name or a list of section names, as their headers read."


def test_a_sections_reply_has_no_action_verdict_in_json_or_text():
    from vnflight.mcp import _mcp_result_text
    ctx = session(chooser(), chooser("Weapons"))
    act(ctx, "Weapons")
    shown = sections(ctx, show="LIST", format="json")
    assert shown["buttons"] == {"demo_list": ["Alpha", "Beta"]}
    public = json.loads(_mcp_result_text("sections", {"show": "LIST", "format": "json"}, shown, "text"))
    assert "action_outcome" not in public and "execution_applied" not in public
    assert [row["number"] for row in public["controls"]] == [1, 2]
    text = _mcp_result_text("sections", {"show": "LIST"}, sections(ctx, open="LIST"), "text")
    assert text == 'Replies show "LIST" in full from now on.\n\n--- LIST ---\n  1: Alpha\n  2: Beta'
    assert acted(ctx) == ["Weapons"]


def test_the_cli_sections_command_and_the_mcp_tool():
    from vnflight import mcp
    from vnflight.cli import build_parser
    args = build_parser().parse_args(["sections", "close", "MAP", "TOPICS"])
    assert args.action == "close" and args.names == ["MAP", "TOPICS"]
    with pytest.raises(SystemExit):
        build_parser().parse_args(["sections", "toggle", "MAP"])
    with pytest.raises(SystemExit):
        build_parser().parse_args(["act", "3", "--close", "MAP"])
    tools = {tool["name"]: tool for tool in mcp._TOOLS}
    assert set(tools["sections"]["parameters"]["properties"]) == {"show", "open", "close", "format"}
    assert not {"open", "close", "toggle"} & set(tools["act"]["parameters"]["properties"])
    assert "(closed)" not in tools["act"]["description"]
    assert "without clicking anything" in tools["sections"]["description"]
    choices = build_parser()._subparsers._group_actions[0].choices
    assert "without clicking anything" in choices["sections"].description


# --- a sections reply adds only what it delivered ------------------------


def moved_on(ctx, screen):
    ctx.client.state = lambda: _scraped_button_state(screen)


def test_after_the_screen_moved_on_unshown_sections_count_as_folded():
    items = ("Sword drills", "Archery")
    ctx = session(chooser(items=items), chooser("Weapons", items=items))
    act(ctx, "Weapons")
    moved_on(ctx, chooser("Lore", items=("Sword dance", "Archery")))
    sections(ctx, show="OTHER")
    partial = act(ctx, "Sword")
    assert partial["reason"] == "section_closed" and partial["section"] == "LIST"
    number = act(ctx, "2")
    assert number["reason"] == "section_closed" and number["section"] == "LIST"
    assert acted(ctx) == ["Weapons"]
    act(ctx, "3")
    assert acted(ctx)[-1] == "Done"


def test_compact_rows_alone_replace_the_stale_table():
    ctx = session(chooser(), chooser("Weapons"))
    act(ctx, "Weapons")
    moved_on(ctx, chooser("Lore", items=("Gamma", "Delta")))
    shown = sections(ctx, show="GROUPS")
    assert "Lore (selected)" in shown["buttons"] and shown["controls"] == []
    assert ctx.client.presented_decision["controls"] == []
    refused = act(ctx, "1")
    assert refused["reason"] == "section_closed"
    assert acted(ctx) == ["Weapons"]


def test_an_unshown_choice_menu_on_a_new_screen_leaves_no_table():
    ctx = session(chooser(), chooser("Weapons"))
    act(ctx, "Weapons")
    menu = chooser("Lore")
    menu["pending_request"] = {"type": "choice", "id": "menu-1", "choices": [
        {"label": "Leave", "index": 0}, {"label": "Stay", "index": 1}]}
    moved_on(ctx, menu)
    sections(ctx, show="LIST")
    assert ctx.client.presented_decision is None
    refused = act(ctx, "1")
    assert refused.get("reason") is not None
    assert acted(ctx) == ["Weapons"]


def test_a_sections_read_leaves_the_last_shown_decision():
    ctx = session(chooser(), chooser("Weapons"))
    act(ctx, "Weapons")
    before = copy.deepcopy(ctx.client.last_shown_decision)
    moved_on(ctx, chooser("Lore", items=("Gamma", "Delta")))
    sections(ctx, show="LIST")
    assert ctx.client.last_shown_decision == before


@pytest.mark.parametrize("arguments", [{"open": "LIST", "toggle": "GROUPS"}, {"shw": "LIST"}])
def test_unknown_arguments_refuse_and_change_nothing(arguments):
    from vnflight import mcp
    ctx = session(chooser())
    refused = sections(ctx, **arguments)
    assert refused["reason"] == "invalid_arguments"
    assert refused["error"].startswith("Unknown argument ")
    assert refused["error"].endswith("; sections takes show, open and close.")
    assert not getattr(ctx.client, "section_view", {"open": {}})["open"].get("")
    schema = next(tool for tool in mcp._TOOLS if tool["name"] == "sections")["parameters"]
    assert schema["additionalProperties"] is False


def test_a_carried_row_the_game_rebound_is_refused_by_number_and_abbreviation():
    def page(revision):
        state = _scraped_button_state(chooser(items=("Copper cup", "Chalk")))
        for row in state["game_state"]["interactions"]:
            if row.get("label") == "Copper cup":
                row["binding_revision"] = revision
        return state

    ctx = session(chooser())
    ctx.client.state = lambda: page(1)
    handle_tool(ctx, "state", {})
    ctx.client.state = lambda: page(2)
    shown = sections(ctx, show="OTHER")
    assert shown["buttons"] == "--- OTHER ---\n  3: Done"
    number = act(ctx, "1")
    assert number["reason"] == "section_changed"
    assert number["error"] == ('Did not act: 1 in "LIST" changed since it was shown. '
                               'Call the CLI `sections show "LIST"` command to see it.')
    assert act(ctx, "Copper")["reason"] == "section_changed"
    act(ctx, "2")
    assert acted(ctx) == ["Chalk"]
    sections(ctx, show="LIST")
    act(ctx, "1")
    assert acted(ctx)[-1] == "Copper cup"


def test_rows_no_table_grants_say_a_full_read_is_needed():
    from vnflight.tool_text import render_tool_text
    ctx = session(chooser(), chooser("Weapons"))
    act(ctx, "Weapons")
    menu = chooser("Lore")
    menu["pending_request"] = {"type": "choice", "id": "menu-2", "choices": [
        {"label": "Leave", "index": 0}, {"label": "Stay", "index": 1}]}
    moved_on(ctx, menu)
    shown = sections(ctx, show="LIST")
    assert "controls" not in shown
    assert render_tool_text("sections", shown).endswith(
        "These numbers are not confirmed for the current menu. "
        "Run the CLI `state` command before choosing by number.")


# --- every kind of row keeps the action the reader was shown -------------


def revised(revision, kind):
    """A chooser whose Copper row (a numbered LIST row, a compact GROUPS row
    or a choice, under a new or the same request) acts differently in each
    revision, under the same label. The bridge decision is rebuilt from the
    revised rows, as the bridge does."""
    from test_handlers import _state_with_decision
    if kind.startswith("choice"):
        screen = chooser(items=("Iron pot", "Chalk"))
        screen["pending_request"] = {
            "type": "choice", "id": "menu-{}".format(revision if kind == "choice" else 1),
            "choices": ["Copper door", "Leave"]}
    else:
        screen = chooser(items=("Copper cup", "Chalk") if kind == "numbered" else ("Iron pot", "Chalk"))
    if kind == "compact":
        for row in screen["game_state"]["screen_buttons"]:
            if row["label"] == "Faith":
                row["label"] = "Copper bell"
    state = _scraped_button_state(screen)
    for row in state["game_state"]["interactions"]:
        if str(row.get("display_label") or row.get("label")).startswith("Copper"):
            row["binding_revision"] = revision
    state.pop("decision", None)
    return _state_with_decision(state)


ROW = {"numbered": ("1", "Copper", "Copper cup", "LIST"),
       "compact": (None, "Copper", "Copper bell", "GROUPS"),
       "choice": ("1", "Copper", "Copper door", None),
       "choice_same": ("1", "Copper", "Copper door", None)}


@pytest.mark.parametrize("read", ["unrelated", "own"])
@pytest.mark.parametrize("kind, how", [(kind, how) for kind in sorted(ROW)
                                       for how in ("number", "abbreviation", "exact")
                                       if how != "number" or ROW[kind][0] is not None])
def test_a_row_changed_after_it_was_shown_needs_its_own_read(kind, read, how):
    number, abbreviation, exact, section = ROW[kind]
    ctx = session(chooser())
    ctx.client.state = lambda: revised(1, kind)
    shown = handle_tool(ctx, "state", {})
    assert exact in json.dumps(shown.get("buttons")) + json.dumps(shown.get("pending"))
    ctx.client.state = lambda: revised(2, kind)
    if read == "unrelated":
        sections(ctx, show="OTHER")
    elif section:
        sections(ctx, show=section)
    else:
        handle_tool(ctx, "state", {})  # A choice is in no section: a full read shows it.
    target = {"number": number, "abbreviation": abbreviation, "exact": exact}[how]
    result = act(ctx, target)
    if read == "own" or how == "exact":
        # The reader read the row as it is now, or named it whole: an exact
        # label resolves against the live decision by design.
        assert acted(ctx) and result.get("reason") is None, result
    else:
        assert acted(ctx) == [], result
        assert result.get("reason"), result


# --- act, wait and state share one fold rule -----------------------------


def waiting_client(screen):
    from test_handlers import MockClient
    client = MockClient()
    client._state = _scraped_button_state(screen)
    client._game_state = client._state["game_state"]
    client._act_result = {"ok": True, "success": True, "resolved_as": "button", "interaction_type": "other"}
    return HandlerContext(client=client)


@pytest.mark.parametrize("tool", ["wait", "state"])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_wait_and_state_fold_an_adapter_closed_section(tool, fmt):
    ctx = waiting_client(chooser(list_collapse="closed"))
    params = {"timeout": 1, "format": fmt} if tool == "wait" else {"format": fmt}
    reply = handle_tool(ctx, tool, params)
    if fmt == "text":
        assert LIST_CLOSED in reply["buttons"] and "Alpha" not in reply["buttons"]
    else:
        assert "demo_list" not in reply["buttons"]
        assert reply["closed_sections"] == [{"section": "LIST", "items": 2, "selected": []}]
    assert [row["number"] for row in reply["controls"]] == [3]
    refused = act(ctx, "1")
    assert refused["reason"] == "section_closed"
    assert act(ctx, "Alph")["reason"] == "section_closed"
    shown = sections(ctx, show="LIST", format=fmt)
    assert shown["buttons"] == ("--- LIST (closed) ---\n  1: Alpha\n  2: Beta" if fmt == "text"
                                else {"demo_list": ["Alpha", "Beta"]})
    act(ctx, "1")
    assert acted(ctx) == ["Alpha"]


def test_a_preference_set_after_one_tool_holds_in_the_others():
    ctx = waiting_client(chooser())
    assert "--- LIST ---\n  1: Alpha" in handle_tool(ctx, "state", {})["buttons"]
    sections(ctx, close="LIST")
    assert LIST_CLOSED in handle_tool(ctx, "wait", {"timeout": 1})["buttons"]
    assert LIST_CLOSED in handle_tool(ctx, "state", {})["buttons"]
    sections(ctx, open="LIST")
    assert "--- LIST ---\n  1: Alpha" in handle_tool(ctx, "wait", {"timeout": 1})["buttons"]


def test_a_changed_section_is_reshown_once_across_tools():
    ctx = waiting_client(chooser(list_collapse="closed"))
    assert LIST_CLOSED in handle_tool(ctx, "state", {})["buttons"]
    ctx.client._state = _scraped_button_state(chooser(items=("Gamma", "Delta"), list_collapse="closed"))
    changed = handle_tool(ctx, "wait", {"timeout": 1})["buttons"]
    assert "--- LIST (closed; changed) ---\n  1: Gamma\n  2: Delta" in changed
    assert LIST_CLOSED in handle_tool(ctx, "state", {})["buttons"]


def test_a_choice_menu_never_folds():
    screen = chooser(list_collapse="closed")
    screen["pending_request"] = {"type": "choice", "id": "menu-1", "choices": ["Leave", "Stay"]}
    ctx = waiting_client(screen)
    reply = handle_tool(ctx, "state", {"brief": False})
    assert "Leave" in str(reply.get("pending")) and "Stay" in str(reply.get("pending"))


def test_rows_listed_without_a_table_are_listed_again_by_the_read_it_points_to():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    menu = chooser("Lore", list_collapse="closed")
    menu["pending_request"] = {"type": "choice", "id": "menu-2", "choices": ["Leave", "Stay"]}
    moved_on(ctx, menu)
    shown = sections(ctx, show="LIST")
    assert "controls" not in shown and shown.get("binding_guidance")
    page = handle_tool(ctx, "state", {"brief": False})
    listed = render_tool_result_text(page)
    assert "Alpha" in listed and "Beta" in listed
    # Once: the reply after that folds the section again.
    again = render_tool_result_text(handle_tool(ctx, "state", {"brief": False}))
    assert "Alpha" not in again


def test_every_screen_returning_reply_folds():
    from vnflight.sections import FOLDING_TOOLS
    assert set(FOLDING_TOOLS) == {"act", "wait", "state", "load", "back", "back_all", "input_text",
                                  "adjust", "drag", "advance", "rewind", "replay"}
    raw = _scraped_button_state(chooser("Weapons", list_collapse="closed"))
    data = build_state_data(raw)
    ctx = session(chooser(list_collapse="closed"))
    for name in FOLDING_TOOLS:
        rendered = dict(format_state_text(data, verbose=True), _data=data)
        present_sections(ctx, name, rendered)
        assert LIST_CLOSED in rendered["buttons"], name
    rendered = dict(format_state_text(data, verbose=True), _data=data)
    present_sections(ctx, "sections", rendered)
    assert "Alpha" in rendered["buttons"]


def test_cli_choices_json_keeps_folded_sections(monkeypatch, capsys):
    from vnflight import cli
    result = {"buttons": {}, "closed_sections": [{"section": "LEVERS", "items": 1, "selected": []}],
              "controls": [], "_data": {}}
    monkeypatch.setattr(cli, "_make_session", lambda args, state: type("S", (), {})())
    monkeypatch.setattr(cli, "_cli_context", lambda session, args: None)
    monkeypatch.setattr(cli, "handle_tool", lambda ctx, name, params: dict(result))
    monkeypatch.setattr(cli, "_slot_access_denied", lambda session: False)
    monkeypatch.setattr(cli, "_save_session", lambda *a, **k: None)
    seen = {}
    monkeypatch.setattr(cli, "_emit_cli_result", lambda args, visible, **kw: seen.update(visible) or 0)
    cli.cmd_choices(type("A", (), {"json": True, "quiet": False})(), None)
    assert seen["closed_sections"] == result["closed_sections"]
    assert "text" not in seen


def _idless_compass():
    """Two id-less rows, each with a native binding revision, in two sections:
    PATHS 1 North, OTHER 2 South."""
    from test_handlers import _state_with_decision
    buttons = [{"label": "North", "screen": "compass", "_category": "demo_paths", "actions": ["SetField"]},
               {"label": "South", "screen": "compass", "actions": ["SetField"]}]
    state = _scraped_button_state({"status": "running", "game_state": {
        "button_categories": {"demo_paths": {"header": "PATHS"}}, "screen_buttons": buttons}})
    for key in ("interactions", "screen_buttons"):
        for row in state["game_state"].get(key) or ():
            row.pop("id", None)
            if key == "interactions":
                row["binding_revision"] = "rev-" + row["display_label"]
    state.pop("decision", None)
    return _state_with_decision(state)


@pytest.mark.parametrize("target", ["1", "2"])
def test_a_number_on_id_less_rows_with_revisions_finds_its_own_shown_row(target):
    ctx = session({})
    ctx.client.state = _idless_compass
    shown = handle_tool(ctx, "state", {})
    assert "1: North" in shown["buttons"] and "2: South" in shown["buttons"]
    result = act(ctx, target)
    assert result.get("reason") is None, result
    assert acted(ctx) == [{"1": "North", "2": "South"}[target]]


def test_open_known_section_even_when_second_section_is_not_on_screen():
    ctx = session(chooser(list_collapse="closed"))
    out = sections(ctx, open=["LIST", "Evening classes"])
    assert "1: Alpha" in out["buttons"]
    assert "LIST" in out["note"] and "Evening classes" in out["note"]


@pytest.mark.parametrize("other", ["show", "close"])
def test_missing_open_keeps_other_section_actions(other):
    ctx = session(chooser(list_collapse="open"))
    out = sections(ctx, open=["Evening classes", "Evening classes"], **{other: "LIST"})
    assert out["note"].count("Evening classes") == 1
    if other == "show":
        assert "1: Alpha" in out["buttons"]
    else:
        assert "fold" in out["note"] and "LIST" in out["note"]


def test_two_unbound_section_reads_both_expand_on_next_read():
    ctx = session(
        chooser(list_collapse="closed", group_collapse="closed"),
        chooser("Weapons", list_collapse="closed", group_collapse="closed"),
    )
    act(ctx, "Weapons")
    current = chooser("Lore", list_collapse="closed", group_collapse="closed")
    current["pending_request"] = {"type": "choice", "id": "menu-2", "choices": ["Leave", "Stay"]}
    moved_on(ctx, current)
    assert sections(ctx, show="LIST").get("binding_guidance")
    sections(ctx, show="GROUPS")
    page = handle_tool(ctx, "state", {})
    assert "Alpha" in page["buttons"] and "Faith" in page["buttons"], page["buttons"]
