"""False-refusal siblings (real HTTP bridge on an ephemeral port).

Each case: a legitimate act whose target row is unchanged, while some
benign, non-target part of the actionable surface changes between the
handler's read and dispatch (stream hook), or between the agent's last
render and the act.
"""
import time



import pytest

from vnflight import handlers
from credential_helpers import provision
from test_session_runtime import running_bridge  # noqa: F401


ROWS = [dict(id="1", index=1, choice_index=1, source="choice", type="choice", display_label="Stay"),
        dict(id="2", index=2, choice_index=2, source="choice", type="choice", display_label="Leave")]


def hud(value):
    return dict(id="hud_clock", source="screen", type="button", screen="hud",
                display_label="Time left: %d" % value)


def setup(state, hud_value=None):
    state.push_event({"type": "narration", "text": "Playing"})
    state.set_pending_request({"type": "choice_request", "id": "menu",
                               "choices": ["Stay", "Leave"], "timeline_serial": 1})
    buttons = [hud(hud_value)] if hud_value is not None else []
    state.push_event(dict(type="game_state", interactions=ROWS + buttons,
                          screen_buttons=buttons, choices=["Stay", "Leave"]))


def outcome(state, result):
    rec = state._act_transactions
    return {"ok": result.get("ok"), "reason": result.get("reason"),
            "error": (result.get("error") or "")[:120],
            "accepted": list(rec), "queued": [c.get("nonce") for c in state.pending_commands]}


@pytest.mark.parametrize("change", ["hud_tick", "overlay_button_added", "delayed_narration"])
def test_label_act_benign_change_during_stream_hook(running_bridge, change):
    client = provision(running_bridge, "fr-" + change)
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state, hud_value=10)
    ctx = handlers.HandlerContext(client)

    def before_action(name, payload):
        if change == "hud_tick":
            b = [hud(9)]
            state.push_event(dict(type="game_state", interactions=ROWS + b,
                                  screen_buttons=b, choices=["Stay", "Leave"]))
        elif change == "overlay_button_added":
            b = [hud(10), dict(id="inv", source="screen", type="button", screen="hud",
                               display_label="Inventory")]
            state.push_event(dict(type="game_state", interactions=ROWS + b,
                                  screen_buttons=b, choices=["Stay", "Leave"]))
        else:
            state.pending_request["_set_at"] = time.time() - 3
            state.push_event({"type": "narration", "text": "(The narrator mutters.)"})
    ctx.hooks.before_action = before_action
    result = handlers.handle_act(ctx, {"target": "Leave", "wait": False})
    assert result.get("ok"), result
    assert state.consume_command()["args"]["id"] == "2"


def test_label_act_hud_tick_after_admission_before_poll(running_bridge):
    client = provision(running_bridge, "fr-queued")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state, hud_value=10)
    ctx = handlers.HandlerContext(client)
    result = handlers.handle_act(ctx, {"target": "Leave", "wait": False})
    before = outcome(state, result)
    b = [hud(9)]
    state.push_event(dict(type="game_state", interactions=ROWS + b,
                          screen_buttons=b, choices=["Stay", "Leave"]))
    served = state.consume_command()
    recs = {n: (r["transaction_state"], r.get("reason")) for n, r in state._act_transactions.items()}
    assert served and served["args"]["id"] == "2", recs


def test_numeric_act_after_wait_render(running_bridge, monkeypatch):
    client = provision(running_bridge, "fr-wait")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state.push_event({"type": "narration", "text": "Playing"})
    ctx = handlers.HandlerContext(client)
    poll = client.poll

    def publish_after_opening(*args, **kwargs):
        events = poll(*args, **kwargs)
        if any(e.get("text") == "Playing" for e in events):
            monkeypatch.setattr(client, "poll", poll)
            setup(state)
        return events

    monkeypatch.setattr(client, "poll", publish_after_opening)
    w = handlers.handle_tool(ctx, "wait", {"timeout": 3})
    pres = getattr(client, "presented_decision", None) or {}
    print("\n[wait] presented decision:", pres.get("decision"))
    result = handlers.handle_tool(ctx, "act", {"target": "2", "wait": False})
    assert result.get("ok"), result
    assert state.consume_command()["args"]["id"] == "2"


