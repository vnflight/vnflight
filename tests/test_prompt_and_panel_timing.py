"""Input and panel transitions on a simulated engine clock."""
from test_native_choice_screen_successor import button, native_menu
from test_settlement_truth import fake_clock
from vnflight import handlers
from vnflight.client import BridgeClient


def transport(p):
    def get(path, params=None, **kwargs):
        params = params or {}
        state = p.game.get_state(int(params.get("since", 0)))
        if path == "/transaction":
            nonce = next(iter(p.game._act_transactions))
            if "ack" in params:
                p.game.acknowledge_action_events(nonce, params["ack"])
            return 200, {"transaction": p.game.get_action_transaction(nonce)}
        return 200, {"/state": state, "/status": {"status": "running"}, "/screen": {"screen": state["screen"]},
                     "/pending": {"pending": state["pending_request"]},
                     "/game_state": state, "/game-state": {"game_state": state["game_state"]}}[path]
    return get


def test_confirmed_input_reads_a_fresh_request_without_a_second_idle_poll(monkeypatch):
    now = fake_clock(monkeypatch)
    client = BridgeClient("http://127.0.0.1:1")
    p = native_menu(admit=False)
    p.event("choice_resolved", request_id="menu", label="Leave")
    p.game.set_pending_request(dict(type="input_request", id="name", prompt="Name?"))

    def submit(text, **kwargs):
        p.event("input_resolved", request_id="name", value=text)
        p.game.set_pending_request(dict(type="choice_request", id="new", choices=["Lakeside", "Park"]))
        p.event("game_state", choice_request_id="new", custom_commands=[], interactions=[
            dict(button("Lakeside"), source="choice"), dict(button("Park"), source="choice")])
        return dict(success=True, confirmed=True, value=text)

    client._get = transport(p)
    client.input_text = submit
    ctx = handlers.HandlerContext(client)
    assert client.wait(timeout=2).pending["id"] == "name"
    start = now[0]
    result = handlers.handle_input_text(ctx, dict(text="Sam", timeout=15))
    assert "Lakeside" in result["wait"]["pending"]
    assert now[0] - start < 3


def test_settled_navigation_reads_the_new_panel_without_the_story_grace(monkeypatch):
    from test_target_activation_settlement import scenario
    now = fake_clock(monkeypatch)
    p = scenario()
    client = BridgeClient("http://127.0.0.1:1")

    def panel(label):
        row = dict(button(label, "nav"), screen="menu", category="Supplies", index=1, action_names=["SetField"])
        p.event("screen_content", screens=["menu"], interactions=[row], buttons=[
            dict(id=row["id"], label=label, screen="menu", actions=["SetField"], index=1, category="Supplies")])
        p.event("game_state", interactions=[row], awaited_screens=["inventory"], interaction_serial=2,
                screen_buttons=[dict(label=label, screen="menu", actions=["SetField"], index=1, category="Supplies")])

    def post(path, command, **kwargs):
        ok, error, receipt = p.game.submit_command_with_ack(command)
        assert ok, error
        nonce = p.game.consume_command()["nonce"]
        p.event("command_result", command="act", nonce=nonce, success=True, label="Rations",
                execution_pending=True, resolved_as="button", interaction_type="nav", screen="menu")
        p.event("command_result", command="act", nonce=nonce, success=True,
                execution_pending=False, execution_applied=True, click_executed=True, retry_safe=False)
        p.event("navigation_completed", nonce=nonce)
        panel("Use")
        return 200, dict(receipt, ok=True, success=True)

    panel("Rations")
    client._get = transport(p)
    client._post = post
    ctx = handlers.HandlerContext(client)
    assert "Rations" in str(handlers.handle_state(ctx, {}))
    result = handlers.handle_act(ctx, {"target": "Rations", "timeout": 20})
    assert result["transaction_state"] == "settled"
    assert "Use" in handlers.render_tool_result_text(result)
    assert now[0] - 1000 < 3
