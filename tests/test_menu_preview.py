"""Drive the scoped and ordinary reads on a simulated engine clock."""
import pytest

from test_native_choice_screen_successor import button, native_menu
from test_settlement_truth import fake_clock
from vnflight import handlers
from vnflight.client import BridgeClient


@pytest.mark.parametrize("mode", ["caption", "input", "no_request"])
def test_choice_successor_waits_only_for_a_native_menu_preview(mode, monkeypatch):
    now = fake_clock(monkeypatch)
    p = native_menu(admit=False)
    client = BridgeClient("http://127.0.0.1:1")
    nonce = []
    appeared = False

    def get(path, params=None, **kwargs):
        nonlocal appeared
        if mode == "caption" and not appeared and now[0] >= 1003.1:
            appeared = True
            rows = [dict(button("At the station"), source="choice", caption=True, disabled=True),
                    dict(button("Depart"), source="choice", id="1", index=1, choice_index=1)]
            p.game.set_pending_request(dict(
                type="choice_request", id="new", choices=[dict(label="Depart", id="1")],
                full_items=[dict(label="At the station", is_caption=True), dict(label="Depart")],
                interactions=rows))
            p.event("game_state", choice_request_id="new", interactions=rows + p.hud)
        state = p.game.get_state(int((params or {}).get("since", 0)))
        if path == "/transaction":
            if "ack" in (params or {}):
                p.game.acknowledge_action_events(nonce[0], params["ack"])
            return 200, {"transaction": p.game.get_action_transaction(nonce[0])}
        return 200, {"/state": state, "/status": {"status": "running"}, "/screen": {"screen": state["screen"]},
                     "/pending": {"pending": state["pending_request"]},
                     "/game-state": {"game_state": state["game_state"]}}[path]

    def post(path, command, **kwargs):
        if nonce:
            ok, error, receipt = p.game.submit_command_with_ack(command)
            assert ok, error
            return 200, dict(receipt, ok=True, success=True)
        nonce.append(command["nonce"])
        ok, error, receipt = p.game.submit_command_with_ack(command)
        assert ok, error
        assert p.game.consume_command()["nonce"] == nonce[0]
        p.event("command_result", command="act", nonce=nonce[0], success=True,
                execution_pending=True, resolved_as="choice")
        p.event("command_result", command="act", nonce=nonce[0], success=True,
                execution_pending=False, execution_applied=True,
                click_executed=True, retry_safe=False)
        p.event("choice_resolved", request_id="menu", label="Leave")
        if mode == "input":
            p.game.set_pending_request(dict(type="input_request", id="input", prompt="Name?"))
            p.event("game_state", interactions=p.hud)
        else:
            p.event("narration", text="A journey.")
            preview = dict(button("Depart"), action_names=["ChoiceReturn", "SetField"], index=3)
            p.event("game_state", interactions=p.hud + [preview])
        return 200, dict(receipt, ok=True, success=True)

    client._get = get
    client._post = post
    ctx = handlers.HandlerContext(client)
    assert "Leave" in str(handlers.handle_state(ctx, {"brief": False}))
    result = handlers.handle_act(ctx, {"target": "Leave", "timeout": 20})
    assert result["ok"] and result["transaction_state"] == "settled"
    if mode == "input":
        assert "Name?" in result["pending"]
        assert now[0] - 1000 < 3
    else:
        assert "Depart" in result["pending"]
        assert now[0] - 1000 < 5
        if mode == "caption":
            assert "At the station" in result["pending"]
            assert result["_data"]["_pending_raw"]["id"] == "new"
            pick = handlers.handle_tool(ctx, "act", {"target": "1", "wait": False})
            assert not pick.get("error"), pick
            assert "Depart" in str(p.game.consume_command()["args"])
