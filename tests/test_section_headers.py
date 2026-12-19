import copy
from test_tree_sections import chooser, session, sections
from vnflight.handlers import handle_tool


def test_duplicate_adapter_header_cannot_silently_select_a_section():
    page = chooser()
    for category in page["game_state"]["button_categories"].values():
        category["header"] = "PICKS"
    ctx = session(page)
    screen = handle_tool(ctx, "state", {})
    assert screen["buttons"].count("--- PICKS ---") == 2
    before = copy.deepcopy(ctx.client.section_view)
    result = sections(ctx, open="PICKS")
    assert result.get("reason") and before == ctx.client.section_view, result
