import pytest
from test_handlers import MockClient, MockWaitResult, _scraped_button_state, _state_with_decision
from test_tree_sections import act, acted, sections
from vnflight import handlers
from vnflight.decision import decision_interactions

def context(raw):
    client = MockClient()
    client.presented_decision = None
    client._state = raw
    client._game_state = raw["game_state"]
    client._pending = raw.get("pending_request")
    client._wait_result = MockWaitResult(pending=client._pending)
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    client.state()
    return handlers.HandlerContext(client=client)

@pytest.mark.parametrize("with_input", [False, True])
@pytest.mark.parametrize("annotated", [False, True])
def test_hidden_navigation_cannot_borrow_another_rows_annotation(with_input, annotated):
    visible = dict(id="visible", label="Inspect", screen="panel", _category="other", actions=["Return"])
    if annotated:
        visible["annotation"] = "Copper lever"
    hidden = dict(id="navigation-item", label="Inspect \u2014 Copper lever", screen="panel",
                  _category="navigation", aliases=["Service passage"], actions=["SetField"])
    raw = {"status":"running", "game_state":{"screen_buttons":[visible, hidden]}}
    if with_input:
        raw["pending_request"] = dict(type="input_request", id="name-1", prompt="Your name?")
    ctx = context(_scraped_button_state(raw))
    result = handlers.handle_tool(ctx, "wait", {"timeout":1, "format":"quiet"})
    assert "Inspect" in result["buttons"] and "NAVIGATION" not in result["buttons"]
    assert {r["id"] for r in result["controls"]} == {"visible"}
    if with_input:
        assert "Your name?" in result["pending"], result.get("pending")
    final = act(ctx, "Service", wait=False)
    assert not acted(ctx), (acted(ctx), final.get("reason"), result["buttons"])

@pytest.mark.parametrize("section,label,category", [("INFO","Map legend","info"), ("OTHER","Check map","other")])
def test_pinned_choice_beside_separate_section(section,label,category):
    raw = {"status":"running", "pending_request": dict(type="choice_request", id="menu", choices=["Enter", "Leave"]),
           "game_state":dict(choices=["Enter","Leave"], interactions=[],
                             screen_buttons=[dict(label=label, id="map-row", screen="map", _category=category, actions=["NullAction" if category=="info" else "Show"])])}
    ctx = context(_state_with_decision(raw))
    pinned = [r for r in decision_interactions(ctx.client._state) if r.get("_request_only")]
    assert len(pinned) == 2, pinned
    # The menu owns the turn: state, like wait, lists it and not the screen's
    # other buttons; the sections tool shows those.
    page = handlers.handle_tool(ctx, "state", {})
    assert "1: Enter" in page["pending"] and label not in (page.get("buttons") or ""), (
        page.get("pending"), page.get("buttons"))
    part = sections(ctx,show=section)
    assert label in part["buttons"] and "pending" not in part
    reply = act(ctx,"1",wait=False)
    assert acted(ctx) == [1], (acted(ctx), reply)



