import pytest
from test_handlers import _scraped_button_state, MockClient
from test_tree_sections import act, acted, sections
from vnflight.handlers import HandlerContext, handle_tool


def setup_ctx():
    page = {"status":"running", "game_state":{
        "screen_buttons":[dict(label="Copper lever", screen="panel", id="lever",
            _category="lever_bank", actions=["SetField"])],
        "button_categories":{"lever_bank":{"header":"LEVERS", "collapse":"closed"}}}}
    client = MockClient()
    client.presented_decision = None
    client._state = _scraped_button_state(page)
    client._game_state = client._state["game_state"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    return HandlerContext(client=client)


@pytest.mark.parametrize("fmt", ["json","text"])
@pytest.mark.parametrize("tool", ["state","wait"])
@pytest.mark.parametrize("prior", [False, True])
def test_read_with_every_section_folded(tool, fmt, prior):
    ctx = setup_ctx()
    if prior:
        part = sections(ctx,show="LEVERS")
        assert "Copper lever" in part["buttons"]
    params = {"format":fmt, "timeout":1} if tool == "wait" else {"format":fmt}
    r = handle_tool(ctx, tool, params)
    if fmt == "json":
        assert r["closed_sections"][0]["section"] == "LEVERS" and not r["buttons"]
    else:
        assert "LEVERS (closed)" in r["buttons"]
    assert not r["controls"]
    rr = act(ctx,"1",wait=False)
    assert not acted(ctx) and rr.get("reason") == "section_closed", (acted(ctx), rr.get("reason"))
