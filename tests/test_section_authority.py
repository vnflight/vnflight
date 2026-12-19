import pytest

from sdk_action_bindings import install
from test_modal_reachability import engine
from test_tooltip_widget_identity import composite_source
from vnflight import handlers
from vnflight.client import BridgeClient


@pytest.mark.parametrize("compact", [True, False], ids=["compact", "numbered"])
@pytest.mark.parametrize("reads", [(), ("EXTRAS",), ("EXTRAS", "EXTRAS"), ("ITEMS",)])
def test_partial_label_after_action_rebound(compact, reads):
    e = engine()
    sdk = install(e.ns)
    effects = []
    def use(item):
        effects.append(item)
    root = e.add("inventory", label="Copper lever")
    root.child.action = sdk.Function(use, "Potion")
    composite_source(root.child, ("owned-revision.rpy", 10))
    e.add("tools", label="Help")
    e.publish()
    client = BridgeClient("http://127.0.0.1:1")

    def get(path, **kw):
        state = e.p.bridge.get_state()
        game = state["game_state"]
        for key in ("screen_buttons", "interactions"):
            for row in game[key]:
                row["_category"] = "demo_items" if row.get("label", row.get("display_label")) == "Copper lever" else "extras"
        game["button_categories"] = {"demo_items": {"header": "ITEMS", "compact": compact}, "extras": {"header": "EXTRAS"}}
        return 200, {"/state": state, "/screen": {"screen": state["screen"]},
                     "/pending": {"pending": state["pending_request"]}, "/game-state": {"game_state": game}}[path]

    def post(path, cmd, **kw):
        outcome = e.ns["_vnf_cmd_act"]("act", dict(cmd["args"], nonce=cmd["nonce"]))
        assert not outcome or outcome.get("success") is not False, outcome
        return 200, dict(ok=True, success=True, action_id=1, transaction_state="accepted", pending=True)

    client._get, client._post = get, post
    ctx = handlers.HandlerContext(client=client)
    screen = handlers.handle_tool(ctx, "state", {"brief": False})
    assert "Copper lever" in screen["buttons"]
    assert any(c.get("label") == "Copper lever" for c in screen["controls"]) is (not compact)
    root.child.action = sdk.Function(use, "Herb")
    e.publish()
    for section in reads:
        result = handlers.handle_tool(ctx, "sections", {"show": section})
        assert ("Copper lever" in result["buttons"]) == (section == "ITEMS")
    result = handlers.handle_tool(ctx, "act", {"target": "Copper", "wait": False})
    e.ns["_vnf_execute_native_action_once"]()
    assert effects == (["Herb"] if "ITEMS" in reads else []), (effects, result.get("reason"))


