import pytest

from test_tree_sections import act, acted, chooser, handle_tool, moved_on, sections, session


@pytest.mark.parametrize("close", [False, True])
def test_latest_request_controls_one_shot_reveal(close):
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    current = chooser("Lore", list_collapse="closed")
    current["pending_request"] = {"type": "choice", "id": "menu-2", "choices": ["Leave", "Stay"]}
    moved_on(ctx, current)
    assert sections(ctx, show="LIST").get("binding_guidance")
    if close:
        assert 'Replies fold "LIST" from now on.' in sections(ctx, close="LIST")["note"]
    page = handle_tool(ctx, "state", {})
    assert ("3: Alpha" in page["buttons"]) is (not close), page["buttons"]
    result = act(ctx, "3", wait=False)
    if close:
        assert result["reason"] == "section_closed" and "Alpha" not in acted(ctx)
    else:
        assert acted(ctx)[-1] == "Alpha"


def test_two_unbound_reads_both_expand_on_the_next_read():
    ctx = session(chooser(list_collapse="closed", group_collapse="closed"),
                  chooser("Weapons", list_collapse="closed", group_collapse="closed"))
    act(ctx, "Weapons")
    current = chooser("Lore", list_collapse="closed", group_collapse="closed")
    current["pending_request"] = {"type": "choice", "id": "menu-2", "choices": ["Leave", "Stay"]}
    moved_on(ctx, current)
    assert sections(ctx, show="LIST").get("binding_guidance")
    sections(ctx, show="GROUPS")  # Compact: no numbers, but listed without a table too.
    page = handle_tool(ctx, "state", {})
    assert "Alpha" in page["buttons"] and "Faith" in page["buttons"], page["buttons"]


def test_a_reveal_alone_lists_no_closed_sections_in_json():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    current = chooser("Lore", list_collapse="closed")
    current["pending_request"] = {"type": "choice", "id": "menu-2", "choices": ["Leave", "Stay"]}
    moved_on(ctx, current)
    sections(ctx, show="LIST")
    page = handle_tool(ctx, "state", {"format": "json"})
    assert "demo_list" in page["buttons"]
    assert "closed_sections" not in page