def test_numeric_act_after_state_render(running_bridge):
    client = provision(running_bridge, "fr-state")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state)
    ctx = handlers.HandlerContext(client)
    opening = handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0})
    assert 'Playing' in opening['text']
    handlers.handle_tool(ctx, "state", {})
    result = handlers.handle_tool(ctx, "act", {"target": "2", "wait": False})
    assert result.get("ok"), result


def test_screen_button_act_hud_tick(running_bridge):
    """Screen-only surface (no request): act on a static button while a HUD ticks."""
    client = provision(running_bridge, "fr-screen")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    state.push_event({"type": "narration", "text": "Map"})
    rest = dict(id="rest", source="screen", type="button", screen="map", display_label="Rest")
    state.push_event(dict(type="game_state", interactions=[rest, hud(10)], screen_buttons=[rest, hud(10)]))
    ctx = handlers.HandlerContext(client)
    def before_action(name, payload):
        state.push_event(dict(type="game_state", interactions=[rest, hud(9)], screen_buttons=[rest, hud(9)]))
    ctx.hooks.before_action = before_action
    result = handlers.handle_act(ctx, {"target": "Rest", "wait": False})
    assert result.get("ok"), result
    assert state.consume_command()["args"]["id"] == "rest"


def test_numeric_act_after_act_wait_render(running_bridge):
    import threading
    client = provision(running_bridge, "fr-actwait")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state)
    ctx = handlers.HandlerContext(client)
    opening = handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0})
    assert 'Playing' in opening['text']
    handlers.handle_tool(ctx, "state", {})
    stop = threading.Event()
    def shim():
        n = 0
        while not stop.wait(.02):
            cmd = state.consume_command()
            if cmd and cmd.get("name") == "act":
                n += 1
                state.push_event(dict(type="command_result", command="act", nonce=cmd["nonce"], success=True))
                state.push_event({"type": "choice_resolved", "request_id": state.pending_request and state.pending_request.get("id")})
                state.push_event({"type": "narration", "text": "Next scene %d" % n})
                rid = "menu%d" % n
                state.set_pending_request({"type": "choice_request", "id": rid,
                                           "choices": ["North", "South"], "timeline_serial": 1})
                rows = [dict(id="1", index=1, choice_index=1, source="choice", type="choice", display_label="North"),
                        dict(id="2", index=2, choice_index=2, source="choice", type="choice", display_label="South")]
                state.push_event(dict(type="game_state", interactions=rows, screen_buttons=[], choices=["North", "South"]))
    t = threading.Thread(target=shim, daemon=True); t.start()
    try:
        first = handlers.handle_tool(ctx, "act", {"target": "2", "wait": True, "timeout": 4})
        pres = getattr(client, "presented_decision", None) or {}
        print("\n[act-wait] first ok:", first.get("ok"), "| presented request:", pres.get("request_id"),
              "| presented decision:", pres.get("decision"))
        second = handlers.handle_tool(ctx, "act", {"target": "1", "wait": False})
        assert second.get("ok"), second
        print("[act-wait] refusal rendered pending:", bool((second.get("_data") or {}).get("pending")), "| presented decision now:", (getattr(client, "presented_decision", None) or {}).get("decision") is not None)
    finally:
        stop.set(); t.join(3)


@pytest.mark.parametrize("change", ["request", "controls", "expiry"])
def test_dispatched_act_keeps_success_when_its_effect_arrives_first(change):
    from vnflight.bridge import GameState
    from vnflight.client import interaction_fingerprint
    state = GameState()
    setup(state)
    args = dict(id="2", decision=state.get_state()["decision"],
                decision_kind="numbered", expected_interaction=interaction_fingerprint(ROWS[1]))
    command = dict(name="act", nonce="once", reset_generation=0, args=args,
                   decision_expires_at=time.time()+60)
    assert state.submit_command_with_ack(command)[0]
    assert state.consume_command()["nonce"] == "once"
    if change == "request":
        state.push_event(dict(type="choice_resolved", request_id="menu", choice="Leave"))
    elif change == "controls":
        state.push_event(dict(type="game_state", interactions=[hud(3)]))
    else:
        state.pending_commands[0]["decision_expires_at"] = time.time()-1
    assert state.consume_command() is None
    assert state._act_transactions["once"]["transaction_state"] == "accepted"
    state.push_event(dict(type="command_result", command="act", nonce="once", success=True))
    assert state.get_action_transaction("once")["transaction_state"] == "applied"


