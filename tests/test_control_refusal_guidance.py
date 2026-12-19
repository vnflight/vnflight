"""Refusals describe the observed obstruction, never an invented capability."""
import pytest

from test_adjust_client import handler_context
from vnflight import handlers
from vnflight import format as vnflight_format


@pytest.mark.parametrize("target", ["missing", "missing:slider"])
def test_absent_adjustment_reports_visibility_before_capability(target):
    ctx = handler_context()
    handlers.handle_tool(ctx, "state", {"format": "json"})
    result = handlers.handle_tool(ctx, "adjust", {"target": target, "value": 60, "wait": False})
    assert result["reason"] == "target_not_visible", result
    assert result["execution_applied"] is False
    assert not hasattr(ctx.client, "adjust_submission")


@pytest.mark.parametrize("operation", ["act", "adjust", "drag_source", "drop_target"])
def test_disabled_control_reports_disabled_even_if_operation_is_missing(operation):
    row = dict(id="closed", display_label="Closed", disabled=True, operations=[])
    result = handlers._control_operation_refusal(row, operation)
    assert result["reason"] == "interaction_disabled"
    assert "disabled" in result["error"] and "Closed" in result["error"]
    assert result["execution_applied"] is False


@pytest.mark.parametrize("target", ["Leave town", "town forever"])
def test_covered_fuzzy_choice_explains_the_panel_only_after_visible_resolution(target, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    rendered = {"_data": {
        "_hidden_menu": {"panel": "preferences", "labels": ["Leave town forever", "Stay here"]},
        "_modal_overlay_screens": ["preferences"],
        "_lifecycle": {"suspended_game_menu_pending": True},
    }}
    assert handlers._modal_overlay_hidden_label_refusal(target, rendered) is None
    result = handlers._modal_overlay_hidden_label_refusal(target, rendered, unresolved=True)
    assert "hidden behind preferences" in result["error"]
    assert "back()" in result["error"] and "advance" not in result["error"]


def test_unknown_panel_target_does_not_invent_a_covered_choice():
    rendered = {"_data": {
        "_hidden_menu": {"panel": "preferences", "labels": ["Leave town forever"]},
        "_modal_overlay_screens": ["preferences"],
    }}
    result = handlers._modal_overlay_hidden_label_refusal("nonexistent", rendered, unresolved=True)
    assert "visible controls" in result["error"] and "hidden behind" not in result["error"]


def test_empty_startup_panel_does_not_send_the_player_to_back():
    from test_handlers import ScriptedBridgeClient

    client = ScriptedBridgeClient(state={"status": "starting", "game_state": {"interactions": []}})
    client.set_screen(dict(type="screen_content", screens=["menu"], overlay_active=True,
                           overlay_screens=["menu"], buttons=[], interactions=[]))
    result = handlers.handle_tool(handlers.HandlerContext(client=client), "act",
                                  {"target": "Route B", "wait": False})
    assert result["reason"] == "target_not_visible"
    assert "No controls" in result["error"] and "wait" in result["error"]
    assert "back" not in result["error"] and "visible option" not in result["error"]
