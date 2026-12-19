import copy
import json

import pytest
from test_tree_sections import act, acted, chooser, sections, session
from vnflight.handlers import handle_tool


def test_repeated_section_read_is_idempotent():
    ctx = session(chooser(list_collapse="closed"), chooser("Weapons", list_collapse="closed"))
    act(ctx, "Weapons")
    states = []
    for _ in range(10):
        sections(ctx, show="OTHER")
        states.append(copy.deepcopy(ctx.client.presented_decision))
    counts = [len(t["closed_sections"]) for t in states]
    assert states[0] == states[-1], counts


@pytest.mark.parametrize("section", [None, "OTHER", "NAVIGATION"])
def test_quiet_wait_does_not_authorize_an_omitted_navigation_row(section):
    from test_handlers import MockClient, _scraped_button_state
    from vnflight.handlers import HandlerContext

    page = chooser()
    page["game_state"]["screen_buttons"].append(
        dict(label="Copper compass", screen="chooser", _category="navigation", actions=["SetField"]))
    client = MockClient()
    client.presented_decision = None
    client._state = _scraped_button_state(page)
    client._game_state = client._state["game_state"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    ctx = HandlerContext(client=client)
    client.state()  # The bridge client's internal poll before wait renders its reply.
    first = handle_tool(ctx, "wait", {"timeout":1, "format":"quiet"})
    assert "Done" in first.get("buttons", ""), first
    assert "Copper compass" not in first["buttons"]
    assert "Copper compass" not in str(first.get("controls"))
    if section:
        shown = sections(ctx, show=section)
        assert ("Copper compass" in shown["buttons"]) == (section == "NAVIGATION")
    result = act(ctx, "Copper", wait=False)
    assert acted(ctx) == (["Copper compass"] if section == "NAVIGATION" else []), (
        acted(ctx), result.get("reason"))
