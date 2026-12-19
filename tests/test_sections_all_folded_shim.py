import pytest

from sdk_action_bindings import install
from test_modal_reachability import engine
from test_tooltip_widget_identity import composite_source
from vnflight import handlers
from vnflight.client import BridgeClient



@pytest.mark.parametrize("fmt", ["json","text"])
@pytest.mark.parametrize("tool", ["wait","state"])
def test_all_folded_public_callback(tool, fmt):
    e = engine()
    sdk = install(e.ns)
    effects = []
    def use(item):
        effects.append(item)
    root = e.add("inventory", label="Copper lever")
    root.child.action = sdk.Function(use, "Potion")
    composite_source(root.child, ("owned-revision.rpy", 10))
    def decorate(actions, context):
        for row in actions:
            row["_category"] = "lever_bank"
        return actions
    e.ns["_vnf_action_transforms"].append((100, decorate))
    e.publish()
    client = BridgeClient("http://127.0.0.1:1")

    def get(path, **kw):
        state = e.p.bridge.get_state()
        game = state["game_state"]
        game["button_categories"] = {"lever_bank":{"header":"LEVERS","collapse":"closed"}}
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
    shown = handlers.handle_tool(ctx, "sections", {"show":"LEVERS"})
    assert "1: Copper lever" in shown["buttons"]
    params = {"format":fmt, "timeout":1} if tool == "wait" else {"format":fmt}
    page = handlers.handle_tool(ctx, tool, params)
    if fmt == "json":
        assert page["closed_sections"][0]["section"] == "LEVERS" and not page["buttons"]
    else:
        assert "LEVERS (closed)" in page["buttons"]
    assert not page["controls"]
    reply = handlers.handle_tool(ctx, "act", {"target":"1", "wait":False})
    e.ns["_vnf_execute_native_action_once"]()
    assert effects == [] and reply.get("reason") == "section_closed", (effects, reply.get("reason"))
