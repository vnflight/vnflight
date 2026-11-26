"""A returned URL finishes the admitted transaction without a new game frame."""
import pytest

from test_settlement_truth import fake_clock
from test_target_activation_settlement import scenario
from vnflight import handlers
from vnflight.action_outcome import action_verdict
from vnflight.client import BridgeClient


@pytest.mark.parametrize("uncertain", [False, True])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_public_act_returns_url_promptly_and_replays_without_resending(monkeypatch, uncertain, fmt):
    now = fake_clock(monkeypatch)
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    p = scenario()
    client = BridgeClient("http://127.0.0.1:1")
    sent = []
    url = "https://example.invalid/returned"
    fields = dict(external_link_returned=True, urls=[url], opened=False,
        wait_after_action=False, story_entry=False, interaction_type="nav",
        execution_applied=False, click_executed=False)
    if uncertain:
        fields.pop("execution_applied")
        fields.update(click_executed=True, outcome_unconfirmed=True, error="Earlier action effects may have run.")

    def get(path, params=None, **kwargs):
        state = p.game.get_state(int((params or {}).get("since", 0)))
        if path == "/transaction":
            nonce = (params or {}).get("nonce") or sent[0]["nonce"]
            if "ack" in (params or {}):
                p.game.acknowledge_action_events(nonce, params["ack"])
            return 200, {"transaction": p.game.get_action_transaction(nonce)}
        return 200, {"/state": state, "/screen": {"screen": state["screen"]},
            "/pending": {"pending": state["pending_request"]},
            "/game-state": {"game_state": state["game_state"]}, "/status": state}[path]

    def post(path, command, **kwargs):
        sent.append(command)
        ok, error, receipt = p.game.submit_command_with_ack(command)
        assert ok, error
        assert p.game.consume_command()["nonce"] == command["nonce"]
        p.event("command_result", command="act", nonce=command["nonce"], success=True,
            execution_pending=True, resolved_as="button", interaction_type="nav")
        p.final(nonce=command["nonce"], **fields)
        return 200, dict(receipt, ok=True, success=True)

    client._get, client._post = get, post
    ctx = handlers.HandlerContext(client)
    handlers.handle_state(ctx, {"brief": False, "format": fmt})
    result = handlers.handle_act(ctx, dict(target="Sword", timeout=10, format=fmt))
    assert result["transaction_state"] == "settled", result
    assert result["urls"] == [url] and result["opened"] is False
    assert now[0] < 1002, result
    assert action_verdict(result).kind == ("unconfirmed" if uncertain else "applied")
    assert url in handlers.render_tool_result_text(result)
    assert 'accepted' not in handlers.render_tool_result_text(result).splitlines()
    if uncertain:
        assert 'Earlier action effects may have run' in result.get('warning', '')
        assert 'Earlier action effects may have run' in handlers.render_tool_result_text(result)
    else:
        assert 'Earlier action effects may have run' not in handlers.render_tool_result_text(result)
    replay = handlers.handle_act(ctx, dict(target="Sword", action_nonce=sent[0]["nonce"], format=fmt))
    assert replay["urls"] == [url] and replay["opened"] is False
    assert len(sent) == 1
    assert action_verdict(replay).kind == ('unconfirmed' if uncertain else 'applied')
    assert 'accepted' not in handlers.render_tool_result_text(replay).splitlines()
    if uncertain:
        assert handlers.render_tool_result_text(replay).count('Earlier action effects may have run') == 1
