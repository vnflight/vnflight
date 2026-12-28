"""Receipt recovery and presentation must agree with the native outcome."""
from vnflight import act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface
import pytest

from vnflight import handlers
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from test_cross_boundary_regressions import queued_act
from vnflight import format as vnflight_format


def fake_clock(monkeypatch):
    import time
    now = [1000.0]
    # These scenarios advance actual elapsed time, not a system-clock correction.
    # Dedicated bridge clock tests move the two clocks independently.
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    return now


def test_transient_503_drains_real_receipt_before_returning_menu(monkeypatch):
    fake_clock(monkeypatch)
    game = GameState()
    queued_act(game)
    game.consume_command()
    game.push_event({"type": "command_result", "command": "act", "nonce": "one",
                     "success": True, "execution_pending": False, "resolved_as": "choice"})
    game.push_event({"type": "narration", "text": "Consequence before the menu"})
    game.set_pending_request({"type": "choice_request", "id": "next", "choices": ["Continue"]})
    client = BridgeClient("http://localhost:1")
    client._track_action_nonce("one")
    calls = []

    def get(path, params=None, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            return 503, {"error": "Transaction recovery storage is temporarily unavailable."}
        if path == "/state":
            return 200, game.get_state(int((params or {}).get("since", 0)))
        if params and "ack" in params:
            game.acknowledge_action_events("one", int(params["ack"]))
        return 200, {"transaction": game.get_action_transaction("one")}

    monkeypatch.setattr(client, "_get", get)
    result = handlers.handle_wait(handlers.HandlerContext(client), {
        "action_nonce": "one", "timeout": 3, "_min_wait": 0})
    assert result["transaction_state"] == "settled"
    assert "Consequence before the menu" in str(result)
    assert "ERROR" not in str(result)
    assert "temporarily unavailable" not in str(result)
    later = client._wait_action_transaction("one", timeout=.5)
    assert not any(e.get("text") == "Consequence before the menu" for e in later.events)


def test_correlated_failure_after_stats_overrides_receipt_and_stops_followups(monkeypatch):
    now = fake_clock(monkeypatch)
    game = GameState()
    queued_act(game)
    game.consume_command()
    game.push_event({"type": "command_result", "command": "act", "nonce": "one", "success": True})
    game.push_event({"type": "stats_update", "stats": {"trust": 2}})
    now[0] += 3
    game.get_action_transaction("one")
    game.push_event({"type": "command_result", "command": "act", "nonce": "one",
                     "success": False, "error": "native failed after stats"})
    client = BridgeClient("http://localhost:1")
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, {"transaction": game.get_action_transaction("one")}))
    result = {"ok": True, "action_nonce": "one", "transaction_state": "applied"}
    assert handlers._stop_failed_or_preempted_act(handlers.HandlerContext(client), result)
    assert result["ok"] is False
    assert result["error"] == "native failed after stats"
    result["warning"] = "The choice resolved, but its successor menu is still settling."
    handlers.finalize_act_presentation(result, actionable_decision=False)
    assert "warning" not in result


def test_uncorrelated_failure_cannot_fail_current_action():
    game = GameState()
    queued_act(game)
    game.consume_command()
    game.push_event({"type": "command_result", "command": "act", "success": False,
                     "error": "unknown old action"})
    assert game.get_action_transaction("one")["transaction_state"] == "accepted"


def test_scheduled_but_unexecuted_choice_has_no_resolution_claim():
    game = GameState()
    queued_act(game)
    game.consume_command()
    game.push_event({"type": "command_result", "command": "act", "nonce": "one",
                     "success": True, "execution_pending": True, "resolved_as": "choice"})
    receipt = game.get_action_transaction("one")
    result = {"ok": True, "transaction": receipt,
              "warning": "The choice resolved, but its successor menu is still settling."}
    handlers.finalize_act_presentation(result, actionable_decision=False)
    assert receipt["transaction_state"] == "accepted"
    assert result["outcome_confirmed"] is False
    assert "execution is not confirmed" in result["warning"]
    assert "choice resolved" not in result["warning"]


def test_actual_shim_receipt_without_observation_stays_unconfirmed(monkeypatch):
    from types import SimpleNamespace
    from test_shim_static import load_shim_functions
    now = fake_clock(monkeypatch)
    game = GameState()
    queued_act(game)
    game.consume_command()
    events = []
    shim = load_shim_functions("_vnf_cmd_act", namespace={
        "_vnf_resolve_act_interaction": lambda args: (
            {"source": "choice", "choice_index": 1, "display_label": "Go"}, None),
        "_vnf_request": SimpleNamespace(request_id="before", value_map={1: "go"}),
        "_vnf_begin_observation": lambda index: 1.0,
        "_vnf_client": SimpleNamespace(push_event=events.append),
        "_vnf_shim_resolved_flag": [False],
    })
    shim["_vnf_cmd_act"]("act", {"index": 1, "nonce": "one"})
    for event in events:
        # The command dispatch wrapper correlates emitted events to its nonce.
        game.push_event(dict(event, nonce="one"))
    # Drop observation completion altogether; unrelated updates cannot turn
    # a queued native action into a completed one, even after the settle cap.
    game.push_event({"type": "stats_update", "stats": {"trust": 2}})
    now[0] += 25
    receipt = game.get_action_transaction("one")
    assert receipt["transaction_state"] == "accepted"
    result = {"ok": True, "transaction": receipt}
    handlers.finalize_act_presentation(result, actionable_decision=False)
    assert result["outcome_confirmed"] is False
    assert "choice resolved" not in str(result).lower()


