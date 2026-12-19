"""A table's evidence is the rows its reply printed, as the renderer recorded them.

Whatever the format, folding, categories or labels (duplicates across
sections, labels holding ":", "|", "-" or "(", annotations), a row is
delivered exactly when the block that holds it was printed unfolded, and an
abbreviation of a row the reply did not print refuses
(docs/DESIGN_TREE_SECTIONS.md).
"""
import json

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from test_handlers import MockClient, _scraped_button_state
from test_tree_sections import act, acted, chooser, session
from vnflight.format import get_category_meta
from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text, strip_internal_result_fields

pytestmark = pytest.mark.usefixtures("simulated_story_time")


def rows(navigation, duplicate, info, slider, odd):
    """(id, label, category) of every button on the screen."""
    out = [("Cedar", "Cedar", "demo_groups"),
           ("daisy", "10:00 Daisy" if odd else "Daisy", "demo_groups"),
           ("Alder", "Alder", "demo_list"),
           ("Birch", "Birch (sharp) | x" if odd else "Birch", "demo_list"),
           ("Done", "Done", "other")]
    if navigation:
        out.append(("Elmwood", "Elmwood", "navigation"))
    if duplicate:
        out.append(("nav-alder", "Alder", "navigation"))  # The same label as a LIST row.
    if info:
        out.append(("Fern", "Fern", "info"))
    if slider:
        out.append(("Juniper", "Juniper", "adjustments"))
    return out


def screen(spec, fold, selected=None):
    page = chooser(selected=None, items=(), list_collapse="closed" if fold else None)
    page["game_state"]["screen_buttons"] = [
        dict(id=row_id, label=label, screen="chooser", _category=category, actions=["SetField"],
             is_selected=row_id == selected,
             **({"annotation": "keen"} if row_id == "Alder" else {}),
             **({"type": "bar", "operations": ["adjust"]} if category == "adjustments" else {}))
        for row_id, label, category in spec]
    return page


def block_printed(result, fmt, category, extra):
    """Whether the reply printed a category's rows: its unfolded block."""
    if fmt == "json":
        return category in (strip_internal_result_fields(result).get("buttons") or {})
    meta, _ = get_category_meta(extra)
    header = meta.get(category, (category.upper(), None, False))[0]
    return "--- {} ---".format(header) in render_tool_result_text(result)


@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(fmt=st.sampled_from(["text", "quiet", "json"]), tool=st.sampled_from(["act", "wait", "state"]),
       fold=st.booleans(), navigation=st.booleans(), duplicate=st.booleans(), info=st.booleans(),
       slider=st.booleans(), odd=st.booleans())
def test_delivered_rows_are_exactly_the_printed_rows(fmt, tool, fold, navigation, duplicate, info, slider, odd):
    spec = rows(navigation, duplicate, info, slider, odd)
    if tool == "act":
        # An act reply shows the screen when the act changed it.
        page = screen(spec, fold, selected="Cedar")
        ctx = session(screen(spec, fold), page, page, page)
        result = act(ctx, "Cedar", format=fmt)
    else:
        page = screen(spec, fold)
        client = MockClient()
        client._state = _scraped_button_state(page)
        client._game_state = client._state["game_state"]
        client._act_result = dict(ok=True, success=True, execution_applied=True)
        ctx = HandlerContext(client=client)
        params = {"timeout": 1, "format": fmt} if tool == "wait" else {"format": fmt, "brief": False}
        result = handle_tool(ctx, tool, params)
    table = ctx.client.presented_decision
    assert isinstance(table, dict), result
    extra = page["game_state"]["button_categories"]
    delivered = {row.get("id") for row in table["interactions"]}
    for row_id, label, category in spec:
        assert (row_id in delivered) == block_printed(result, fmt, category, extra), (
            row_id, category, fmt, tool, fold, render_tool_result_text(result))
    before = list(acted(ctx))
    for row_id, label, category in spec:
        if (block_printed(result, fmt, category, extra) or row_id in ("Done", "Juniper")
                or any(other != row_id and other_label == label for other, other_label, _ in spec)):
            continue  # Printed, acted whole, or a duplicate label another row prints.
        refused = act(ctx, label[:3], wait=False)  # An abbreviation, never the whole label.
        assert acted(ctx) == before, (row_id, fmt, tool, refused)


@pytest.mark.parametrize("brief", [True, False])
@pytest.mark.parametrize("tool", ["state", "wait"])
def test_quiet_omits_navigation_and_info_for_state_as_for_wait(tool, brief):
    page = screen(rows(navigation=True, duplicate=False, info=True, slider=False, odd=False), fold=False)
    text = {}
    for fmt in ("text", "quiet"):
        client = MockClient()
        client._state = _scraped_button_state(page)
        client._game_state = client._state["game_state"]
        params = {"timeout": 1, "format": fmt} if tool == "wait" else {"format": fmt, "brief": brief}
        text[fmt] = render_tool_result_text(handle_tool(HandlerContext(client=client), tool, params))
    assert "--- NAVIGATION ---" in text["text"] and "--- INFO ---" in text["text"]
    assert "--- NAVIGATION ---" not in text["quiet"] and "--- INFO ---" not in text["quiet"]



@pytest.mark.parametrize("section", ["NAVIGATION", "INFO"])
def test_quiet_sections_can_still_show_a_quiet_hidden_section(section):
    page = screen(rows(navigation=True, duplicate=False, info=True, slider=False, odd=False), fold=False)
    client = MockClient()
    client._state = _scraped_button_state(page)
    client._game_state = client._state["game_state"]
    result = handle_tool(HandlerContext(client=client), "sections", {"show": [section], "format": "quiet"})
    assert result.get("reason") != "unknown_section", result
    assert section in render_tool_result_text(result)
