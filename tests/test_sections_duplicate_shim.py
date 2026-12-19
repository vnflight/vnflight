import pytest

from sdk_action_bindings import install
from test_modal_reachability import engine
from test_tooltip_widget_identity import composite_source
from vnflight import handlers
from vnflight.client import BridgeClient



@pytest.mark.parametrize("collide", [False, True])
@pytest.mark.parametrize("reveal", [False, True])
def test_duplicate_labels_on_different_rows(collide, reveal):
    e = engine()
    sdk = install(e.ns)
    effects = []
    def use(item):
        effects.append(item)
    root = e.add("inventory", label="Crossroads")
    root.child.action = sdk.Function(use, "Potion")
    composite_source(root.child, ("owned-revision.rpy", 10))
    e.add("tools", label="Crossroads" if collide else "Help")
    def decorate(actions, context):
        for row in actions:
            row["_category"] = "navigation" if row.get("screen") == "inventory" else "extras"
            if row.get("screen") == "inventory":
                row["annotation"] = "Service passage"
        return actions
    e.ns["_vnf_action_transforms"].append((100, decorate))
    e.publish()
    client = BridgeClient("http://127.0.0.1:1")

    def get(path, **kw):
        state = e.p.bridge.get_state()
        game = state["game_state"]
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
    text = handlers.render_tool_result_text(screen)
    assert ("Crossroads" if collide else "Help") in text
    assert "Service passage" not in text and "NAVIGATION" not in text
    assert [c["id"] for c in screen["controls"]] == [
        "tools:" + ("Crossroads" if collide else "Help")]
    if reveal:
        reply = handlers.handle_tool(ctx, "sections", {"show":"NAVIGATION"})
        assert "Service passage" in reply["buttons"], reply
    result = handlers.handle_tool(ctx, "act", {"target":"Service", "wait":False})
    e.ns["_vnf_execute_native_action_once"]()
    assert effects == (["Potion"] if reveal else []), (effects, result.get("reason"), text)

