"""Covered parent requests retain ownership without becoming visible controls."""
from format_helpers import patch_text_interface
import copy

import pytest

from vnflight.client import actionable_state_snapshot
from vnflight.format import build_state_data
from vnflight.handlers import HandlerContext, handle_state, handle_act, handle_back, _bind_returned_pending
from test_handlers import MockClient, _state_with_decision
from vnflight import format as vnflight_format


def covered_state(registered=False):
    choice = {"id": "1", "type": "choice", "source": "choice", "index": 1,
              "choice_index": 1, "display_label": "Hidden choice", "action_strs": ["Return 1"]}
    control = {"id": "panel:Return", "type": "other" if registered else "nav",
               "source": "button", "screen": "panel", "index": 1,
               "display_label": "Return", "action_strs": ["Return None"]}
    button = {"id": "panel:Return", "label": "Return", "screen": "panel", "index": 1,
              "category": "item" if registered else "navigation"}
    screen = {"screens": ["panel"], "buttons": [button]}
    if registered:
        screen.update(overlay_active=True, modal_screens=["panel"], modal_overlay_screens=["panel"])
    return {"status": "waiting_for_input", "context": {
                "context": "in_game" if registered else "game_menu", "current_screen": "preferences"},
            "pending_request": {"type": "choice_request", "id": "parent", "choices": ["Hidden choice"],
                                "interactions": [choice]},
            "screen": screen, "game_state": {"interactions": [control], "screen_buttons": [button]}}


def context_for(raw):
    client = MockClient()
    client._state = raw
    client._pending = raw["pending_request"]
    client._game_state = raw["game_state"]
    client._screen = raw["screen"]
    return HandlerContext(client=client)


def test_native_menu_hides_parent_without_mutating_it_and_restores_on_live_choice():
    raw = covered_state()
    original = copy.deepcopy(raw)
    data = build_state_data(raw)
    assert data["_effective_status"] == "screen_actions"
    assert "pending" not in data and data["_hidden_menu"]["labels"] == ["Hidden choice"]
    assert raw == original
    # A coherent returned choice frame wins even before context catches up.
    raw["game_state"]["interactions"] = raw["pending_request"]["interactions"]
    data = build_state_data(raw)
    assert data["pending"]["choices"][0]["label"] == "Hidden choice"
    assert not data.get("_overlay_active")