def test_presentation_identity_keys_have_one_owner():
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "src/vnflight"
    for path in root.glob("*.py"):
        if path.name == "presentation.py":
            continue
        values = {node.value for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                  if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        assert not {"_decision", "_actionable_snapshot"} & values, path
        assert "_presentation" not in values, path


@pytest.mark.parametrize("boundary", [dict(type="game_resumed", reason="rollback"),
    dict(type="game_resumed", reason="load", restore_id="native")])
@pytest.mark.parametrize("success", [True, False])
def test_retired_dispatched_act_accepts_final_receipt_without_requeue(boundary, success):
    from vnflight.bridge import GameState
    state = GameState()
    setup(state)
    command = dict(name="act", nonce="late", reset_generation=0,
                   args=dict(index=1, decision=state.get_state()["decision"]))
    assert state.submit_command_with_ack(command)[0]
    assert state.consume_command()["nonce"] == "late"
    state.push_event(boundary)
    state.consume_command()
    assert state.get_action_transaction("late")["outcome_unconfirmed"]
    receipt = dict(type="command_result", command="act", nonce="late",
                   success=success, error=None if success else "Control unavailable",
                   reason=None if success else "stale_interaction")
    state.push_event(receipt)
    result = state.get_action_transaction("late")
    assert result["success"] is success
    assert not result["outcome_unconfirmed"]
    assert result["transaction_state"] == ("settled" if success else "failed")
    assert state.consume_command() is None
    events = list(state._act_transactions["late"]["events"])
    state.push_event(dict(receipt))
    assert state._act_transactions["late"]["events"] == events


def test_public_play_loop_keeps_every_returned_menu_answerable(running_bridge):
    import threading
    client = provision(running_bridge, "full-loop")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state)
    ctx = handlers.HandlerContext(client)
    stop = threading.Event()
    def shim():
        number = 0
        while not stop.wait(.02):
            command = state.consume_command()
            if not command:
                continue
            if command["name"] == "act":
                number += 1
                request = state.pending_request["id"]
                state.push_event(dict(type="command_result", command="act", nonce=command["nonce"], success=True))
                state.push_event(dict(type="choice_resolved", request_id=request, choice="Leave"))
                state.push_event(dict(type="narration", text="Scene %s" % number))
                state.set_pending_request(dict(type="choice_request", id="menu-%s" % number,
                    choices=["Stay", "Leave"], timeline_serial=1))
                state.push_event(dict(type="game_state", interactions=ROWS, choices=["Stay", "Leave"]))
            elif command["name"] == "back":
                raw = state.get_state()
                state.push_event(dict(type="command_result", command="back", nonce=command["nonce"],
                    success=True, causal_boundary=True, presentation_ready=True,
                    instance_id=state.instance_id, reset_generation=state.reset_generation,
                    screen_content=dict(screens=["choice"], buttons=[]),
                    # The shim sends its captured wire surface, not the
                    # bridge's derived public view (which marks missing
                    # progress samples explicitly as unavailable).
                    pending_request=raw["pending_request"], game_state=dict(state.current_game_state or {}),
                    context=dict(context="in_game")))
    thread = threading.Thread(target=shim, daemon=True)
    thread.start()
    try:
        for tool, params in [("wait", dict(timeout=1, _min_wait=0)), ("state", {}), ("act", dict(target="2", wait=True, timeout=4)),
                ("act", dict(target="1", wait=False)), ("wait", dict(timeout=4)),
                ("act", dict(target="2", wait=True, timeout=4)), ("back", {}),
                ("act", dict(target="1", wait=False))]:
            result = handlers.handle_tool(ctx, tool, params)
            assert not result.get("error"), (tool, result)
            assert result.get("ok") is not False, (tool, result)
    finally:
        stop.set()
        thread.join(3)



