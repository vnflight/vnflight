"""Wait and advance point at the other controls when every option is disabled.

In Roadwarden, at a griffon's nest, the menu's only option was greyed
out and the way on was Travel. act's result said so, but plain wait() said
"call wait() to continue" and advance() said "use act()": four wasted calls.
"""
import threading

import pytest

from vnflight import format as vnflight_format
from vnflight import handlers
from credential_helpers import provision
from test_session_runtime import running_bridge  # noqa: F401


DISABLED = {"label": "Time for us to go.", "is_disabled": True, "is_caption": False}
TRAVEL = dict(id="quick_menu:Travel", index=2, source="button", type="nav", screen="quick_menu",
              display_label="Travel", action_names=["Show"], action_strs=["Show screen=map"])
TRAVEL_BUTTON = dict(id="quick_menu:Travel", screen="quick_menu", label="Travel", actions=["Show"],
                     action_strs=["Show screen=map"])


def dead_end(state, option_disabled=True, travel_disabled=False):
    """As the shim sends it: enabled labels in choices, every row in full_items."""
    item = dict(DISABLED, is_disabled=option_disabled)
    state.push_event({"type": "narration", "text": "The beast leaps toward the rock face."})
    state.set_pending_request({"type": "choice_request", "id": "nest", "full_items": [item],
                               "choices": [] if option_disabled else [item["label"]],
                               "timeline_serial": 1})
    choice = dict(id="1", index=1, choice_index=1, source="choice", type="choice",
                  display_label=item["label"], disabled=option_disabled)
    travel = dict(TRAVEL, disabled=travel_disabled)
    state.push_event(dict(type="game_state", interactions=[choice, travel],
                          screen_buttons=[dict(TRAVEL_BUTTON, is_disabled=travel_disabled)],
                          choices=[] if option_disabled else [item["label"]], full_items=[item]))


def hint(act):
    return "Every listed option is disabled; use {} on one of the other controls shown.".format(act)


INTERFACES = [("mcp", "act()"), ("cli", "the CLI `act` command")]


@pytest.mark.parametrize("interface,act", INTERFACES)
def test_plain_wait_on_a_disabled_only_menu_names_the_other_controls(running_bridge, monkeypatch,
                                                                    interface, act):
    monkeypatch.setattr(vnflight_format, "_TEXT_INTERFACE", [interface])
    client = provision(running_bridge, "dead-end-wait-" + interface)
    dead_end(running_bridge.slots.get(client.credential.binding.slot_id))
    ctx = handlers.HandlerContext(client)
    first = handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0}))
    assert "Time for us to go." in first and "Travel" in first
    reply = handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0})
    again = handlers.render_tool_result_text(reply)
    assert hint(act) in again, again
    assert "Nothing more is coming" not in again
    # A CLI delivery can include a late story prefix on that screen.
    combined = handlers.render_tool_result_text(dict(reply, text="A hoofbeat."))
    assert combined.index("A hoofbeat.") < combined.index(hint(act)), combined
    assert "to continue" not in again


@pytest.mark.parametrize("option_disabled,travel_disabled", [(False, False)])
def test_plain_wait_keeps_its_note_when_an_option_is_enabled(
        running_bridge, option_disabled, travel_disabled):
    client = provision(running_bridge, "dead-end-other-%s-%s" % (option_disabled, travel_disabled))
    dead_end(running_bridge.slots.get(client.credential.binding.slot_id),
             option_disabled=option_disabled, travel_disabled=travel_disabled)
    ctx = handlers.HandlerContext(client)
    handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0})
    again = handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0}))
    assert "Every listed option is disabled" not in again


@pytest.mark.parametrize("interface,act", INTERFACES)
def test_advance_refused_on_a_disabled_only_menu_names_the_other_controls(running_bridge, monkeypatch,
                                                                         interface, act):
    monkeypatch.setattr(vnflight_format, "_TEXT_INTERFACE", [interface])
    client = provision(running_bridge, "dead-end-advance-" + interface)
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    dead_end(state)
    ctx = handlers.HandlerContext(client)
    handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0})
    stop = threading.Event()

    def shim():
        while not stop.wait(.02):
            command = state.consume_command()
            if command and command.get("name") == "advance":
                state.push_event(dict(type="command_result", command="advance", nonce=command["nonce"],
                                      success=False, reason="choice_active",
                                      error="A choice request is active; use act()."))
    thread = threading.Thread(target=shim, daemon=True)
    thread.start()
    try:
        result = handlers.handle_tool(ctx, "advance", {})
    finally:
        stop.set()
        thread.join(3)
    assert result.get("ok") is False
    assert result["error"] == "Nothing advances here. " + hint(act)


def test_an_information_notice_is_not_another_control(running_bridge):
    # A "+1" notice whose only action hides it is not a
    # control; with Travel disabled nothing on screen is usable.
    client = provision(running_bridge, "dead-end-notice")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    dead_end(state, travel_disabled=True)
    notice = dict(id="notifyimage:+1", source="button", type="info", category="info", index=3,
                  screen="notifyimage", display_label="+1", action_names=["Hide"], action_strs=["Hide"])
    gs = dict(state.current_game_state)
    gs.update(interactions=list(gs["interactions"]) + [notice],
              screen_buttons=list(gs["screen_buttons"]) + [dict(
                  id="notifyimage:+1", screen="notifyimage", label="+1", actions=["Hide"],
                  action_strs=["Hide"], is_disabled=False)])
    state.push_event(dict(gs, type="game_state"))
    ctx = handlers.HandlerContext(client)
    handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0})
    again = handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0}))
    assert "Every listed option is disabled and no other control on screen is usable." in again, again
    assert "other controls shown" not in again


def test_scoped_wait_agrees_with_its_own_numbered_topic():
    # The formatter numbered a pending action ("1: Ask") from
    # the request's own interactions while the hint looked only at buttons.
    from vnflight.format import build_wait_data, format_wait_text
    action = dict(source="button", type="topic", category="topics", id="hud:ask",
                  display_label="Ask")
    pending = dict(type="choice_request", id="owned", choices=[],
                   full_items=[dict(label="Locked", is_disabled=True)], interactions=[action])
    data = build_wait_data([], pending)
    rendered = format_wait_text(data)
    rendered.update(_data=data, transaction={"transaction_state": "settled"})
    handlers._ensure_empty_scoped_wait_receipt(rendered, {"action_nonce": "owned"})
    text = handlers.render_tool_result_text(rendered)
    assert "1: Ask" in text
    assert "no other control on screen is usable" not in text
    assert "on one of the other controls shown" in text, text