@pytest.mark.parametrize("target", ["Hidden choice", "1", "2"])
@pytest.mark.parametrize("wait", [False, True])
def test_native_menu_refuses_covered_label_and_number_without_submission(target, wait, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    ctx = context_for(covered_state())
    handle_state(ctx, {"brief": False})
    result = handle_act(ctx, {"target": target, "wait": wait})
    assert "error" in result
    assert "hidden behind preferences" in result["error"]
    assert "Return or back()" in result["error"]
    assert "wait or advance" not in result["error"]
    assert not any(call[0] in {"act", "act_transaction"} for call in ctx.client.calls)


def test_native_menu_return_remains_actionable():
    ctx = context_for(covered_state())
    handle_state(ctx, {"brief": False})
    result = handle_act(ctx, {"target": "Return", "wait": False})
    assert result["ok"] is True
    assert ("act", "panel:Return") in ctx.client.calls
    assert ("act", "Return") not in ctx.client.calls


@pytest.mark.parametrize("registered", [False, True])
def test_covered_parent_metadata_is_not_a_visible_snapshot_difference(registered):
    raw = covered_state(registered)
    scoped = dict(raw, pending_request=None)
    assert actionable_state_snapshot(raw) == actionable_state_snapshot(scoped)
    changed = copy.deepcopy(raw)
    changed["game_state"]["interactions"][0]["action_strs"] = ["Return different"]
    assert actionable_state_snapshot(raw) != actionable_state_snapshot(changed)


@pytest.mark.parametrize("changed_target", [False, True])
def test_act_returned_panel_number_binds_same_live_controls_despite_parent_metadata(changed_target):
    raw = _state_with_decision(covered_state(registered=True))
    # Scoped rendering may omit the parent, but the bridge's decision still
    # comes from its complete state at that same observation.
    ctx = context_for(dict(raw, pending_request=None))
    returned = handle_state(ctx, {"brief": False})
    _bind_returned_pending(ctx, returned)
    # Next /state has the suspended parent, unlike the scoped act's frame.
    ctx.client._state = raw
    ctx.client._pending = raw["pending_request"]
    if changed_target:
        ctx.client._game_state = copy.deepcopy(raw["game_state"])
        ctx.client._game_state["interactions"][0]["action_strs"] = ["Return different"]
        ctx.client._state = dict(raw, game_state=ctx.client._game_state)
    result = handle_act(ctx, {"target": "1", "wait": False})
    if changed_target:
        assert result["reason"] == "stale_numbered_surface"
        assert not any(call[0] == "act" for call in ctx.client.calls)
    else:
        assert result.get("reason") != "stale_numbered_surface"
        assert result["ok"] is True


def test_without_canonical_live_controls_parent_snapshot_is_preserved():
    raw = covered_state()
    raw["game_state"].pop("interactions")
    assert actionable_state_snapshot(raw)["request_type"] == "choice_request"
    assert build_state_data(raw)["pending"]["type"] == "choice"


def test_native_menu_input_remains_visible_without_evidence_it_belongs_to_parent():
    raw = covered_state()
    raw["context"]["current_screen"] = "rename_save"
    raw["pending_request"] = {"type": "input_request", "id": "rename", "prompt": "Save name"}
    raw["game_state"]["interactions"] = []
    data = build_state_data(raw)
    assert data["pending"]["type"] == "input"
    assert data["_effective_status"] == "blocked_on_input"
    assert actionable_state_snapshot(raw)["request_type"] == "input_request"


def test_back_ready_receipt_binds_returned_parent_without_reading_stale_preferences():
    raw = covered_state()
    ctx = context_for(raw)
    handle_state(ctx, {"brief": False})
    parent = raw["pending_request"]
    restored = {"interactions": parent["interactions"], "screen_buttons": []}
    ctx.client._command_results["back"] = {
        "command": "back", "nonce": "back-once", "success": True, "presentation_ready": True,
        "screen_content": {"screens": ["choice"], "buttons": []},
        "game_state": restored, "pending_request": parent,
        "context": {"context": "in_game"}, "instance_id": "same", "reset_generation": 1,
    }
    ctx.client._command_results["back"]["decision"] = _state_with_decision(
        dict(game_state=restored, pending_request=parent))["decision"]
    ctx.client.calls.clear()
    result = handle_back(ctx, {})
    assert "1: Hidden choice" in result["pending"]
    assert ctx.client.last_request_id == "parent"
    assert ctx.client.last_choices == ["Hidden choice"]
    assert not any(call[0] in {"state", "_get"} for call in ctx.client.calls)
    ctx.client._state = dict(raw, game_state=restored, screen={"screens": ["choice"]})
    ctx.client._game_state = restored
    ctx.client._screen = {"screens": ["choice"]}
    answer = handle_act(ctx, {"target": "1", "wait": False})
    assert answer["ok"] is True and answer.get("reason") != "stale_numbered_surface"


def test_back_queue_receipt_does_not_bind_or_claim_a_ready_frame():
    ctx = context_for(covered_state())
    ctx.client._command_results["back"] = {"success": True, "execution_pending": True}
    result = handle_back(ctx, {})
    assert "pending" not in result and "_data" not in result


def test_superseded_back_outcome_does_not_bind_historical_controls():
    from vnflight.bridge import GameState
    from test_back_ready_bridge import dispatch

    bridge = GameState()
    first = dispatch(bridge, "first")
    bridge.push_event(copy.deepcopy(first))
    bridge.push_event(dispatch(bridge, "second"))
    bridge.push_event(first)
    ctx = context_for(covered_state())
    handle_state(ctx, {"brief": False})
    previous = (ctx.client.last_request_id, copy.deepcopy(ctx.client.last_choices))
    ctx.client._command_results["back"] = next(
        row for row in bridge.get_transcript() if row.get("nonce") == "first")
    result = handle_back(ctx, {})
    assert result["success"] is True
    assert "pending" not in result and "_data" not in result
    assert (ctx.client.last_request_id, ctx.client.last_choices) == previous
