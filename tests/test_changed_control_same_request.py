"""A reply's numbers run what the reply says, and each action keeps its own story."""
from types import SimpleNamespace

import pytest

from test_bridge_transactions import TestActTransactionLifecycle as Transactions
from test_decision_false_refusals import ROWS, setup
from test_selected_binding_surface import public_client
from vnflight.bridge import GameState
from vnflight.handlers import handle_tool, render_tool_result_text


def hud(bridge, what, revision, field="description"):
    shown = {field: "Open the " + what}
    row = dict(id="hud:slot", source="button", type="other", index=3, display_label="Open",
               action_names=["Return"], action_strs=["Return value=" + what], screen="hud",
               binding_revision=revision, **shown)
    button = dict(id="hud:slot", label="Open", screen="hud", actions=["Return"],
                  is_disabled=False, index=3, category="other", **shown)
    bridge.push_event(dict(type="game_state", interactions=ROWS + [row], screen_buttons=[button],
                           choices=["Stay", "Leave"]))


def changing_client(change, field="description"):
    """A client whose screen changes between wait's last screen read and its state read."""
    bridge = GameState()
    setup(bridge)
    hud(bridge, "door", 1, field)
    ctx, _commands = public_client(SimpleNamespace(p=SimpleNamespace(bridge=bridge)))
    original, step = ctx.client._get, {"read": False, "done": False}

    def get(path, **kwargs):
        if path == "/game_state":
            step["read"] = True
            return 200, bridge.get_state()
        if path == "/state" and step["read"] and not step["done"]:
            step["done"] = True
            change(bridge)
        if path == "/transcript":
            return 200, dict(transcript=bridge.get_transcript())
        return original(path, **kwargs)

    ctx.client._get = get
    return bridge, ctx, step


@pytest.mark.parametrize("field", ["description", "tooltip", "group_description", "annotation"])
def test_a_number_runs_the_control_the_reply_described(field):
    bridge, ctx, step = changing_client(lambda b: hud(b, "chest", 2, field), field)
    shown = render_tool_result_text(handle_tool(ctx, "wait", dict(timeout=.5)))
    assert step["done"]
    assert "Open the chest" in shown and "Open the door" not in shown
    reply = handle_tool(ctx, "act", dict(target="3", wait=False, auto_retry=False, timeout=.5))
    assert reply["ok"]
    assert bridge.consume_command()["args"]["expected_interaction"]["action_strs"] == ["Return value=chest"]


def test_a_removed_button_is_not_offered_beside_the_open_menu():
    _bridge, ctx, step = changing_client(lambda b: b.push_event(dict(
        type="game_state", interactions=ROWS, screen_buttons=[], choices=["Stay", "Leave"])))
    shown = render_tool_result_text(handle_tool(ctx, "wait", dict(timeout=.5)))
    assert step["done"]
    assert "Stay" in shown and "Open" not in shown


def test_a_withdrawn_menu_leaves_no_numbered_button():
    def withdraw(bridge):
        bridge.push_event(dict(type="choice_withdrawn", request_id="menu"))
        bridge.push_event(dict(type="game_state", interactions=[], screen_buttons=[], choices=[]))

    _bridge, ctx, step = changing_client(withdraw)
    shown = render_tool_result_text(handle_tool(ctx, "wait", dict(timeout=.5)))
    assert step["done"]
    assert "Open" not in shown and "Stay" not in shown


def test_waiting_for_one_action_leaves_the_next_actions_story():
    bridge = GameState()
    Transactions()._apply(bridge, "first")
    bridge.push_event(dict(type="narration", text="First action."))
    bridge.set_pending_request(dict(type="choice_request", id="new", choices=["Start", "Stop"], timeline_serial=1))
    row = dict(id="hud:inspect", type="other", source="button", index=3, screen="hud",
               display_label="Inspect", binding_revision=2)
    button = dict(id="hud:inspect", label="Inspect", screen="hud", index=3, category="other")
    bridge.push_event(dict(type="game_state", interactions=[row], screen_buttons=[button],
                           choices=["Start", "Stop"]))
    clock = bridge.get_action_transaction("first")
    ctx, _commands = public_client(SimpleNamespace(p=SimpleNamespace(bridge=bridge)))
    original = ctx.client._get

    def get(path, **kwargs):
        if path == "/game_state":
            return 200, bridge.get_state()
        if path == "/transcript":
            return 200, bridge.get_transcript_response()
        if path == "/transaction":
            nonce = kwargs["params"]["action_nonce"]
            if "ack" in kwargs["params"]:
                bridge.acknowledge_action_events(nonce, int(kwargs["params"]["ack"]))
            transaction = bridge.get_action_transaction(nonce)
            return (200, dict(transaction=transaction)) if transaction else (404, {})
        return original(path, **kwargs)

    ctx.client._get = get
    import time
    deadline = time.monotonic() + 5
    while clock["transaction_state"] != "settled" and time.monotonic() < deadline:
        time.sleep(.05)
        clock = bridge.get_action_transaction("first")
    assert clock["transaction_state"] == "settled"
    handle_tool(ctx, "wait", dict(timeout=0))
    handle_tool(ctx, "state", {})
    admitted = handle_tool(ctx, "act", dict(wait=False, target="Inspect", timeout=1, action_nonce="second"))
    assert admitted["ok"] and bridge.consume_command()
    bridge.push_event(dict(type="command_result", command="act", nonce="second", success=True,
                           resolved_as="button", label="Inspect", click_executed=True))
    bridge.push_event(dict(type="narration", text="Second action."))
    def reply(nonce):
        return render_tool_result_text(handle_tool(ctx, "wait", dict(action_nonce=nonce, timeout=0)))

    assert "Second action." not in reply("first")
    assert "Second action." in reply("second")
    # That story is told now, so it no longer holds the menu back.
    again = reply("first")
    assert "Second action." not in again and "still arriving" not in again