def test_unexecuted_choice_does_not_send_recovery_advances(monkeypatch):
    client = BridgeClient("http://localhost:1")
    receipt = {"action_nonce": "one", "transaction_state": "accepted", "execution_pending": True}
    monkeypatch.setattr(client, "action_transaction", lambda *a, **k: receipt)
    monkeypatch.setattr(_act_settle_handlers, "handle_wait", lambda *a, **k: {"transaction": receipt})
    monkeypatch.setattr(_act_settle_handlers, "_drain_story_entry_wait_after_action",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("Recovery before execution")))
    result = {"ok": True, "action_nonce": "one"}
    handlers._settle_wait_after_action(
        handlers.HandlerContext(client), result, {"action_nonce": "one"},
        button_context=False, pre_state_sig=None, pre_rendered=None,
        pre_visible_sig=None, pre_pending_id="before", pre_was_button_only=False)
    assert result["transaction_state"] == "accepted"


def test_bridge_loss_stops_followups_and_survives_final_presentation(monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    fake_clock(monkeypatch)
    client = BridgeClient("http://localhost:1")
    client._bridge_up = False
    monkeypatch.setattr(client, "_get", lambda *a, **k: (0, None))
    receipt = client._wait_action_transaction("one", timeout=25)
    assert receipt.transaction["reason"] == "bridge_unreachable"
    result = {"ok": True, "action_nonce": "one", "transaction": receipt.transaction}
    assert handlers._stop_failed_or_preempted_act(handlers.HandlerContext(client), result)
    handlers.finalize_act_presentation(result, actionable_decision=False)
    assert result["outcome_confirmed"] is False
    assert "bridge is unreachable" in result["warning"]
    assert 'wait(action_nonce="one")' in result["warning"]


@pytest.mark.parametrize("state", ["applied", "settled"])
def test_bridge_loss_inside_transaction_probe_stops_followups(monkeypatch, state):
    client = BridgeClient("http://localhost:1")
    client._bridge_up = True
    probes = []

    def disconnected(path, params=None, **kwargs):
        probes.append((path, params))
        client._bridge_up = False
        return 0, None

    monkeypatch.setattr(client, "_get", disconnected)
    result = {"ok": True, "action_nonce": "one", "transaction_state": state}
    assert handlers._stop_failed_or_preempted_act(handlers.HandlerContext(client), result)
    handlers.finalize_act_presentation(result, actionable_decision=False)
    assert result["transaction_state"] == state
    assert result["ok"] is True and result["action_outcome"] == "applied"
    assert result.get("outcome_confirmed") is not False
    assert result["observation_error"] == "bridge_unreachable"
    assert "bridge is unreachable" in result["warning"]
    assert "do not repeat the action" in result["warning"]
    assert "unconfirmed" not in result["warning"]
    assert probes == [("/transaction", {"action_nonce": "one"})]


def test_bridge_dies_during_full_act_reports_uncertainty_without_advancing(monkeypatch):
    from test_handlers import MockClient, MockWaitResult
    now = fake_clock(monkeypatch)

    class DyingClient(MockClient):
        _bridge_up = True

        def wait(self, timeout=60, **kwargs):
            self._bridge_up = False
            return MockWaitResult(transaction={
                "action_nonce": kwargs.get("action_nonce"),
                "transaction_state": "acceptance_unknown", "pending": True,
                "reason": "bridge_unreachable"})

    client = DyingClient()
    client._state = {"pending_request": {
        "type": "choice_request", "id": "before", "choices": ["Go"]}}
    result = handlers.handle_act(handlers.HandlerContext(client), {"target": "1", "timeout": 25})
    assert result["ok"] is False
    assert "bridge is unreachable" in result["warning"]
    assert result["outcome_confirmed"] is False
    assert not any(name == "advance" for name, _ in client.calls)
    assert now[0] < 1005


@pytest.mark.parametrize("state", ["failed", "rejected"])
def test_confirmed_failure_keeps_its_verdict_after_bridge_loss(state):
    result = {"ok": True, "transaction_state": state, "error": "native error",
              "transaction": {"transaction_state": state, "action_nonce": "one"},
              "_bridge_unreachable": True,
              "warning": "The choice resolved, but its successor menu is still settling."}
    handlers.finalize_act_presentation(result, actionable_decision=False)
    assert result["ok"] is False
    assert result["error"] == "native error"
    assert "warning" not in result


def test_bridge_loss_does_not_invent_terminal_failure_or_retire_nonce():
    transaction = {"transaction_state": "acceptance_unknown", "action_nonce": "one"}
    result = {"ok": True, "success": True, "error": "Bridge unreachable",
              "_bridge_unreachable": True, "transaction": dict(transaction)}
    handlers.finalize_act_presentation(result, actionable_decision=False)
    assert result["ok"] is False and result["success"] is False
    assert result["outcome_confirmed"] is False
    assert result["transaction"] == transaction
    assert "unconfirmed" in result["warning"]
