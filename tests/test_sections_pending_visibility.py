import pytest
from test_handlers import MockWaitResult, _state_with_decision
from test_adjust_projection import snapshot
from test_sections_row_kinds import Recorder
from vnflight.handlers import HandlerContext, handle_tool


@pytest.mark.parametrize("kind", ["normal", "promoted", "suppressed", "focus"])
@pytest.mark.parametrize("tool", ["state", "wait"])
def test_pending_action_only_abbreviates_if_shown(tool, kind):
    page = snapshot()
    game = page["game_state"]
    label = "Save Game" if kind == "focus" else "Copper lever"
    for row in game["screen_buttons"] + game["interactions"]:
        if row["id"] == "continue":
            row.update(display_label=label)
            if "label" in row:
                row["label"] = label
            if kind in ("suppressed", "promoted"):
                row["_suppress_pending_action"] = kind == "suppressed"
                row["promoted"] = True
            if kind == "focus":
                row.update(screen="_focus_list", action_names=["ShowMenu"], actions=["ShowMenu"])
    if kind in ("suppressed", "promoted"):
        game["promoted_buttons"] = [row for row in game["screen_buttons"] if row["id"] == "continue"]
        game["screen_buttons"] = [row for row in game["screen_buttons"] if row["id"] != "continue"]
    page["pending_request"] = dict(type="choice_request", id="menu", choices=["Choose"],
                                  full_items=[dict(label="Choose", is_disabled=False)],
                                  interactions=game["interactions"])
    game["choices"] = ["Choose"]
    client = Recorder()
    client.presented_decision = None
    client._state = _state_with_decision(page)
    client._game_state = game
    client._pending = page["pending_request"]
    client._wait_result = MockWaitResult(pending=client._pending)
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    ctx = HandlerContext(client=client)
    client.state()
    params = {} if tool == "state" else {"timeout":1, "format":"quiet"}
    first = handle_tool(ctx, tool, params)
    output = [first.get(k) for k in ("brief","buttons","pending","controls","text")]
    assert "Choose" in str(output), output
    shown = label in str(output)
    result = handle_tool(ctx, "act", {"target":label.split()[0], "wait":False})
    assert bool(getattr(client, "sent", None)) == shown, (output, getattr(client, "sent", None), result)



