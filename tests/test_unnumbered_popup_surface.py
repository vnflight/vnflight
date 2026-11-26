"""A self-closing pop-up the agent never sees must not retire a numbered act.

Roadwarden shows a notice after a coin or item change: one Hide
button on its own screen, categorised as information and closed by a timer a
few seconds later. The row is never numbered, but it was part of the numbered
decision surface, and its removal also shifted the engine ``index`` of every
later button. When the timer fired inside the act (between the act's pre-read
and submission, or before the shim polled the queued act), the unchanged menu
was refused as "the decision changed". A real change of a numbered control
must still refuse.
"""
import pytest

from vnflight import handlers
from credential_helpers import provision
from test_session_runtime import running_bridge  # noqa: F401


CHOICES = [dict(id="1", index=1, choice_index=1, source="choice", type="choice", display_label="Stay"),
           dict(id="2", index=2, choice_index=2, source="choice", type="choice", display_label="Leave")]
POPUP = dict(id="notifyimage:+1", source="button", type="info", category="info", screen="notifyimage",
             display_label="+1", action_names=["Hide"], action_strs=["Hide"])
POPUP_BUTTON = dict(id="notifyimage:+1", screen="notifyimage", label="+1", actions=["Hide"],
                    action_strs=["Hide"], is_disabled=False)


def camp(label="Rest", **extra):
    return dict(dict(id="camp:" + label, source="button", type="other", screen="camp",
                     display_label=label, action_names=["Jump"], action_strs=["Jump label=rest"]), **extra)


def publish(state, popup, choices=CHOICES, buttons=None):
    """One flat ``index``: choices, then buttons with the pop-up first (as a Roadwarden scrape lists them)."""
    others = [camp()] if buttons is None else buttons
    rows = ([POPUP] if popup else []) + others
    rows = [dict(row, index=position) for position, row in enumerate(rows, len(choices) + 1)]
    screen_buttons = [dict(POPUP_BUTTON, index=len(choices) + 1)] if popup else []
    state.push_event(dict(type="game_state", interactions=list(choices) + rows,
                          screen_buttons=screen_buttons,
                          choices=[row["display_label"] for row in choices]))


def setup(state):
    state.push_event({"type": "narration", "text": "He hands you a coin."})
    state.set_pending_request({"type": "choice_request", "id": "menu",
                               "choices": ["Stay", "Leave"], "timeline_serial": 1})
    publish(state, popup=True)


def read(ctx):
    """The agent reads the menu (the pop-up is not printed)."""
    opening = handlers.handle_tool(ctx, "wait", {"timeout": 1, "_min_wait": 0})
    assert "coin" in opening["text"] and "+1" not in opening["text"]
    handlers.handle_tool(ctx, "state", {})


def test_bridge_surface_ignores_the_information_popup_and_its_index_shift():
    from vnflight.bridge import GameState
    from vnflight.decision import DecisionRef, decision_change
    state = GameState()
    setup(state)
    shown = state.get_state()["decision"]
    publish(state, popup=False)
    current = state.get_state()["decision"]
    assert shown["surface"] == current["surface"]
    assert decision_change(DecisionRef.from_binding(shown, numbered=True), current,
                           presentation_only=True) is None


@pytest.mark.parametrize("change", [
    "choice_label", "choice_disabled", "choice_order", "button_label", "button_disabled",
    "button_added", "button_order"])
def test_bridge_surface_still_changes_for_a_numbered_control(change):
    from vnflight.bridge import GameState
    state = GameState()
    setup(state)
    second = camp("Talk")
    publish(state, popup=True, buttons=[camp(), second])
    shown = state.get_state()["decision"]["surface"]
    choices, buttons = list(CHOICES), [camp(), second]
    if change == "choice_label":
        choices[1] = dict(choices[1], display_label="Go")
    elif change == "choice_disabled":
        choices[1] = dict(choices[1], disabled=True)
    elif change == "choice_order":
        choices = [dict(choices[1], index=1, choice_index=1), dict(choices[0], index=2, choice_index=2)]
    elif change == "button_label":
        buttons[0] = camp("Sleep")
    elif change == "button_disabled":
        buttons[0] = camp(disabled=True)
    elif change == "button_added":
        buttons.append(camp("Leave camp"))
    else:
        buttons.reverse()
    publish(state, popup=False, choices=choices, buttons=buttons)
    assert state.get_state()["decision"]["surface"] != shown, change


def test_numbered_act_survives_the_popup_closing_before_submission(running_bridge):
    client = provision(running_bridge, "popup-presubmit")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state)
    ctx = handlers.HandlerContext(client)
    read(ctx)
    ctx.hooks.before_action = lambda name, payload: publish(state, popup=False)
    result = handlers.handle_tool(ctx, "act", {"target": "2", "wait": False})
    assert result.get("ok"), result
    command = state.consume_command()
    assert command["args"]["index"] == 2


def test_queued_numbered_act_survives_the_popup_closing_before_poll(running_bridge):
    client = provision(running_bridge, "popup-queued")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state)
    ctx = handlers.HandlerContext(client)
    read(ctx)
    result = handlers.handle_tool(ctx, "act", {"target": "2", "wait": False})
    assert result.get("ok"), result
    publish(state, popup=False)
    command = state.consume_command()
    assert command and command["args"]["index"] == 2


def test_numbered_act_still_refuses_a_relabelled_choice_before_submission(running_bridge):
    client = provision(running_bridge, "popup-relabel")
    state = running_bridge.slots.get(client.credential.binding.slot_id)
    setup(state)
    ctx = handlers.HandlerContext(client)
    read(ctx)
    relabelled = [CHOICES[0], dict(CHOICES[1], display_label="Go")]
    ctx.hooks.before_action = lambda name, payload: publish(state, popup=False, choices=relabelled)
    result = handlers.handle_tool(ctx, "act", {"target": "2", "wait": False})
    assert not result.get("ok"), result
    assert not state.pending_commands


@pytest.mark.parametrize("change", ["disabled", "rebound", "removed"])
def test_a_row_information_only_in_the_request_snapshot_stays_in_the_screen_digest(change):
    # Roadwarden draws Rest as a NullAction while unavailable. The
    # request snapshotted it as information at menu open; the live screen
    # row is numbered and must keep changing the digest.
    from vnflight.bridge import GameState
    state = GameState()
    asleep = camp(type="info", action_names=["NullAction"], action_strs=["NullAction"])
    state.push_event({"type": "narration", "text": "Night falls."})
    state.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Stay", "Leave"],
                               "interactions": list(CHOICES) + [dict(asleep, index=3)],
                               "timeline_serial": 1})
    publish(state, popup=False)
    shown = state.get_state()["decision"]["surface"]
    buttons = {"disabled": [camp(disabled=True)],
               "rebound": [camp(action_strs=["Jump label=elsewhere"])],
               "removed": []}[change]
    publish(state, popup=False, buttons=buttons)
    assert state.get_state()["decision"]["surface"] != shown


def test_a_typed_information_row_with_an_action_stays_out_of_the_digest():
    # The state renderer lists a type=info row as information
    # whatever its action (Echoes previews: SetVariable), so its digest does too.
    from vnflight.bridge import GameState
    state = GameState()
    setup(state)
    preview = dict(id="preview:Ending", source="button", type="info", screen="preview",
                   display_label="Ending preview", action_names=["SetVariable"],
                   action_strs=["SetVariable name=x"])
    publish(state, popup=False, buttons=[camp(), preview])
    shown = state.get_state()["decision"]["surface"]
    publish(state, popup=False)
    assert state.get_state()["decision"]["surface"] == shown
