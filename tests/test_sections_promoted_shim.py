import pytest

from sdk_action_bindings import install
from test_modal_reachability import engine
from test_tooltip_widget_identity import composite_source
from vnflight import handlers
from vnflight.client import BridgeClient



@pytest.mark.parametrize("promoted", [False, True])
@pytest.mark.parametrize("reread", [False, True])
def test_adapter_row_visible_to_abbreviation(promoted, reread):
    e = engine()
    sdk = install(e.ns)
    effects = []
    def use(item):
        effects.append(item)
    root = e.add("inventory", label="Copper lever")
    root.child.action = sdk.Function(use, "Potion")
    composite_source(root.child, ("owned-revision.rpy", 10))
    e.add("tools", label="Help")
    def decorate(actions, context):
        for row in actions:
            if row.get("label") == "Copper lever":
                row["promoted"] = promoted

        return actions
    e.ns["_vnf_action_transforms"].append((100, decorate))
    e.publish()
    client = BridgeClient("http://127.0.0.1:1")

    def get(path, **kw):
        state = e.p.bridge.get_state()
        game = state["game_state"]
        return 200, {"/state": state, "/screen": {"screen": state["screen"]},
                     "/pending": {"pending": state["pending_request"]}, "/game_state": {"game_state": game}}[path]

    def post(path, cmd, **kw):
        outcome = e.ns["_vnf_cmd_act"]("act", dict(cmd["args"], nonce=cmd["nonce"]))
        assert not outcome or outcome.get("success") is not False, outcome
        return 200, dict(ok=True, success=True, action_id=1, transaction_state="accepted", pending=True)

    client._get, client._post = get, post
    ctx = handlers.HandlerContext(client=client)
    screen = handlers.handle_tool(ctx, "state", {"brief":False})
    view = handlers.render_tool_result_text(screen)
    assert "Help" in view, view
    shown = "Copper lever" in view
    assert shown == (not promoted), view
    if reread:
        reply = handlers.handle_tool(ctx, "sections", {"show":"OTHER"})
        assert ("Copper lever" in reply["buttons"]) == shown
    result = handlers.handle_tool(ctx, "act", {"target":"Copper", "wait":False})
    e.ns["_vnf_execute_native_action_once"]()
    assert effects == (["Potion"] if shown else []), (shown, effects, result.get("reason"), view)

