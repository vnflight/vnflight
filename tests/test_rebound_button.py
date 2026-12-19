import pytest

from sdk_action_bindings import install
from test_modal_reachability import engine
from test_tooltip_widget_identity import composite_source
from vnflight import handlers
from vnflight.client import BridgeClient


@pytest.mark.parametrize("section", [None, "EXTRAS", "ITEMS"])
def test_unrelated_section_does_not_authorize_rebound_button(section):
    e = engine()
    sdk = install(e.ns)
    effects = []
    def use(item):
        effects.append(item)
    root = e.add("inventory", label="Use")
    root.child.action = sdk.Function(use, "Potion")
    composite_source(root.child, ("owned-revision.rpy", 10))
    e.add("tools", label="Help")
    e.publish()
    client = BridgeClient("http://127.0.0.1:1")

    def get(path, **kw):
        state = e.p.bridge.get_state()
        game = state["game_state"]
        # Two synthetic adapter sections. The identity and action behind
        # each row are those published by the shim fixture.
        for key in ("screen_buttons", "interactions"):
            for row in game[key]:
                row["_category"] = "items" if row.get("label", row.get("display_label")) == "Use" else "extras"
        game["button_categories"] = {"items": {"header": "ITEMS"}, "extras": {"header": "EXTRAS"}}
        return 200, {"/state": state, "/screen": {"screen": state["screen"]},
                     "/pending": {"pending": state["pending_request"]}, "/game-state": {"game_state": game}}[path]

    def post(path, cmd, **kw):
        result = e.ns["_vnf_cmd_act"]("act", dict(cmd["args"], nonce=cmd["nonce"]))
        assert not result or result.get("success") is not False, result
        return 200, dict(ok=True, success=True, action_id=1, transaction_state="accepted", pending=True)

    client._get, client._post = get, post
    ctx = handlers.HandlerContext(client=client)
    screen = handlers.handle_tool(ctx, "state", {"brief": False})
    row, = [c for c in screen["controls"] if c.get("label") == "Use"]
    root.child.action = sdk.Function(use, "Herb")
    e.publish()
    if section:
        result = handlers.handle_tool(ctx, "sections", {"show": section})
        assert ("Use" in result["buttons"]) == (section == "ITEMS"), result
    result = handlers.handle_tool(ctx, "act", {"target": str(row["number"]), "wait": False})
    e.ns["_vnf_execute_native_action_once"]()
    assert effects == (["Herb"] if section == "ITEMS" else []), (effects, result.get("reason"))
