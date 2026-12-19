import pytest
from test_handlers import _scraped_button_state
from test_tree_sections import act, acted
from vnflight import handlers
from test_sections_hidden_annotation import context


@pytest.mark.parametrize("label", ["Copper lever", "Use: Copper lever", "1: Copper lever"])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_visible_compact_label(label, fmt):
    page = {"status":"running", "game_state":{"screen_buttons":[
        dict(id="nav-test-id", label=label, screen="store", _category="navigation", actions=["SetField"]),
        dict(id="help", label="Help", screen="store", _category="other", actions=["SetField"])]}}
    ctx = context(_scraped_button_state(page))
    reply = handlers.handle_tool(ctx, "state", {"brief":False, "format":fmt})
    assert label in str(reply["buttons"])
    r = act(ctx, "Copper", wait=False)
    assert acted(ctx) == ["nav-test-id"], (r.get("reason"), reply["buttons"])