def test_cli_persists_only_lookup_only_retirements(tmp_path):
    from argparse import Namespace
    from vnflight import cli
    from vnflight.client import BridgeClient
    from vnflight.lib import ClientState
    client = BridgeClient("http://127.0.0.1:1")
    client._auto_action_nonce_retired = {"done-%s" % i: "settled" for i in range(1000)}
    client._auto_action_nonce_retired["unknown"] = "outcome_unconfirmed"
    client._auto_action_nonce_retired["rolled-back"] = "timeline_reset"
    store = ClientState(str(tmp_path))
    cli._save_session(client, Namespace(), store)
    metadata = ClientState(str(tmp_path)).data[client.bridge_url + client.slot_prefix]
    assert metadata["retired_actions"] == {
        "unknown": "outcome_unconfirmed", "rolled-back": "timeline_reset"}


def test_label_choice_still_refuses_a_withdrawn_request(running_bridge):
    client = provision(running_bridge, "withdrawn")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state)
    context = handlers.HandlerContext(client)
    def withdraw(*args):
        state.push_event(dict(type="choice_resolved", request_id="menu", choice="Stay"))
    context.hooks.before_action = withdraw
    result = handlers.handle_tool(context, "act", dict(target="Leave", wait=False))
    assert not result.get("ok")
    assert not state.pending_commands


@pytest.mark.parametrize("reset_after_execution", [False, True])
def test_cached_nonce_recovers_success_after_lost_post_response(running_bridge, reset_after_execution):
    client = provision(running_bridge, "lost-response")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state)
    real_post = client._post
    def lose_response(path, body=None, **kwargs):
        real_post(path, body, **kwargs)
        return 0, None
    client._post = lose_response
    first = client.act_transaction(1, action_nonce="lost", accept_timeout=1)
    assert first["transaction_state"] == "acceptance_unknown"
    client._post = real_post
    assert state.consume_command()["nonce"] == "lost"
    state.push_event(dict(type="choice_resolved", request_id="menu", choice="Stay"))
    state.push_event(dict(type="command_result", command="act", nonce="lost", success=True))
    state._ACTION_SETTLE_GRACE = 0
    state.set_pending_request(dict(type="choice_request", id="successor",
        choices=["Next", "Stop"]))
    assert state.get_action_transaction("lost")["transaction_state"] == "settled"
    if reset_after_execution:
        state.reset()
    result = client.act_transaction(1, action_nonce="lost", accept_timeout=2)
    assert result["transaction_state"] in {"applied", "settled"}, result
    assert result["deduplicated"] is True
    assert not state.pending_commands


@pytest.mark.parametrize("target", [1, "rest"])
def test_lost_act_cannot_run_on_later_visit_to_identical_hub(running_bridge, target):
    client = provision(running_bridge, "hub-revisit")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    rest = dict(id="rest", index=1, source="screen", type="button", screen="hub", display_label="Rest")
    state.push_event(dict(type="game_state", interactions=[rest], timeline_serial=1))
    original = state.get_state()["decision"]
    real_post = client._post
    client._post = lambda *args, **kwargs: (0, None)
    result = client.act_transaction(target, action_nonce="lost", accept_timeout=1)
    assert result["transaction_state"] == "acceptance_unknown"
    client._post = real_post
    state.push_event(dict(type="game_state", interactions=[], timeline_serial=1))
    state.push_event(dict(type="narration", text="An hour passes."))
    state.push_event(dict(type="game_state", interactions=[rest], timeline_serial=1))
    current = state.get_state()["decision"]
    assert original["surface"] == current["surface"]
    assert original["target_occurrences"] != current["target_occurrences"]
    result = client._wait_action_transaction("lost", timeout=1)
    assert not state.pending_commands
    assert "lost" not in state._act_transactions
    assert (result.transaction or {}).get("reason") == "outcome_unconfirmed"


def test_null_decision_is_bound_at_bridge_admission(running_bridge):
    client = provision(running_bridge, "null-decision")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state)
    code, reply = client._post("/command", dict(name="act", nonce="null",
        args=dict(id="1", decision=None), reset_generation=state.reset_generation))
    assert code == 200, reply
    assert state.consume_command()["args"]["decision"] == state.get_state()["decision"]
