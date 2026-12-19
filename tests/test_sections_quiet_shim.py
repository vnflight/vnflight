import pytest

from sdk_action_bindings import install
from test_modal_reachability import engine
from test_tooltip_widget_identity import composite_source
from vnflight import handlers
from vnflight.client import BridgeClient



@pytest.mark.parametrize("section", [None, "EXTRAS", "NAVIGATION"])
def test_quiet_wait_hidden_navigation(section):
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
                row["_category"] = "navigation" if row.get("label", row.get("display_label")) == "Copper lever" else "extras"
        game["button_categories"] = {"extras": {"header": "EXTRAS"}}
        return 200, {"/state": state, "/screen": {"screen": state["screen"]},
                     "/pending": {"pending": state["pending_request"]}, "/game_state": {"game_state": game}}[path]

    def post(path, cmd, **kw):
        outcome = e.ns["_vnf_cmd_act"]("act", dict(cmd["args"], nonce=cmd["nonce"]))
        assert not outcome or outcome.get("success") is not False, outcome
        return 200, dict(ok=True, success=True, action_id=1, transaction_state="accepted", pending=True)

    client._get, client._post = get, post
    ctx = handlers.HandlerContext(client=client)
    from test_handlers import MockWaitResult

    def wait(**kwargs):
        client.state()  # A poll observes both rows before the formatter selects what to show.
        return MockWaitResult()
    client.wait = wait
    screen = handlers.handle_tool(ctx, "wait", {"timeout": 1, "format": "quiet"})
    assert "Help" in screen.get("buttons", ""), screen.get("buttons")
    assert "Copper lever" not in screen["buttons"]
    assert "Copper lever" not in str(screen.get("controls"))
    if section:
        reply = handlers.handle_tool(ctx, "sections", {"show": section})
        assert ("Copper lever" in reply["buttons"]) == (section == "NAVIGATION")
    result = handlers.handle_tool(ctx, "act", {"target": "Copper", "wait": False})
    e.ns["_vnf_execute_native_action_once"]()
    assert effects == (["Potion"] if section == "NAVIGATION" else []), (effects, result.get("reason"))

